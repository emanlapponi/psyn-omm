#!/usr/bin/env python3
"""PSYN-OMM: turn one synth engine (.c or .cpp) into a live browser app.

Usage:
    python3 psyn_omm.py ENGINE [--no-browser] [--port N]

The engine is compiled natively and run by host.c, which reimplements the
Polyend .psyn host API (PsynHostApi) for a desktop machine. A localhost page
shows the engine's parameters as live sliders (tweak them while sounding),
provides a keyboard (computer keys + clickable keybed), and plays audio in
real time through the Web Audio API.

The plugin is compiled natively:
  - C  (.c/.h/…): cc  -std=c11
  - C++ (.cpp/.cc/…): clang++ with small harness-local shims (native_compat.h,
    native_inc/enum_util.h) so ARM-tuned vendored headers build on a desktop.

Deps are resolved from the tracker-ce checkout at ../tracker-ce/synth-plugin-sdk
(override: PSYN_SDK).
"""
import argparse
import array
import base64
import io
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

HERE = os.path.dirname(os.path.abspath(__file__))  # psyn-omm (psyn_omm.py, host.c)
SDK_DIR = os.environ.get("PSYN_SDK") or os.path.normpath(
    os.path.join(HERE, "..", "tracker-ce", "synth-plugin-sdk"))
REPO_ROOT = os.path.normpath(os.path.join(SDK_DIR, ".."))
CACHE_DIR = os.path.join(tempfile.gettempdir(), "psyn-omm")

# Resolved for C++ engines (same include set as the tracker-ce Makefile).
CPP_INCLUDES = [
    "-I" + SDK_DIR + "/include",
    "-I" + os.path.join(REPO_ROOT, "synth", "include"),
    "-I" + os.path.join(REPO_ROOT, "synth", "config"),
    "-I" + os.path.join(REPO_ROOT, "util", "include"),
    "-I" + os.path.join(REPO_ROOT, "util", "3rdparty"),
]

CPP_CFLAGS = [
    "-std=c++20",
    "-include", "cstdint",
    "-felide-constructors",
    "-fno-exceptions",
    "-fno-rtti",
    "-fno-threadsafe-statics",
    "-fcheck-new",
    "-Wall",
    "-fno-builtin",
    "-ffunction-sections",
    "-fdata-sections",
    "-O2",
    "-DNDEBUG",
    "-DPRODUCT=WAVE",
    "-DPRODUCT_WAVE",
]

C_CFLAGS = ["-std=c11", "-O2"]

BLOCK_SIZE = 128
SAMPLE_RATE = 44100
RENDER_BLOCK = 1024
PG = {}  # shared app state (set by create_app)


def parse_name(src):
    m = re.search(r"//\s*PSYN_NAME:\s*(.+)", src)
    return m.group(1).strip() if m else None


def load_engine(path):
    src = open(path).read()
    ext = os.path.splitext(path)[1].lower()
    is_cpp = ext in (".cpp", ".cc", ".cxx", ".C", ".c++")
    if ext == ".c":
        is_cpp = False
    elif ext not in (".cpp", ".cc", ".cxx", ".C", ".c++"):
        raise RuntimeError(f"unsupported engine extension: {ext} (expected .c or .cpp)")
    name = parse_name(src) or os.path.splitext(os.path.basename(path))[0]
    return {"path": os.path.abspath(path), "name": name, "is_cpp": is_cpp}


def compile_engine(engine):
    os.makedirs(CACHE_DIR, exist_ok=True)
    stem = os.path.splitext(os.path.basename(engine["path"]))[0]
    binary = os.path.join(CACHE_DIR, stem + ".bin")
    src = engine["path"]
    host_c = os.path.join(HERE, "host.c")
    if os.path.exists(binary) and os.path.getmtime(binary) >= os.path.getmtime(src) \
            and os.path.getmtime(binary) >= os.path.getmtime(host_c):
        return binary
    cpp = engine["is_cpp"]
    clang = shutil.which("clang++")
    cc = shutil.which("cc") or "cc"
    if cpp:
        if not clang:
            raise RuntimeError("clang++ not found — needed to compile C++ engines")
        engine_o = os.path.join(CACHE_DIR, stem + ".o")
        args_cpp = [clang, *CPP_CFLAGS,
                    "-include", os.path.join(HERE, "native_compat.h"),
                    "-I" + os.path.join(HERE, "native_inc"),
                    *CPP_INCLUDES,
                    "-c", src, "-o", engine_o]
        r = subprocess.run(args_cpp, capture_output=True)
        if r.returncode != 0:
            err = r.stderr.decode().strip()
            raise RuntimeError(
                "clang++ failed — see error above\n" +
                ("\n".join(err.splitlines()[-6:]) if err else "(no stderr)"))
        host_o = os.path.join(CACHE_DIR, "host.o")
        args_host = [cc, *C_CFLAGS, "-I" + os.path.join(SDK_DIR, "include"),
                     "-c", host_c, "-o", host_o]
        r = subprocess.run(args_host, capture_output=True)
        if r.returncode != 0:
            err = r.stderr.decode().strip()
            raise RuntimeError(
                "cc failed on host.c\n" + ("\n".join(err.splitlines()[-6:]) if err else "(no stderr)"))
        args_link = [clang, host_o, engine_o, "-lm", "-o", binary]
        r = subprocess.run(args_link, capture_output=True)
        if r.returncode != 0:
            err = r.stderr.decode().strip()
            raise RuntimeError("linker failed\n" + ("\n".join(err.splitlines()[-6:]) if err else "(no stderr)"))
    else:
        args = [cc, *C_CFLAGS, "-I" + os.path.join(SDK_DIR, "include"),
                src, host_c, "-lm", "-o", binary]
        r = subprocess.run(args, capture_output=True)
        if r.returncode != 0:
            err = r.stderr.decode().strip()
            raise RuntimeError(
                "cc failed\n" + ("\n".join(err.splitlines()[-6:]) if err else "(no stderr)"))
    return binary


