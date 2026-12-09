// PSYN-OMM native host: runs a .psyn synth engine locally, stdin command loop.
//
// Links with any pure-C or C++ plugin engine:
//   cc   -I <sdk>/include host.c plugin.c -lm -o host
//   clang++ -I <sdk>/include -I <shim> engine.cpp ... -o host
//
// stdin commands (one line per command, read from stdin):
//   PARAM <id> <value>      set a patch param (+ voice_on_param_change on all voices)
//   NOTE on <note> <vel>    note-on (vel 1..127) on a free or stolen voice
//   NOTE off <note>         note-off to voices holding the note
//   RENDER <n>              render n samples (128-sample blocks), print audio
//   FORMAT <id> <value>   format a value via the plugin's format_param, print it
//   PANIC                  all notes off (voice_reset, else sends NOTE_OFF)
//
// stdout:
//   PSYN_META <json>        metadata, printed once at startup
//   PSYN_READY              printed once after init
//   PSYN_ACK <what>         printed after PARAM / NOTE / PANIC
//   PSYN_AUDIO <n> <b64>    audio block (interleaved int16, or mono for mono engines)
//   PSYN_FORMAT <b64>       formatted value (null-terminated, b64)
#include <math.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "psyn/psyn_plugin.h"

#define MAX_PARAMS 64
#define MAX_LAYOUT_SECTIONS 16
#define MAX_LAYOUT_SUBSECTIONS 16
#define MAX_LAYOUT_ELEMENTS_PER_SUBSECTION 64
#define MAX_VOICES 8
#define DEFAULT_SAMPLE_RATE 44100.0f
#define DEFAULT_BLOCK_SIZE 128
#define INITIAL_TEMPO 120.0f
#define INITIAL_PITCHBEND_RANGE 2.0f
#define MAX_RENDER_SAMPLES 16384

typedef struct {
    char name[64];
    float default_value;
    float min_value;
    float max_value;
    int has_default;
    int is_enum;
    int curve;              /* 0=Linear, 1=Exponential, 2=ExponentialSteep, 3=Power */
} ParamMeta;

typedef struct {
    uint8_t type;          /* 0=Empty, 1=Param, 2=SampleSlot */
    int16_t id;
} LayoutElement;

typedef struct {
    char name[64];
    LayoutElement elements[MAX_LAYOUT_ELEMENTS_PER_SUBSECTION];
    int element_count;
} LayoutSubsection;

typedef struct {
    char name[64];
    LayoutSubsection subsections[MAX_LAYOUT_SUBSECTIONS];
    int subsection_count;
} LayoutSection;

typedef struct {
    LayoutSection sections[MAX_LAYOUT_SECTIONS];
    int section_count;
} Layout;

typedef struct {
    const PsynPluginApi* api;
    PsynHostApi host;
    int param_count;
    ParamMeta params[MAX_PARAMS];
    Layout layout;
    int output_channels;   /* 1 mono, 2 stereo */
    int max_voices;        /* clamped 1..8 (device default 8) */
    void* voices[MAX_VOICES];
    uint32_t voice_seq[MAX_VOICES];
    int voice_count;
    float values[MAX_PARAMS];
    int has_values[MAX_PARAMS];
    float master_gain_db;    /* post-render gain in dB (-96 to +12, default -9) */
} Engine;

static Engine g_engine;

/* ------------------------------------------------------------------ */
/* patch store (device Patch semantics: get returns false when unset) */
/* ------------------------------------------------------------------ */
static void patch_set_param_value(void* host_patch, int param_id, bool has_val, float val, int source)
{
    (void)host_patch; (void)source;
    if (param_id < 0 || param_id >= g_engine.param_count) return;
    g_engine.has_values[param_id] = has_val ? 1 : 0;
    if (has_val) g_engine.values[param_id] = val;
}

static bool patch_get_param_value(const void* host_patch, int param_id, float* out_val)
{
    (void)host_patch;
    if (!out_val || param_id < 0 || param_id >= g_engine.param_count) return false;
    if (!g_engine.has_values[param_id]) return false;
    *out_val = g_engine.values[param_id];
    return true;
}

static bool patch_get_param_final_value(const void* host_patch, int param_id, float* out_val)
{
    /* macros are not applied in this harness (see README). */
    return patch_get_param_value(host_patch, param_id, out_val);
}

