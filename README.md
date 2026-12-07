# psyn-omm — Polyend synth engines on my machine

Develop and test Polyend Tracker `.psyn` synth engines on your own
machine: write the engine in C or C++20, run it live in a browser, tweak its
parameters with the mouse, and play the notes with the keyboard. No Tracker
hardware and no ARM cross-toolchain.

![PSYN-OMM browser interface](psyn-omm.png)

## How it works

A `.psyn` engine is C or C++20 code implementing `psyn_plugin_entry()`, which
returns a vtable of callbacks (`create_metadata`, `create_voice`,
`voice_on_midi_event`, `voice_render_audio`, …). The Tracker calls that
`PsynPluginApi` and supplies a host: sample rate, block size, patch-param
store, metadata builder, voice lifecycle, and (for sample-based engines) a
sample slot.

This harness reproduces that host on your desktop:

- `host.c` reimplements the host side natively (C11, links with any pure-C or
  C++20 engine). It prints the engine's metadata (parameters, channels,
  voices), then runs a stdin/stdout command loop that keeps the engine alive.
- `psyn_omm.py` compiles the engine natively (`cc` for `.c`, `clang++` for
  `.cpp` with small harness-local shims), spawns the host, and serves a
  localhost browser page. The page plays the engine in real time (Web Audio,
  1024-sample blocks with a lookahead queue), shows every parameter as a
  slider/select (tweaked live with the mouse — the host pushes
  `voice_on_param_change` to every voice, exactly like the device), and a
  4-octave keybed driven by the computer keyboard (computer keys, held notes,
  velocity slider, octave shift, panic).

Because the exact same C/C++ source runs on the desktop and on the device,
what you hear in the browser is what the Tracker will produce.

### C++ engines (CHIP)

The `CHIP` engine is C++20 and depends on ARM-tuned vendored headers
(`tiny/optional.h` is only x86-aware, `enum_util.h` mis-parses anonymous
namespaces on Apple Clang). The harness works around this with harness-local
shims — nothing in the tracker-ce checkout is modified:

- `native_compat.h` (`-include`): force the x64 optional sentinel, define
  `_GLIBCXX_THROW_OR_ABORT` to `abort()`.
- `native_inc/enum_util.h`: a copy of the vendored header with a small
  fix so tokens like `polysynth::(anonymous namespace)::E::kValue` parse
  on Apple Clang.

The C harness compiles with plain `cc` (no shims needed); C++ engines
compile with `clang++` and the same flags as the tracker-ce `.psyn` Makefile
minus the ARM-only triples.

## Needs a tracker-ce checkout

This folder only holds the dev tools. The actual SDK —
`synth-plugin-sdk/include/psyn/psyn_plugin.h`, `synth/include/`, and the
reference engines — lives in the repo at `../tracker-ce/synth-plugin-sdk/` by
default. Override the location with the `PSYN_SDK` env var, e.g.:

```
PSYN_SDK=/path/to/tracker-ce/synth-plugin-sdk
```

Official Polyend tracker-ce repo: https://github.com/polyend/tracker-ce

## Install

With [uv](https://docs.astral.sh/uv/) installed:

```
uv sync
```

## Usage

```
uv run psyn_omm.py ../tracker-ce/synth-plugin-sdk/examples/simple_sine.c
uv run psyn_omm.py ../tracker-ce/synth-plugin-sdk/engines/chip.cpp
```

A browser opens with:

- **Output**: a live rolling waveform scope and a log-frequency spectrum
  analyzer of the engine output, side by side on wide screens.
- **Keybed**: 4 octaves (default C4–B7). Click keys or type on the computer
  keyboard. `Vel` and the `−`/`+` octave buttons shape sound.
- **Parameters**: one slider or select per parameter, initialized to the
  engine's defaults, with the engine's own formatted value shown next to
  each control. When the engine declares its device layout, controls appear
  as tabs — one per section, subsections inside — otherwise they remain in a
  flat list. `Reset` restores every parameter to its default. Drag them and
  hear the change immediately — no Run button, no batch processing.

The engine runs live from the first note press — the audio pipeline starts
automatically when you press a key (browser autoplay rules require a user
gesture). `Panic` releases all notes. The scope keeps the last audio snapshot
on the screen once the notes are released.

## Tests

```
uv run pytest                        # all tests
uv run pytest test_psyn_omm.py       # all tests
```

Requires: `cc` (C engines), `clang++` (C++ engines), Python 3.9+.

Note: this harness produces native host binaries for testing only. Real
hardware `.psyn` files are built by the tracker-ce repo (`make psyn`, CI
artifact `polyend-tracker-ce-psyn`).

## Shortcuts (documented)

- No macros, no sample slots, no randomize-patch, no pitch bend — ignored or
  stubbed (file I/O callbacks return errors). Engines that rely on them will
  not function.
- Polyphony is unchanged (8-voice pool, first voice renders directly into
  the output, the rest accumulate — same scheme as the device).
- Post-process is applied once per block by the first voice that has it,
  like the device.
- `maxVoices` from metadata is clamped to 8 (the `.psyn` header default).
- Values are rendered in int16 for the browser; the audio path is a
  lookahead queue, not a real-time audio device.