def reader_loop(proc, q):
    try:
        for raw in proc.stdout:
            line = raw.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            if line.startswith("PSYN_META "):
                try:
                    payload = json.loads(line[len("PSYN_META "):])
                    q.put(("meta", payload))
                except json.JSONDecodeError:
                    q.put(("meta_error", None))
            elif line.startswith("PSYN_AUDIO "):
                parts = line.split(" ", 2)
                try:
                    q.put(("audio", (int(parts[1]), parts[2])))
                except (IndexError, ValueError):
                    pass
            elif line.startswith("PSYN_FORMAT "):
                try:
                    q.put(("format", base64.b64decode(line[len("PSYN_FORMAT "):]).decode("utf-8", errors="replace")))
                except Exception:
                    pass
            elif line.startswith("PSYN_ACK "):
                q.put(("ack", line[len("PSYN_ACK "):]))
            elif line == "PSYN_READY":
                q.put(("ready", True))
    except Exception:
        pass


def stderr_loop(proc):
    try:
        for raw in proc.stderr:
            line = raw.decode("utf-8", errors="replace").rstrip("\n")
            if line:
                print("[host] " + line, file=sys.stderr)
    except Exception:
        pass


def watch_host(proc, q):
    """Print a clear message when the host process dies."""
    code = proc.wait()
    if code < 0:
        import signal as _sig
        try:
            name = _sig.Signals(-code).name
        except ValueError:
            name = str(-code)
        print(f"[host] CRASHED: killed by signal {name} ({-code})", file=sys.stderr)
        q.put(("host_dead", {"signal": name}))
    else:
        print(f"[host] exited with code {code}", file=sys.stderr)
        q.put(("host_dead", {"code": code}))


def create_app(engine_path):
    engine = load_engine(engine_path)
    binary = compile_engine(engine)

    proc = subprocess.Popen([binary, engine["name"]],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, bufsize=0)

    q = queue.Queue()
    t = threading.Thread(target=reader_loop, args=(proc, q), daemon=True)
    t.start()
    t2 = threading.Thread(target=stderr_loop, args=(proc,), daemon=True)
    t2.start()
    t3 = threading.Thread(target=watch_host, args=(proc, q), daemon=True)
    t3.start()

    PG["proc"] = proc
    PG["queue"] = q
    PG["lock"] = threading.Lock()

    # Wait for the metadata line (host prints PSYN_META + PSYN_READY at startup).
    meta = None
    deadline = time.time() + 20.0
    while meta is None and time.time() < deadline:
        try:
            kind, payload = q.get(timeout=0.1)
        except queue.Empty:
            continue
        if kind == "meta":
            meta = payload
        elif kind == "meta_error":
            raise RuntimeError("host returned invalid metadata JSON")
    if meta is None:
        proc.kill()
        raise RuntimeError("host failed to report metadata — dead or crashed at startup")
    meta["name"] = engine["name"]
    meta["is_cpp"] = engine["is_cpp"]
    PG["engine"] = engine
    PG["binary"] = binary
    PG["meta"] = meta
    PG["stdin_lock"] = threading.Lock()
    PG["meta_ready"] = True

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _json(self, obj, code=200):
            data = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _body(self):
            ln = int(self.headers.get("Content-Length", 0))
            raw = self.rfile.read(ln) if ln else b""
            try:
                return json.loads(raw or b"{}")
            except Exception:
                return None

        def do_GET(self):
            split = urlsplit(self.path)
            if split.path in ("/", "/index.html"):
                data = APP_HTML.encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            elif split.path == "/meta":
                self._json(PG["meta"])
            else:
                self._json({"error": "not found"}, 404)

        def do_POST(self):
            split = urlsplit(self.path)
            body = self._body()
            if body is None:
                self._json({"error": "bad request"}, 400)
                return
            if split.path == "/param":
                try:
                    id_ = int(body.get("id"))
                    value = float(body.get("value"))
                except Exception:
                    self._json({"error": "bad param body"}, 400)
                    return
                try:
                    ipc(f"PARAM {id_} {value:.6f}", "ack")
                    self._json({"ok": True, "id": id_, "value": value})
                except Exception as e:
                    self._json({"error": str(e)}, 500)
            elif split.path == "/note":
                try:
                    note = int(body.get("note"))
                    vel = int(body.get("vel", 100))
                    on = bool(body.get("on", True))
                except Exception:
                    self._json({"error": "bad note body"}, 400)
                    return
                if not (0 <= note <= 127):
                    self._json({"error": "note out of range"}, 400)
                    return
                if vel < 1:
                    vel = 1
                if vel > 127:
                    vel = 127
                cmd = f"NOTE on {note} {vel}" if on else f"NOTE off {note} 0"
                try:
                    ipc(cmd, "ack")
                    self._json({"ok": True})
                except Exception as e:
                    self._json({"error": str(e)}, 500)
            elif split.path == "/render":
                try:
                    n = int(body.get("n", RENDER_BLOCK))
                except Exception:
                    self._json({"error": "bad render body"}, 400)
                    return
                if n <= 0 or n > 16384:
                    self._json({"error": "render n out of range"}, 400)
                    return
                try:
                    payload = ipc(f"RENDER {n}", "audio")
                    pn, b64 = payload
                    chans = PG["meta"]["output_channels"]
                    self._json({"n": pn, "channels": chans, "b64": b64})
                except Exception as e:
                    self._json({"error": str(e)}, 500)
            elif split.path == "/format":
                try:
                    id_ = int(body.get("id"))
                    value = float(body.get("value"))
                except Exception:
                    self._json({"error": "bad format body"}, 400)
                    return
                try:
                    text = ipc(f"FORMAT {id_} {value:.6f}", "format")
                    self._json({"text": text})
                except Exception as e:
                    self._json({"error": str(e)}, 500)
            elif split.path == "/panic":
                try:
                    ipc("PANIC", "ack")
                    self._json({"ok": True})
                except Exception as e:
                    self._json({"error": str(e)}, 500)
            elif split.path == "/gain":
                try:
                    db = float(body.get("db", -9.0))
                except Exception:
                    self._json({"error": "bad gain body"}, 400)
                    return
                try:
                    ipc(f"GAIN {db:.1f}", "ack")
                    self._json({"ok": True, "db": db})
                except Exception as e:
                    self._json({"error": str(e)}, 500)
            elif split.path == "/voices":
                try:
                    n = int(body.get("n", 8))
                except Exception:
                    self._json({"error": "bad voices body"}, 400)
                    return
                try:
                    ipc(f"VOICES {n}", "ack")
                    self._json({"ok": True, "n": n})
                except Exception as e:
                    self._json({"error": str(e)}, 500)
            else:
                self._json({"error": "not found"}, 404)

    def ipc(cmd, response_kind, timeout=8.0):
        proc = PG["proc"]
        if proc.poll() is not None:
            raise RuntimeError("host process is dead")
        with PG["lock"]:
            proc.stdin.write((cmd + "\n").encode("utf-8"))
            proc.stdin.flush()
            q = PG["queue"]
            deadline = time.time() + timeout
            while time.time() < deadline:
                try:
                    kind, payload = q.get(timeout=0.05)
                except queue.Empty:
                    continue
                if kind == response_kind:
                    return payload
            raise RuntimeError("host timed out on " + cmd)

    PG["ipc"] = ipc

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    return {"server": server, "port": server.server_address[1], "meta": PG["meta"],
            "process": proc, "engine": engine, "binary": binary}