static bool patch_get_sample(const void* host_patch, int slot_id, PsynSampleData* out_sample)
{
    (void)host_patch; (void)slot_id; (void)out_sample;
    return false;  /* sample slots are not supported in this harness */
}

/* ------------------------------------------------------------------ */
/* metadata builder callbacks                                          */
/* ------------------------------------------------------------------ */
static void host_meta_set_info(void* meta_builder,
                               int output_channels, bool macros_affect_cc,
                               bool renders_aux_sends, int max_voices)
{
    (void)meta_builder; (void)macros_affect_cc; (void)renders_aux_sends;
    g_engine.output_channels = output_channels < 1 ? 1 : (output_channels > 2 ? 2 : output_channels);
    if (max_voices < 1) max_voices = 8;
    if (max_voices > MAX_VOICES) max_voices = MAX_VOICES;
    g_engine.max_voices = max_voices;
}

static void host_meta_set_param_count(void* meta_builder, int count)
{
    (void)meta_builder;
    if (count < 0) count = 0;
    if (count > MAX_PARAMS) count = MAX_PARAMS;
    g_engine.param_count = count;
}

static void host_meta_set_param(void* meta_builder, int param_id, const PsynParamDesc* desc)
{
    (void)meta_builder;
    if (!desc || param_id < 0 || param_id >= MAX_PARAMS) return;
    ParamMeta* p = &g_engine.params[param_id];
    memset(p, 0, sizeof(*p));
    if (desc->display_name) snprintf(p->name, sizeof(p->name), "%s", desc->display_name);
    p->has_default = desc->has_default ? 1 : 0;
    p->default_value = desc->default_value;
    p->min_value = desc->min_value;
    p->max_value = desc->max_value;
    p->is_enum = desc->is_enum ? 1 : 0;
    p->curve = desc->curve ? desc->curve : 0;
}

static void host_meta_add_sample_slot(void* meta_builder, const PsynSampleSlotDesc* desc)
{ (void)meta_builder; (void)desc; }

static void layout_add_elements(LayoutSubsection* sub,
                                const PsynLayoutElement* elements,
                                int count)
{
    if (!sub || !elements || count <= 0) return;
    if (count > MAX_LAYOUT_ELEMENTS_PER_SUBSECTION)
        count = MAX_LAYOUT_ELEMENTS_PER_SUBSECTION;
    for (int i = 0; i < count; i++)
    {
        sub->elements[i].type = elements[i].type;
        sub->elements[i].id = elements[i].id;
    }
    sub->element_count = count;
}

static void host_meta_add_flat_section(void* meta_builder, const char* name, const char* short_name,
                                       const PsynLayoutElement* elements, int count)
{ (void)meta_builder; (void)name; (void)short_name; (void)elements; (void)count; }

static int host_meta_add_33_section(void* meta_builder, const char* name, const char* short_name,
                                    const PsynLayoutElement* elements, int count)
{
    (void)meta_builder;
    (void)short_name;
    Layout* layout = &g_engine.layout;
    if (layout->section_count >= MAX_LAYOUT_SECTIONS) return layout->section_count - 1;
    LayoutSection* section = &layout->sections[layout->section_count++];
    snprintf(section->name, sizeof(section->name), "%s", name ? name : "");
    if (elements && count > 0)
    {
        section->subsections[0].element_count = 1;
        layout_add_elements(&section->subsections[0], elements, count);
        section->subsection_count = 1;
    }
    return layout->section_count - 1;
}

static void host_meta_add_33_subsection(void* meta_builder, int section_idx, const char* name,
                                        const PsynLayoutElement* elements, int count)
{
    (void)meta_builder;
    if (section_idx < 0 || section_idx >= g_engine.layout.section_count) return;
    LayoutSection* section = &g_engine.layout.sections[section_idx];
    if (section->subsection_count >= MAX_LAYOUT_SUBSECTIONS) return;
    LayoutSubsection* sub = &section->subsections[section->subsection_count++];
    snprintf(sub->name, sizeof(sub->name), "%s", name ? name : "");
    layout_add_elements(sub, elements, count);
}

static void host_meta_set_default_macro(void* meta_builder, int macro_idx, const PsynMacroDesc* desc)
{ (void)meta_builder; (void)macro_idx; (void)desc; }

/* ------------------------------------------------------------------ */
/* allocation + file callbacks (stubbed: no SD/sample support)         */
/* ------------------------------------------------------------------ */
static void* host_slot_alloc(size_t size, size_t alignment)
{
    (void)alignment;
    return malloc(size ? size : 1);
}

static void host_slot_free(void* ptr) { free(ptr); }

static int32_t host_read_file(const char* path, void* buffer, uint32_t max_len)
{
    (void)path; (void)buffer; (void)max_len;
    return -1;  /* no SD I/O in this harness */
}

static int32_t host_write_file(const char* path, const void* buffer, uint32_t len)
{
    (void)path; (void)buffer; (void)len;
    return -1;
}

static bool host_load_wav_file(const char* path, int16_t** out_pcm_data, uint32_t* out_sample_count,
                               uint8_t* out_channels, uint32_t* out_sample_rate)
{
    (void)path; (void)out_pcm_data; (void)out_sample_count; (void)out_channels; (void)out_sample_rate;
    return false;
}

static void host_free_wav_file(int16_t* pcm_data) { free(pcm_data); }

/* ------------------------------------------------------------------ */
/* voice lifecycle                                                     */
/* ------------------------------------------------------------------ */
static bool voice_active(void* voice)
{
    if (!g_engine.api->voice_is_active) return true;
    return g_engine.api->voice_is_active(voice);
}

static int acquire_voice(void)
{
    for (int i = 0; i < g_engine.voice_count; i++)
    {
        if (g_engine.voices[i] && !voice_active(g_engine.voices[i]))
            return i;
    }
    /* steal the least-recently-used voice */
    int best = -1;
    for (int i = 0; i < g_engine.voice_count; i++)
    {
        if (!g_engine.voices[i]) continue;
        if (best < 0 || g_engine.voice_seq[i] < g_engine.voice_seq[best]) best = i;
    }
    return best;
}

static void note_on(uint8_t note, uint8_t velocity)
{
    int idx = acquire_voice();
    if (idx < 0) return;
    g_engine.voice_seq[idx]++;
    PsynVoiceContext pctx = { INITIAL_TEMPO, INITIAL_PITCHBEND_RANGE };
    PsynMidiEvent ev = { PSYN_MIDI_NOTE_ON, 0, note, velocity, 0, 0 };
    g_engine.api->voice_on_midi_event(g_engine.voices[idx], &pctx, &ev);
}

static void note_off(uint8_t note)
{
    PsynVoiceContext pctx = { INITIAL_TEMPO, INITIAL_PITCHBEND_RANGE };
    PsynMidiEvent ev = { PSYN_MIDI_NOTE_OFF, 0, note, 0, 0, 0 };
    for (int i = 0; i < g_engine.voice_count; i++)
    {
        if (!g_engine.voices[i]) continue;
        int holds = 0;
        if (g_engine.api->voice_handles_note &&
            g_engine.api->voice_handles_note(g_engine.voices[i], note))
            holds = 1;
        if (!holds && g_engine.api->voice_get_last_note &&
            g_engine.api->voice_get_last_note(g_engine.voices[i]) == note)
            holds = 1;
        if (holds)
            g_engine.api->voice_on_midi_event(g_engine.voices[i], &pctx, &ev);
    }
}

static void panic(void)
{
    for (int i = 0; i < g_engine.voice_count; i++)
    {
        if (!g_engine.voices[i]) continue;
        if (g_engine.api->voice_reset)
        {
            g_engine.api->voice_reset(g_engine.voices[i]);
            continue;
        }
        for (int note = 0; note < 128; note++)
        {
            if (g_engine.api->voice_handles_note &&
                g_engine.api->voice_handles_note(g_engine.voices[i], (uint8_t)note))
                note_off((uint8_t)note);
        }
    }
}

static void param_change(int param_id, float value)
{
    if (param_id < 0 || param_id >= g_engine.param_count) return;
    patch_set_param_value(&g_engine, param_id, true, value, 0); /* 0 = kKnob */
    if (!g_engine.api->voice_on_param_change) return;
    for (int i = 0; i < g_engine.voice_count; i++)
    {
        if (g_engine.voices[i])
            g_engine.api->voice_on_param_change(g_engine.voices[i], param_id, true, value);
    }
}