APP_HTML = r"""<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>PSYN-OMM</title>
<style>
  :root { color-scheme: dark; --bg: #111719; --surface: #192124; --line: #334044; --text: #e6eeec; --muted: #a2b3b0; --accent: #b6dfcf; }
  * { box-sizing: border-box; }
  body { margin: 0; background: var(--bg); color: var(--text); font: 14px/1.5 system-ui, -apple-system, sans-serif; }
  .shell { max-width: 1440px; margin: 0 auto; padding: 16px; height: 100vh; display: flex; flex-direction: column; }
  header { display: flex; flex-wrap: wrap; align-items: end; justify-content: space-between; gap: 16px; padding-bottom: 12px; border-bottom: 1px solid var(--line); }
  .eyebrow, .section-label { font: 600 11px/1.4 ui-monospace, Menlo, monospace; letter-spacing: .12em; text-transform: uppercase; color: var(--muted); }
  .eyebrow { color: var(--accent); margin-bottom: 4px; }
  h1 { margin: 0; font-size: clamp(20px, 2.5vw, 28px); letter-spacing: -.035em; font-weight: 600; line-height: 1.15; }
  #badges { display: flex; flex-wrap: wrap; gap: 8px; }
  .badge { padding: 4px 7px; border: 1px solid var(--line); color: var(--muted); font: 11px/1.4 ui-monospace, Menlo, monospace; border-radius: 3px; }
  .badge.live { color: #14221e; background: var(--accent); border-color: var(--accent); }
  .controls { display: flex; flex-wrap: wrap; gap: 10px; align-items: center; padding: 10px 0; }
  button, select { font: inherit; color: var(--text); background: #222c2f; border: 1px solid #415054; border-radius: 4px; }
  button { min-height: 40px; padding: 8px 14px; cursor: pointer; font-weight: 550; }
  button:hover { background: #303e41; border-color: #6a807c; }
  button.primary { background: var(--accent); border-color: var(--accent); color: #14221e; }
  button.primary:hover { background: #d3eee3; border-color: #d3eee3; }
  button.danger { color: #ffb3a7; }
  button:disabled { opacity: .5; cursor: default; }
  :focus-visible { outline: 2px solid #c5ebdc; outline-offset: 3px; }
  .control-group { display: flex; align-items: center; gap: 10px; padding: 4px 8px 4px 10px; border: 1px solid var(--line); border-radius: 5px; background: var(--surface); }
  .control-group .cg-label { color: var(--muted); font: 600 10px/1.4 ui-monospace, Menlo, monospace; letter-spacing: .12em; text-transform: uppercase; }
  .control-group output { color: var(--accent); font: 12px/1.4 ui-monospace, Menlo, monospace; min-width: 3.2em; text-align: center; }
  .control-group input[type=range] { width: 130px; accent-color: var(--accent); cursor: pointer; }
  .control-group button { min-height: 32px; padding: 4px 12px; font-size: 18px; }
  .workspace { display: flex; flex-direction: column; border: 1px solid var(--line); background: var(--surface); flex: 1; min-height: 0; }
  .pad-panel, .param-panel { min-width: 0; padding: 16px; }
  .pad-panel { flex: 0 0 auto; }
  .param-panel { flex: 1; min-height: 0; display: flex; flex-direction: column; border-top: 1px solid var(--line); }
  .panel-head { display: flex; justify-content: space-between; align-items: center; gap: 12px; margin-bottom: 14px; flex-shrink: 0; }
  .panel-hint { color: var(--muted); font: 11px/1.4 ui-monospace, Menlo, monospace; }
.reset-btn { min-height: 28px; min-width: 0; padding: 2px 12px; font-size: 12px; color: var(--muted); }
.reset-btn:hover { color: var(--text); border-color: #6a807c; }
  #visualization { display: flex; flex-direction: column; gap: 8px; margin-bottom: 12px; }
  #scope, #spectrum { display: block; width: 100%; height: 168px; background: #101719; border: 1px solid #303d40; border-radius: 3px; }
  @media (min-width: 900px) {
    #visualization { flex-direction: row; }
    #scope, #spectrum { flex: 1; min-width: 0; }
  }
  #keybed { display: flex; gap: 6px; margin-top: 10px; user-select: none; touch-action: none; }
  .octave { flex: 1; display: flex; position: relative; height: 78px; background: #222c2f; border-radius: 6px; overflow: hidden; }
  .wkey { flex: 1; background: linear-gradient(#e8edea, #b9c3c0); border: 1px solid #0a0e0f; border-radius: 0 0 5px 5px; position: relative; cursor: pointer; display: flex; align-items: flex-end; justify-content: center; padding-bottom: 6px; }
  .wkey .wname { font: 600 10px/1 ui-monospace, Menlo, monospace; color: #39433f; letter-spacing: .05em; pointer-events: none; }
  .wkey.held { background: linear-gradient(#d3eee3, #5da58b); }
  .bkey { position: absolute; top: 0; width: 10.5%; height: 62%; background: linear-gradient(#1a2226, #04070a); border: 1px solid #000; border-radius: 0 0 4px 4px; cursor: pointer; z-index: 2; box-shadow: 0 2px 4px rgba(0,0,0,.5); }
  .bkey.held { background: linear-gradient(#3a5e4d, #122019); }
  #params-tabs { display: flex; flex-wrap: wrap; gap: 4px; margin-bottom: 12px; flex-shrink: 0; }
  .tab-btn { min-height: 32px; padding: 4px 14px; font-size: 12px; border-radius: 4px; background: transparent; color: var(--muted); border: 1px solid transparent; }
  .tab-btn:hover { color: var(--text); }
  .tab-btn.active { background: #222c2f; color: var(--text); border-color: var(--line); }
  #params { flex: 1; min-height: 0; overflow-y: auto; display: flex; flex-direction: column; gap: 4px; }
  .layout-section { border: 1px solid var(--line); border-radius: 6px; background: #141c1f; min-width: 0; padding: 12px; display: flex; flex-wrap: wrap; gap: 12px 20px; align-items: flex-start; }
  .layout-section + .layout-section { margin-top: 8px; }
  .layout-title { display: none; }
  .layout-subsection { flex: 1 1 300px; min-width: 0; display: flex; flex-direction: column; gap: 8px; padding: 0; }
  .layout-subsection-title { margin: 0 0 2px; color: var(--muted); font: 600 11px/1.4 ui-monospace, Menlo, monospace; letter-spacing: .1em; text-transform: uppercase; }
  .param { display: grid; grid-template-columns: 110px minmax(0, 1fr) 76px; gap: 10px; align-items: center; }
  .plabel { color: var(--text); font-size: 13px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .pout { color: var(--accent); font: 12px/1.4 ui-monospace, Menlo, monospace; text-align: right; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; min-width: 0; }
  .param input, .param select { width: 100%; margin: 0; }
  .param select { min-height: 28px; padding: 2px 6px; }
  input[type=range] { margin: 2px 0; accent-color: var(--accent); cursor: pointer; }
  select { min-height: 36px; padding: 6px 8px; cursor: pointer; }
  #status { min-height: 20px; padding: 16px 0; color: var(--muted); font: 12px/1.5 ui-monospace, Menlo, monospace; overflow-wrap: anywhere; }
  .section-note { color: var(--muted); font: 11px/1.5 ui-monospace, Menlo, monospace; margin-top: 2px; }
  @media (max-width: 860px) {
    .shell { padding: 20px 16px; }
    .pad-panel, .param-panel { padding: 16px; }
  }
</style>
</head>
<body>
<main class="shell">
<header>
  <div><div class="eyebrow">PSYN | On My Machine</div><h1 id="title"></h1></div>
  <span id="badges"></span>
</header>
<div class="controls">
  <button id="panicBtn" class="danger" title="All notes off">⚡ Panic</button>
  <div class="control-group" title="Velocity for computer-key notes">
    <span class="cg-label">Vel</span>
    <input type="range" id="vel" min="1" max="127" value="100">
    <output id="velOut">100</output>
  </div>
  <div class="control-group" title="Octave of the keybed and computer keys">
    <button id="octDown" title="Octave down">−</button>
    <output id="octOut">C4</output>
    <button id="octUp" title="Octave up">+</button>
  </div>
  <div class="control-group" title="Master output gain in dB">
    <span class="cg-label">Gain</span>
    <input type="range" id="gain" min="-30" max="12" value="-9" step="0.5">
    <output id="gainOut">-9 dB</output>
  </div>
  <div class="control-group" title="Number of polyphonic voices">
    <span class="cg-label">Voices</span>
    <button id="voiceDown" title="Fewer voices">−</button>
    <output id="voiceOut">8</output>
    <button id="voiceUp" title="More voices">+</button>
  </div>
</div>
<div class="workspace">
  <section class="pad-panel" aria-label="Pad and output scope">
    <div class="panel-head"><span class="section-label">Output</span><span class="panel-hint" id="scopeHint">live</span></div>
    <div id="visualization">
      <canvas id="scope"></canvas>
      <canvas id="spectrum"></canvas>
    </div>
    <div id="keybed"></div>
  </section>
  <section class="param-panel" aria-label="Synth parameters">
    <div class="panel-head"><span class="section-label">Parameters</span><button id="resetBtn" class="reset-btn" title="Restore all parameters to their defaults">Reset</button></div>
    <div id="params-tabs" role="tablist"></div>
    <div id="params"></div>
  </section>
</div>
<div id="status" role="status" aria-live="polite"></div>
</main>
<script>
"use strict";
const $ = id => document.getElementById(id);
const RATE = 44100;
const BLOCK = 1024;

let META = null;
let audioCtx = null, nextTime = 0, audioStarted = false;
let pendingScope = [];
let fetchPending = false;
let scopeRing = null;
let held = new Map();   // midi -> element (keybed or computer)
let vel = 100;
let baseOctave = 4;
const NOTE_NAMES = ["C","C#","D","D#","E","F","F#","G","G#","A","A#","B"];
const WHITE = [0,2,4,5,7,9,11];
const BLACK = [
  { off: 1, after: 0 }, { off: 3, after: 1 }, { off: 6, after: 3 }, { off: 8, after: 4 }, { off: 10, after: 5 },
];

function b64ToArray(b64) {
  const bin = atob(b64);
  const u = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) u[i] = bin.charCodeAt(i);
  return u;
}
function int16ToFloat(bytes, nch) {
  const i16 = new Int16Array(bytes.buffer, bytes.byteOffset, bytes.byteLength >> 1);
  const n = Math.floor(i16.length / nch);
  const chans = [];
  for (let c = 0; c < nch; c++) {
    const f = new Float32Array(n);
    for (let i = 0; i < n; i++) f[i] = i16[i * nch + c] / 32768;
    chans.push(f);
  }
  return { chans, n };
}

async function ensureCtx() {
  if (!audioCtx) audioCtx = new (window.AudioContext || window.webkitAudioContext)();
  if (!analyser) {
    analyser = audioCtx.createAnalyser();
    analyser.fftSize = 8192;
    analyser.smoothingTimeConstant = 0.75;
    analyser.connect(audioCtx.destination);
  }
  if (audioCtx.state === "suspended") await audioCtx.resume();
}

// ---------- parameters ----------
function paramInitValue(p) { return p.has_default ? p.default : (p.min + p.max) / 2; }
function fmtVal(p, v) {
  if (p.is_enum) return String(Math.round(v));
  const range = p.max - p.min;
  const digits = range >= 200 ? 1 : (range >= 10 ? 2 : 3);
  return Number(v).toFixed(digits);
}
// Edit-domain mapping (same curves as the device / PatchImpl.cpp):
// the slider is linear in the curve's normalized domain so the sweep matches the tracker.
function curveFromValue(p, v) {
  const range = p.max - p.min;
  const norm = Math.max(0, Math.min(1, (v - p.min) / range));
  if (p.curve === 1) return Math.log10(norm * 9 + 1);
  if (p.curve === 2) return Math.log10(norm * 999 + 1) / 3;
  if (p.curve === 3) return Math.pow(norm, 1 / 2.5);
  return norm;
}
function valueFromCurve(p, x) {
  const range = p.max - p.min;
  let norm;
  if (p.curve === 1) norm = (Math.pow(10, x) - 1) / 9;
  else if (p.curve === 2) norm = (Math.pow(10, 3 * x) - 1) / 999;
  else if (p.curve === 3) norm = Math.pow(x, 2.5);
  else norm = x;
  return p.min + norm * range;
}
const paramControls = [];
function addParam(parent, p, index) {
  const row = document.createElement("div"); row.className = "param";
  const label = document.createElement("label"); label.className = "plabel"; label.textContent = p.name;
  const out = document.createElement("span"); out.className = "pout";
  const isCurved = !p.is_enum && (p.curve || 0) > 0;
  let el;
  if (p.is_enum) {
    el = document.createElement("select");
    const lo = Math.ceil(p.min), hi = Math.floor(p.max);
    for (let v = lo; v <= hi; v++) {
      const opt = document.createElement("option");
      opt.value = String(v); opt.textContent = String(v);
      el.appendChild(opt);
    }
    el.value = String(Math.round(paramInitValue(p)));
    out.textContent = el.value;
  } else {
    el = document.createElement("input"); el.type = "range";
    if (isCurved) {
      el.min = "0"; el.max = "1"; el.step = "0.001";
      el.value = String(curveFromValue(p, paramInitValue(p)));
      out.textContent = fmtVal(p, paramInitValue(p));
    } else {
      el.min = String(p.min); el.max = String(p.max);
      el.step = String(Math.max((p.max - p.min) / 200, 0.001));
      el.value = String(paramInitValue(p));
      out.textContent = fmtVal(p, paramInitValue(p));
    }
  }
  el.id = "param-" + index;
  label.htmlFor = el.id;
  row.append(label, el, out);
  parent.appendChild(row);
  const send = () => {
    const v = isCurved ? valueFromCurve(p, parseFloat(el.value)) : parseFloat(el.value);
    out.textContent = fmtVal(p, v);
    sendParam(index, v);
    scheduleFormat(index, v, out);
  };
  el.addEventListener("input", send);
  el.addEventListener("change", send);
  paramControls.push({ el, p, out, index });
}

function addTitle(parent, text, tagName, className) {
  const title = document.createElement(tagName);
  title.className = className;
  title.textContent = text;
  parent.appendChild(title);
}

function buildParams() {
  const div = $("params");
  const tabs = $("params-tabs");
  div.textContent = "";
  tabs.textContent = "";
  paramControls.length = 0;
  const sections = (META.layout && META.layout.sections) || [];
  const rendered = new Set();
  const renderParam = (id, parent) => {
    if (id < 0 || id >= META.params.length || rendered.has(id)) return;
    rendered.add(id);
    addParam(parent, META.params[id], id);
  };

  sections.forEach((section, sectionIdx) => {
    const params = [];
    (section.subsections || []).forEach(subsection => {
      (subsection.params || []).forEach(id => {
        if (id >= 0 && id < META.params.length && !rendered.has(id)) params.push(id);
      });
    });
    if (!params.length) return;

    const btn = document.createElement("button");
    btn.className = "tab-btn" + (sectionIdx === 0 ? " active" : "");
    btn.setAttribute("role", "tab");
    btn.textContent = section.name;
    btn.onclick = () => {
      tabs.querySelectorAll(".tab-btn").forEach(b => b.classList.remove("active"));
      btn.classList.add("active");
      div.querySelectorAll(".layout-section").forEach(s => s.style.display = "none");
      panel.style.display = "";
    };
    tabs.appendChild(btn);

    const panel = document.createElement("div");
    panel.className = "layout-section";
    panel.style.display = sectionIdx === 0 ? "" : "none";
    addTitle(panel, section.name, "h2", "layout-title");
    (section.subsections || []).forEach(subsection => {
      const subParams = subsection.params || [];
      if (!subParams.length && !subsection.name) return;
      const subEl = document.createElement("div");
      subEl.className = "layout-subsection";
      if (subsection.name) addTitle(subEl, subsection.name, "h3", "layout-subsection-title");
      subParams.forEach(id => renderParam(id, subEl));
      panel.appendChild(subEl);
    });
    div.appendChild(panel);
  });

  META.params.forEach((p, index) => {
    if (!rendered.has(index)) {
      if (!tabs.children.length) {
        addTitle(div, "Parameters", "h2", "layout-title");
      }
      addParam(div, p, index);
    }
  });
}

let lastParamSent = 0, pendingParamTimer = null;
function sendParam(id, value) {
  const now = performance.now();
  const send = () => fetch("/param", { method: "POST", body: JSON.stringify({ id, value }) })
    .then(r => r.json()).catch(() => {});
  if (now - lastParamSent >= 30) { lastParamSent = now; send(); }
  else {
    clearTimeout(pendingParamTimer);
    pendingParamTimer = setTimeout(() => { lastParamSent = performance.now(); send(); }, 35);
  }
}
let pendingFormatTimer = null;
function scheduleFormat(id, value, out) {
  clearTimeout(pendingFormatTimer);
  pendingFormatTimer = setTimeout(() => {
    fetch("/format", { method: "POST", body: JSON.stringify({ id, value }) })
      .then(r => r.json())
      .then(r => { if (r && r.text) out.textContent = r.text; })
      .catch(() => {});
  }, 160);
}

// ---------- keybed ----------
function buildKeybed() {
  const kb = $("keybed");
  kb.textContent = "";
  const octBase = 12 * (baseOctave + 1);
  for (let o = 0; o < 4; o++) {
    const oct = document.createElement("div"); oct.className = "octave";
    for (let i = 0; i < 7; i++) {
      const midi = octBase + o * 12 + WHITE[i];
      const k = document.createElement("div");
      k.className = "wkey"; k.dataset.note = String(midi);
      const name = NOTE_NAMES[WHITE[i]] + (o === 0 ? " " + baseOctave : "");
      k.innerHTML = '<span class="wname">' + name + "</span>";
      attachKey(k);
      oct.appendChild(k);
    }
    for (const b of BLACK) {
      const midi = octBase + o * 12 + b.off;
      const k = document.createElement("div");
      k.className = "bkey"; k.dataset.note = String(midi);
      k.style.left = `calc(${((b.after + 1) / 7) * 100}% - 5.25%)`;
      attachKey(k);
      oct.appendChild(k);
    }
    kb.appendChild(oct);
  }
}

function attachKey(k) {
  k.addEventListener("pointerdown", e => { e.preventDefault(); press(k); });
  k.addEventListener("pointerup", () => release(k));
  k.addEventListener("pointerleave", () => release(k));
  k.addEventListener("pointerenter", e => { if (e.buttons) press(k); });
}

function press(el) {
  const midi = parseInt(el.dataset.note, 10);
  if (held.has(midi)) return;
  held.set(midi, el);
  el.classList.add("held");
  wakeAudio();
  setNote(midi, true).then(() => {
    if (!fetchPending && pendingScope.length < 2) setTimeout(scheduler, 0);
  });
}
function release(el) {
  const midi = parseInt(el.dataset.note, 10);
  if (!held.has(midi)) return;
  held.delete(midi);
  el.classList.remove("held");
  setNote(midi, false);
}

async function setNote(midi, on) {
  try {
    await fetch("/note", { method: "POST", body: JSON.stringify({ note: midi, vel: vel, on }) });
  } catch (e) { setStatus("note error: " + e); }
}

// ---------- computer keyboard ----------
const KEYMAP = {
  z: 0, x: 2, c: 4, v: 5, b: 7, n: 9, m: 11,
  s: 1, d: 3, g: 6, h: 8, j: 10,
};
const heldKeys = new Map(); // computer key char -> midi

window.addEventListener("keydown", e => {
  if (e.repeat) return;
  if (e.metaKey || e.ctrlKey || e.altKey) return;
  const t = e.target;
  // Only text-like fields swallow keystrokes; sliders/selects must not
  // steal the computer keyboard (users drag them while playing).
  if (t && (t.tagName === "TEXTAREA" || (t.tagName === "INPUT" && ["text", "number", "search", "email", "password", "tel", "url"].includes(t.type)))) return;
  const ch = e.key.toLowerCase();
  if (!(ch in KEYMAP) || heldKeys.has(ch)) return;
  e.preventDefault(); // a focused <select> would otherwise jump to that letter
  const midi = 12 * (baseOctave + 1) + KEYMAP[ch];
  heldKeys.set(ch, midi);
  wakeAudio();
  const el = document.querySelector(`[data-note="${midi}"]`);
  if (el) press(el);
});
window.addEventListener("keyup", e => {
  const ch = e.key.toLowerCase();
  const midi = heldKeys.get(ch);
  if (midi === undefined) return;
  heldKeys.delete(ch);
  const el = document.querySelector(`[data-note="${midi}"]`);
  if (el) release(el);
});

async function releaseAllNotes() {
  const heldMidis = new Set([...held.keys()]);
  for (const el of [...held.values()]) el.classList.remove("held");
  held.clear();
  for (const midi of [...heldKeys.values()]) {
    document.querySelector(`[data-note="${midi}"]`)?.classList.remove("held");
    heldMidis.add(midi);
  }
  heldKeys.clear();
  for (const midi of heldMidis) setNote(midi, false);
}

// ---------- scope ----------
const scopeCanvas = $("scope");
const sctx = scopeCanvas.getContext("2d");
const spectrumCanvas = $("spectrum");
const spctx = spectrumCanvas.getContext("2d");
let analyser = null;
function sizeCanvases() {
  for (const [canvas, ctx] of [[scopeCanvas, sctx], [spectrumCanvas, spctx]]) {
    const dpr = window.devicePixelRatio || 1;
    const w = canvas.clientWidth, h = canvas.clientHeight;
    if (w === 0 || h === 0) continue;
    canvas.width = w * dpr;
    canvas.height = h * dpr;
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  }
}
window.addEventListener("resize", () => requestAnimationFrame(sizeCanvases));
function initScope() {
  const n = Math.ceil(RATE * 1.5);
  const chans = META ? META.output_channels : 2;
  scopeRing = { data: [], writeIdx: 0, fill: 0, max: n };
  for (let c = 0; c < chans; c++) scopeRing.data.push(new Float32Array(n));
}
function appendScope(chans) {
  if (!scopeRing || !chans.length) return;
  const data = chans[0];
  const n = data.length;
  for (let i = 0; i < n; i++) {
    for (let c = 0; c < chans.length; c++) scopeRing.data[c][scopeRing.writeIdx] = chans[c][i];
    scopeRing.writeIdx = (scopeRing.writeIdx + 1) % scopeRing.max;
  }
  scopeRing.fill = Math.min(scopeRing.max, scopeRing.fill + n);
}
function drawScope() {
  const w = scopeCanvas.clientWidth, h = scopeCanvas.clientHeight;
  sctx.fillStyle = "#101719"; sctx.fillRect(0, 0, w, h);
  if (!scopeRing || scopeRing.fill === 0) {
    sctx.fillStyle = "#a2b3b0"; sctx.font = "13px monospace";
    sctx.fillText("play a note", 10, h / 2);
    return;
  }
  const chans = scopeRing.data;
  const per = h / chans.length;
  const fill = scopeRing.fill;
  const oldest = (scopeRing.writeIdx - fill + scopeRing.max) % scopeRing.max;
  const cols = w;
  const step = Math.max(1, Math.floor(fill / cols));
  for (let c = 0; c < chans.length; c++) {
    const data = chans[c];
    const top0 = c * per;
    const mid = top0 + per / 2;
    const half = per / 2 - 6;
    sctx.strokeStyle = "#334044";
    sctx.beginPath(); sctx.moveTo(0, mid + 0.5); sctx.lineTo(w, mid + 0.5); sctx.stroke();
    const col = c === 0 ? "#85c9b2" : "#d8b890";
    sctx.fillStyle = col;
    for (let x = 0; x < cols; x++) {
      const start = (oldest + x * step) % scopeRing.max;
      let mn = 1, mx = -1;
      for (let i = 0; i < step; i++) {
        const v = data[(start + i) % scopeRing.max];
        if (v < mn) mn = v;
        if (v > mx) mx = v;
      }
      if (mn > mx) continue;
      const y1 = mid - mx * half;
      const y2 = mid - mn * half;
      sctx.fillRect(x, y1, 1, Math.max(1, y2 - y1));
    }
    sctx.fillStyle = col; sctx.font = "12px monospace";
    sctx.fillText(c === 0 ? "L" : "R", 5, top0 + 13);
  }
}

function drawSpectrum() {
  if (!analyser || !audioCtx) return;
  const w = spectrumCanvas.clientWidth, h = spectrumCanvas.clientHeight;
  spctx.fillStyle = "#0a0e0f"; spctx.fillRect(0, 0, w, h);
  const bufferLength = analyser.frequencyBinCount;
  const dataArray = new Uint8Array(bufferLength);
  analyser.getByteFrequencyData(dataArray);
  const nyquist = audioCtx.sampleRate / 2;
  const fMin = 20, fMax = nyquist;
  const logMin = Math.log(fMin), logMax = Math.log(fMax);
  for (let x = 0; x < w; x++) {
    const freqLo = Math.exp(logMin + (x / w) * (logMax - logMin));
    const freqHi = Math.exp(logMin + ((x + 1) / w) * (logMax - logMin));
    const binLo = Math.floor((freqLo / nyquist) * bufferLength);
    const binHi = Math.max(binLo + 1, Math.ceil((freqHi / nyquist) * bufferLength));
    let maxVal = 0;
    for (let i = binLo; i < binHi && i < bufferLength; i++) {
      if (dataArray[i] > maxVal) maxVal = dataArray[i];
    }
    const barHeight = (maxVal / 255) * h * 0.9;
    const freqNorm = (Math.log(freqLo) - logMin) / (logMax - logMin);
    const hue = freqNorm < 0.33
      ? 350 + (freqNorm / 0.33) * 30
      : freqNorm < 0.66
        ? 20 + ((freqNorm - 0.33) / 0.33) * 50
        : 70 + ((freqNorm - 0.66) / 0.34) * 120;
    const sat = 75 + (maxVal / 255) * 20;
    const light = 30 + (maxVal / 255) * 45;
    spctx.fillStyle = `hsl(${hue % 360}, ${sat}%, ${light}%)`;
    spctx.fillRect(x, h - barHeight, 1, barHeight);
  }
  spctx.strokeStyle = "#334044";
  spctx.font = "10px monospace"; spctx.fillStyle = "#6a807c";
  for (const f of [100, 1000, 10000]) {
    const x = Math.round(((Math.log(f) - logMin) / (logMax - logMin)) * w);
    if (x > 0 && x < w - 20) {
      spctx.beginPath(); spctx.moveTo(x + 0.5, h); spctx.lineTo(x + 0.5, h - 8); spctx.stroke();
      spctx.fillText(f >= 1000 ? (f / 1000) + "k" : f, x + 3, h - 10);
    }
  }
}
function scopeTick() {
  if (audioCtx) {
    const now = audioCtx.currentTime;
    while (pendingScope.length && pendingScope[0].startAt <= now + 0.001) {
      const s = pendingScope.shift();
      if (held.size > 0 || heldKeys.size > 0) appendScope(s.chans);
    }
  }
  drawScope();
  drawSpectrum();
  requestAnimationFrame(scopeTick);
}

// ---------- transport ----------
async function fetchBlock() {
  const r = await (await fetch("/render", { method: "POST", body: JSON.stringify({ n: BLOCK }) })).json();
  if (r.error) throw new Error(r.error);
  const d = int16ToFloat(b64ToArray(r.b64), r.channels);
  d.chans = d.chans.slice(0, r.channels);
  d.rate = RATE;
  return d;
}

async function scheduler() {
  if (!audioCtx) return;
  if (!fetchPending && pendingScope.length < 2) {
    fetchPending = true;
    try {
      const d = await fetchBlock();
      const buf = audioCtx.createBuffer(d.chans.length, d.n, d.rate);
      for (let c = 0; c < d.chans.length; c++) buf.copyToChannel(d.chans[c], c);
      const src = audioCtx.createBufferSource();
      src.buffer = buf; src.connect(analyser);
      src.start(nextTime);
      pendingScope.push({ startAt: nextTime, n: d.n, chans: d.chans });
      nextTime += d.n / d.rate;
    } catch (e) {
      if (e.message.includes("host process is dead") || e.message.includes("Failed to fetch")) {
        setStatus("⚠ engine CRASHED — check terminal for details");
      } else {
        setStatus("render error: " + e);
      }
    } finally {
      fetchPending = false;
    }
  }
  if (audioStarted) setTimeout(scheduler, 4);
}

// Audio needs a user gesture before the AudioContext is allowed to start,
// so the audio pipeline starts on the first note press.
async function wakeAudio() {
  await ensureCtx();
  if (audioStarted) return;
  audioStarted = true;
  nextTime = audioCtx.currentTime + 0.05;
  initScope();
  sizeCanvases();
  setTimeout(scheduler, 5);
}
function setStatus(t) { $("status").textContent = t; }

async function panicAll() {
  await releaseAllNotes();
  try { await fetch("/panic", { method: "POST", body: JSON.stringify({}) }); } catch (e) {}
}

function buildBadges() {
  const badges = $("badges");
  badges.textContent = "";
  const labels = [
    META.output_channels === 2 ? "stereo" : "mono",
    META.max_voices + " voices",
    META.params.length + " params",
    "live",
    META.is_cpp ? "c++" : "c",
  ];
  labels.forEach((t, i) => {
    const s = document.createElement("span");
    s.className = "badge" + (i === 3 ? " live" : "");
    s.textContent = t;
    badges.appendChild(s);
  });
}

function setVelocity(v) {
  vel = v;
  $("velOut").textContent = String(v);
}

function setGain(db) {
  $("gainOut").textContent = db.toFixed(1) + " dB";
  fetch("/gain", { method: "POST", body: JSON.stringify({ db }) }).catch(() => {});
}

function setOctave(delta) {
  const next = Math.min(8, Math.max(0, baseOctave + delta));
  if (next === baseOctave) return;
  baseOctave = next;
  releaseAllNotes();
  buildKeybed();
  sizeCanvases();
  $("octOut").textContent = "C" + baseOctave;
}

function setVoiceCount(delta) {
  const current = parseInt($("voiceOut").textContent, 10);
  const maxVoices = META ? META.max_voices : 8;
  const next = Math.min(maxVoices, Math.max(1, current + delta));
  if (next === current) return;
  $("voiceOut").textContent = String(next);
  fetch("/voices", { method: "POST", body: JSON.stringify({ n: next }) }).catch(() => {});
}

async function resetParams() {
  for (const c of paramControls) {
    const v = paramInitValue(c.p);
    c.el.value = String(v);
    c.out.textContent = fmtVal(c.p, v);
    try {
      await fetch("/param", { method: "POST", body: JSON.stringify({ id: c.index, value: v }) });
    } catch (e) { /* next control still gets applied */ }
    scheduleFormat(c.index, v, c.out);
  }
  setStatus("reset — parameters back to defaults");
}

async function init() {
  META = await (await fetch("/meta")).json();
  $("title").textContent = META.name;
  $("scopeHint").textContent = META.output_channels + "ch output";
  buildBadges();
  buildParams();
  buildKeybed();
  sizeCanvases();
  window.addEventListener("resize", sizeCanvases);
  $("vel").addEventListener("input", e => setVelocity(parseInt(e.target.value, 10)));
  $("gain").addEventListener("input", e => setGain(parseFloat(e.target.value)));
  $("octDown").addEventListener("click", () => setOctave(-1));
  $("octUp").addEventListener("click", () => setOctave(1));
  $("voiceDown").addEventListener("click", () => setVoiceCount(-1));
  $("voiceUp").addEventListener("click", () => setVoiceCount(1));
  $("panicBtn").addEventListener("click", panicAll);
  $("resetBtn").addEventListener("click", resetParams);
  setStatus("ready — play the keybed, tweak parameters");
  scopeTick();
}
init();
</script>
</body>
</html>
"""


def main():
    ap = argparse.ArgumentParser(description="PSYN-OMM synth engine tester (browser app)")
    ap.add_argument("engine", help="path to synth engine (.c or .cpp)")
    ap.add_argument("--port", type=int, default=0, help="port (default: pick a free one)")
    ap.add_argument("--no-browser", action="store_true", help="do not open the browser")
    args = ap.parse_args()

    app = create_app(args.engine)
    port = app["port"]
    url = f"http://127.0.0.1:{port}"
    print(f"PSYN-OMM: {app['meta']['name']} → {url}")
    print(f"  {app['meta']['output_channels']}ch · {app['meta']['max_voices']} voices · {len(app['meta']['params'])} params")
    print("Ctrl-C to stop.")
    if not args.no_browser:
        webbrowser.open(url)
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        pass
    finally:
        app["server"].shutdown()
        app["process"].kill()


if __name__ == "__main__":
    main()