/* ------------------------------------------------------------------ */
/* rendering                                                           */
/* ------------------------------------------------------------------ */
static void render_block(float* out_left, float* out_right)
{
    memset(out_left, 0, DEFAULT_BLOCK_SIZE * sizeof(float));
    memset(out_right, 0, DEFAULT_BLOCK_SIZE * sizeof(float));
    float tmp_left[DEFAULT_BLOCK_SIZE];
    float tmp_right[DEFAULT_BLOCK_SIZE];
    PsynVoiceContext pctx = { INITIAL_TEMPO, INITIAL_PITCHBEND_RANGE };
    int calls = 0;
    for (int i = 0; i < g_engine.voice_count; i++)
    {
        void* v = g_engine.voices[i];
        if (!v) continue;
        /* First voice renders directly into the output; the rest render
           into scratch and accumulate (same scheme as the device). */
        if (calls == 0 && g_engine.api->voice_render_audio)
        {
            g_engine.api->voice_render_audio(v, &pctx, out_left, out_right, NULL, 0);
            calls++;
        }
        else if (g_engine.api->voice_render_audio)
        {
            memset(tmp_left, 0, sizeof(tmp_left));
            memset(tmp_right, 0, sizeof(tmp_right));
            g_engine.api->voice_render_audio(v, &pctx, tmp_left, tmp_right, NULL, 0);
            for (int k = 0; k < DEFAULT_BLOCK_SIZE; k++)
            {
                out_left[k] += tmp_left[k];
                out_right[k] += tmp_right[k];
            }
            calls++;
        }
    }
    /* post-process the mixed block from the first voice that supports it */
    for (int i = 0; i < g_engine.voice_count; i++)
    {
        void* v = g_engine.voices[i];
        if (v && g_engine.api->voice_render_post_process)
        {
            g_engine.api->voice_render_post_process(v, &pctx, out_left, out_right);
            break;
        }
    }
}

static int16_t float_to_int16(float f)
{
    float v = f * 32767.0f;
    if (v > 32767.0f) v = 32767.0f;
    if (v < -32768.0f) v = -32768.0f;
    return (int16_t)lrintf(v);
}

static void render_samples(uint32_t count, int16_t** out_pcm, int* out_channels)
{
    int channels = g_engine.output_channels > 1 ? 2 : 1;
    *out_channels = channels;
    int16_t* pcm = malloc((size_t)count * channels * sizeof(int16_t));
    if (!pcm) { *out_pcm = NULL; *out_channels = 0; return; }
    float block_left[DEFAULT_BLOCK_SIZE];
    float block_right[DEFAULT_BLOCK_SIZE];
    float gain = powf(10.0f, g_engine.master_gain_db / 20.0f);
    uint32_t done = 0;
    while (done < count)
    {
        render_block(block_left, block_right);
        uint32_t take = count - done;
        if (take > DEFAULT_BLOCK_SIZE) take = DEFAULT_BLOCK_SIZE;
        for (uint32_t i = 0; i < take; i++)
        {
            int16_t l = float_to_int16(block_left[i] * gain);
            int16_t r = channels > 1 ? float_to_int16(block_right[i] * gain) : l;
            pcm[(size_t)(done + i) * channels] = l;
            if (channels > 1) pcm[(size_t)(done + i) * channels + 1] = r;
        }
        done += take;
    }
    *out_pcm = pcm;
}

/* ------------------------------------------------------------------ */
/* helpers: base64 + JSON                                              */
/* ------------------------------------------------------------------ */
static const char B64[] = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";

static void b64_encode(const uint8_t* data, size_t len, char* out)
{
    size_t i = 0, o = 0;
    while (i + 2 < len)
    {
        uint32_t n = ((uint32_t)data[i] << 16) | ((uint32_t)data[i + 1] << 8) | data[i + 2];
        out[o++] = B64[(n >> 18) & 0x3F];
        out[o++] = B64[(n >> 12) & 0x3F];
        out[o++] = B64[(n >> 6) & 0x3F];
        out[o++] = B64[n & 0x3F];
        i += 3;
    }
    if (i < len)
    {
        uint32_t n = (uint32_t)data[i] << 16;
        out[o++] = B64[(n >> 18) & 0x3F];
        if (i + 1 >= len)
        {
            out[o++] = B64[(n >> 12) & 0x3F];
            out[o++] = '=';
            out[o++] = '=';
        }
        else
        {
            n |= (uint32_t)data[i + 1] << 8;
            out[o++] = B64[(n >> 12) & 0x3F];
            if (i + 2 >= len)
            {
                out[o++] = B64[(n >> 6) & 0x3F];
                out[o++] = '=';
            }
            else
            {
                n |= (uint32_t)data[i + 2];
                out[o++] = B64[(n >> 6) & 0x3F];
                out[o++] = B64[n & 0x3F];
            }
        }
    }
    out[o] = '\0';
}

static void json_escape(const char* s, char* out, size_t out_sz)
{
    size_t o = 0;
    for (const char* p = s; *p && o + 16 < out_sz; p++)
    {
        char c = *p;
        switch (c)
        {
            case '"':  if (o + 2 < out_sz) { out[o++] = '\\'; out[o++] = '"'; } break;
            case '\\': if (o + 2 < out_sz) { out[o++] = '\\'; out[o++] = '\\'; } break;
            case '\n': if (o + 2 < out_sz) { out[o++] = '\\'; out[o++] = 'n'; } break;
            case '\r': if (o + 2 < out_sz) { out[o++] = '\\'; out[o++] = 'r'; } break;
            case '\t': if (o + 2 < out_sz) { out[o++] = '\\'; out[o++] = 't'; } break;
            default:
                if ((uint8_t)c < 0x20)
                {
                    o += (size_t)snprintf(out + o, out_sz - o, "\\u%04x", (uint8_t)c);
                }
                else if (o + 1 < out_sz)
                {
                    out[o++] = c;
                }
                break;
        }
    }
    out[o] = '\0';
}

static size_t append_layout_elements(char* buf, size_t o, size_t end,
                                     const LayoutSubsection* sub)
{
    o += (size_t)snprintf(buf + o, end - o, "\"params\":[");
    int first = 1;
    for (int i = 0; i < sub->element_count && o < end; i++)
    {
        if (sub->elements[i].type == 1)
        {
            if (!first) o += (size_t)snprintf(buf + o, end - o, ",");
            o += (size_t)snprintf(buf + o, end - o, "%d", sub->elements[i].id);
            first = 0;
        }
    }
    return o + (size_t)snprintf(buf + o, end - o, "]");
}

static size_t append_layout(char* buf, size_t o, size_t end)
{
    o += (size_t)snprintf(buf + o, end - o, ",\"layout\":{\"sections\":[");
    for (int i = 0; i < g_engine.layout.section_count && o < end; i++)
    {
        const LayoutSection* section = &g_engine.layout.sections[i];
        if (i > 0) o += (size_t)snprintf(buf + o, end - o, ",");
        char esc[80];
        json_escape(section->name, esc, sizeof(esc));
        o += (size_t)snprintf(buf + o, end - o,
                              "{\"name\":\"%s\",\"subsections\":[", esc);
        for (int j = 0; j < section->subsection_count && o < end; j++)
        {
            const LayoutSubsection* sub = &section->subsections[j];
            if (j > 0) o += (size_t)snprintf(buf + o, end - o, ",");
            json_escape(sub->name, esc, sizeof(esc));
            o += (size_t)snprintf(buf + o, end - o, "{\"name\":\"%s\",", esc);
            o = append_layout_elements(buf, o, end, sub);
            o += (size_t)snprintf(buf + o, end - o, "}");
        }
        o += (size_t)snprintf(buf + o, end - o, "]}");
    }
    return o + (size_t)snprintf(buf + o, end - o, "]}");
}

static void print_meta(const char* name)
{
    char buf[65536];
    size_t end = sizeof(buf) - 1;
    size_t o = 0;
    o += (size_t)snprintf(buf + o, end - o,
                          "PSYN_META {\"name\":\"%s\",\"output_channels\":%d,\"max_voices\":%d,"
                          "\"block_size\":%d,\"sample_rate\":%d,\"params\":[",
                          name, g_engine.output_channels, g_engine.max_voices,
                          DEFAULT_BLOCK_SIZE, (int)DEFAULT_SAMPLE_RATE);
    for (int i = 0; i < g_engine.param_count && o < end; i++)
    {
        ParamMeta* p = &g_engine.params[i];
        char esc[160];
        json_escape(p->name, esc, sizeof(esc));
        if (i > 0) o += (size_t)snprintf(buf + o, end - o, ",");
        o += (size_t)snprintf(buf + o, end - o,
                              "{\"name\":\"%s\",\"default\":%.8g,\"has_default\":%d,\"min\":%.8g,\"max\":%.8g,\"is_enum\":%d,\"curve\":%d}",
                              esc, p->default_value, p->has_default, p->min_value, p->max_value, p->is_enum, p->curve);
    }
    o += (size_t)snprintf(buf + o, end - o, "]");
    o = append_layout(buf, o, end);
    o += (size_t)snprintf(buf + o, end - o, "}");
    printf("%s\n", buf);
    fflush(stdout);
}

/* ------------------------------------------------------------------ */
/* init + command loop                                                 */
/* ------------------------------------------------------------------ */
static void init_patch_defaults(void)
{
    for (int i = 0; i < g_engine.param_count; i++)
    {
        ParamMeta* p = &g_engine.params[i];
        if (p->has_default)
        {
            g_engine.values[i] = p->default_value;
            g_engine.has_values[i] = 1;
        }
        else
        {
            g_engine.values[i] = (p->min_value + p->max_value) * 0.5f;
            g_engine.has_values[i] = 1;
        }
    }
}

static void start(const char* name)
{
    memset(&g_engine, 0, sizeof(g_engine));
    g_engine.output_channels = 2;   /* device default: stereo */
    g_engine.max_voices = 8;        /* device default: 8 voices */
    g_engine.master_gain_db = -9.0f; /* device default */

    g_engine.host.api_version = 1;
    g_engine.host.sample_rate = DEFAULT_SAMPLE_RATE;
    g_engine.host.block_size = DEFAULT_BLOCK_SIZE;
    g_engine.host.slot_alloc = host_slot_alloc;
    g_engine.host.slot_free = host_slot_free;
    g_engine.host.patch_get_param_value = patch_get_param_value;
    g_engine.host.patch_get_param_final_value = patch_get_param_final_value;
    g_engine.host.patch_set_param_value = patch_set_param_value;
    g_engine.host.patch_get_sample = patch_get_sample;
    g_engine.host.meta_set_info = host_meta_set_info;
    g_engine.host.meta_set_param_count = host_meta_set_param_count;
    g_engine.host.meta_set_param = host_meta_set_param;
    g_engine.host.meta_add_sample_slot = host_meta_add_sample_slot;
    g_engine.host.meta_add_flat_section = host_meta_add_flat_section;
    g_engine.host.meta_add_33_section = host_meta_add_33_section;
    g_engine.host.meta_add_33_subsection = host_meta_add_33_subsection;
    g_engine.host.meta_set_default_macro = host_meta_set_default_macro;
    g_engine.host.read_file = host_read_file;
    g_engine.host.write_file = host_write_file;
    g_engine.host.load_wav_file = host_load_wav_file;
    g_engine.host.free_wav_file = host_free_wav_file;

    extern const PsynPluginApi* psyn_plugin_entry(const PsynHostApi* host);
    const PsynPluginApi* api = psyn_plugin_entry(&g_engine.host);
    if (!api)
    {
        fprintf(stderr, "PSYN_HOST_ERR: psyn_plugin_entry returned NULL\n");
        exit(1);
    }
    g_engine.api = api;

    api->create_metadata(&g_engine, &g_engine);

    init_patch_defaults();

    if (api->create_voice)
    {
        for (int i = 0; i < g_engine.max_voices; i++)
        {
            void* v = api->create_voice(i);
            g_engine.voices[i] = v;
            if (v && api->voice_set_patch)
                api->voice_set_patch(v, &g_engine);
        }
        g_engine.voice_count = g_engine.max_voices;
    }

    print_meta(name);
    printf("PSYN_READY\n");
    fflush(stdout);
}

static void command_loop(void)
{
    char line[1024];
    while (fgets(line, sizeof(line), stdin))
    {
        line[strcspn(line, "\r\n")] = '\0';
        if (line[0] == '\0') continue;

        if (strncmp(line, "PARAM", 5) == 0)
        {
            int id = -1;
            float value = 0.0f;
            if (sscanf(line, "PARAM %d %f", &id, &value) >= 2)
            {
                param_change(id, value);
                printf("PSYN_ACK param ok\n");
                fflush(stdout);
            }
        }
        else if (strncmp(line, "NOTE ", 5) == 0)
        {
            char action[8] = {0};
            int note = -1, vel = 0;
            if (sscanf(line, "NOTE %7s", action) == 1)
            {
                if (strcmp(action, "on") == 0)
                {
                    if (sscanf(line, "NOTE on %d %d", &note, &vel) == 2 && note >= 0 && note < 128)
                    {
                        if (vel < 1) vel = 1;
                        if (vel > 127) vel = 127;
                        note_on((uint8_t)note, (uint8_t)vel);
                        printf("PSYN_ACK note on\n");
                        fflush(stdout);
                    }
                }
                else if (strcmp(action, "off") == 0)
                {
                    if (sscanf(line, "NOTE off %d", &note) == 1 && note >= 0 && note < 128)
                    {
                        note_off((uint8_t)note);
                        printf("PSYN_ACK note off\n");
                        fflush(stdout);
                    }
                }
            }
        }
        else if (strncmp(line, "RENDER", 6) == 0)
        {
            uint32_t n = 0;
            if (sscanf(line, "RENDER %u", &n) == 1 && n > 0 && n <= MAX_RENDER_SAMPLES)
            {
                int16_t* pcm = NULL;
                int channels = 0;
                render_samples(n, &pcm, &channels);
                if (!pcm)
                {
                    printf("PSYN_AUDIO 0 \n");
                    fflush(stdout);
                    continue;
                }
                size_t bytes = (size_t)n * channels * sizeof(int16_t);
                /* allocate b64 buffer: 4/3 * bytes + padding */
                size_t b64_len = ((bytes + 2) / 3) * 4 + 8;
                char* b64 = malloc(b64_len);
                b64_encode((const uint8_t*)pcm, bytes, b64);
                printf("PSYN_AUDIO %u %s\n", n, b64);
                fflush(stdout);
                free(b64);
                free(pcm);
            }
        }
        else if (strncmp(line, "FORMAT", 6) == 0)
        {
            int id = -1;
            float value = 0.0f;
            if (sscanf(line, "FORMAT %d %f", &id, &value) >= 2)
            {
                char out[64];
                out[0] = '\0';
                if (g_engine.api->format_param && id >= 0 && id < g_engine.param_count)
                {
                    g_engine.api->format_param(&g_engine, id, value, out, sizeof(out));
                }
                size_t out_len = strlen(out);
                size_t b64_len = ((out_len + 2) / 3) * 4 + 8;
                char* b64 = malloc(b64_len);
                b64_encode((const uint8_t*)out, out_len, b64);
                printf("PSYN_FORMAT %s\n", b64);
                fflush(stdout);
                free(b64);
            }
        }
        else if (strncmp(line, "PANIC", 5) == 0)
        {
            panic();
            printf("PSYN_ACK panic\n");
            fflush(stdout);
        }
        else if (strncmp(line, "GAIN", 4) == 0)
        {
            float db = -9.0f;
            if (sscanf(line, "GAIN %f", &db) == 1)
            {
                if (db < -30.0f) db = -30.0f;
                if (db > 12.0f) db = 12.0f;
                g_engine.master_gain_db = db;
                printf("PSYN_ACK gain %.1f\n", db);
                fflush(stdout);
            }
        }
        else if (strncmp(line, "VOICES", 6) == 0)
        {
            int n = 0;
            if (sscanf(line, "VOICES %d", &n) == 1)
            {
                if (n < 1) n = 1;
                if (n > g_engine.max_voices) n = g_engine.max_voices;
                g_engine.voice_count = n;
                printf("PSYN_ACK voices %d\n", n);
                fflush(stdout);
            }
        }
    }
}

int main(int argc, char** argv)
{
    const char* name = (argc > 1) ? argv[1] : "psyn";
    start(name);
    command_loop();
    /* destroy voices on the way out */
    if (g_engine.api && g_engine.api->destroy_voice)
    {
        for (int i = 0; i < g_engine.voice_count; i++)
        {
            if (g_engine.voices[i])
                g_engine.api->destroy_voice(g_engine.voices[i]);
        }
    }
    return 0;
}
