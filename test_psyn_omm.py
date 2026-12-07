"""Smoke tests for psyn_omm.py (no browser needed).

Run: uv run pytest test_psyn_omm.py
(needs the tracker-ce checkout, override: PSYN_SDK; C++ tests need clang++)
"""
import base64
import json
import os
import shutil
import sys
import time
import urllib.request
import urllib.error

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))  # psyn-omm (psyn_omm.py lives here)
SDK = os.environ.get("PSYN_SDK") or os.path.normpath(
    os.path.join(HERE, "..", "tracker-ce", "synth-plugin-sdk"))
sys.path.insert(0, HERE)
import psyn_omm as A  # noqa: E402

SIMPLE_SINE = os.path.join(SDK, "examples", "simple_sine.c")
CHIP = os.path.join(SDK, "engines", "chip.cpp")


def get(url):
    with urllib.request.urlopen(url, timeout=30) as r:
        return r.status, r.read()


def post(url, obj, timeout=30):
    req = urllib.request.Request(url, data=json.dumps(obj).encode(), method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        return {"http": e.code, "body": e.read().decode()[:300]}


@pytest.fixture
def app_factory():
    apps = []

    def factory(path):
        app = A.create_app(path)
        apps.append(app)
        return app

    yield factory
    for app in apps:
        try:
            app["process"].kill()
        except Exception:
            pass
        try:
            app["server"].shutdown()
        except Exception:
            pass


def decode_pcm(response):
    assert response.get("n"), response
    b = base64.b64decode(response["b64"])
    return response["n"], response["channels"], b


def test_simple_sine_meta(app_factory):
    app = app_factory(SIMPLE_SINE)
    base = f"http://127.0.0.1:{app['port']}"

    status, body = get(base + "/")
    assert status == 200 and b"<canvas" in body

    status, body = get(base + "/meta")
    meta = json.loads(body)
    assert meta["output_channels"] == 2
    assert meta["max_voices"] == 8
    assert meta["sample_rate"] == 44100
    assert len(meta["params"]) == 4
    names = [p["name"] for p in meta["params"]]
    assert names == ["Pitch", "Detune", "Decay", "Gain"]
    assert all(p["has_default"] for p in meta["params"])
    assert meta.get("layout", {}).get("sections") == []


def test_simple_sine_note_render_and_param_format(app_factory):
    app = app_factory(SIMPLE_SINE)
    base = f"http://127.0.0.1:{app['port']}"

    r = post(base + "/note", {"note": 60, "vel": 100, "on": True})
    assert r.get("ok"), r

    r = post(base + "/render", {"n": 4096})
    n, channels, b = decode_pcm(r)
    assert channels == 2
    # int16 samples are nonzero after a note-on
    depth = int(len(b) / (channels * 2))
    samples = max(abs(int.from_bytes(b[i:i+2], "little", signed=True)) for i in range(0, len(b), 2))
    assert depth == n
    assert samples > 100

    # live param change reaches the host (this exact value must come back ok)
    r = post(base + "/param", {"id": 0, "value": 1.5})
    assert r.get("ok"), r

    r = post(base + "/format", {"id": 0, "value": 1.5})
    assert r.get("text"), r

    r = post(base + "/note", {"note": 60, "vel": 0, "on": False})
    assert r.get("ok"), r

    r = post(base + "/panic", {})
    assert r.get("ok"), r


def test_simple_sine_mono_input_stereo_output_remains_stereo_engine(app_factory):
    # the engine reports stereo output; the bridge still runs 2ch output
    app = app_factory(SIMPLE_SINE)
    base = f"http://127.0.0.1:{app['port']}"
    r = post(base + "/render", {"n": 128})
    assert r.get("channels") == 2


def test_chip_meta_and_render():
    if not os.path.exists(CHIP):
        pytest.skip("CHIP engine not found (needs tracker-ce checkout)")
    if not shutil.which("clang++"):
        pytest.skip("clang++ not found")

    app = A.create_app(CHIP)
    try:
        base = f"http://127.0.0.1:{app['port']}"
        status, body = get(base + "/meta")
        meta = json.loads(body)
        assert meta["output_channels"] == 1   # CHIP is mono
        assert meta["max_voices"] >= 1
        assert len(meta["params"]) == 25
        names = [p["name"] for p in meta["params"]]
        assert "Model" in names and "Volume" in names

        layout = meta["layout"]["sections"]
        assert [section["name"] for section in layout] == [
            "Oscillator", "Filter", "Env", "LFO", "Mod",
        ]
        assert [subsection["name"] for subsection in layout[2]["subsections"]] == [
            "Amp", "Sweep",
        ]
        assert layout[2]["subsections"][0]["params"] == [13, 14, 15, 16]
        assert layout[0]["subsections"][1]["params"] == [22, 23, 24]

        r = post(base + "/note", {"note": 60, "vel": 100, "on": True})
        assert r.get("ok"), r

        r = post(base + "/render", {"n": 4096})
        n, channels, b = decode_pcm(r)
        assert channels == 1
        depth = len(b) // 2
        assert depth == n
        samples = max(abs(int.from_bytes(b[i:i+2], "little", signed=True)) for i in range(0, len(b), 2))
        assert samples > 0

        r = post(base + "/param", {"id": 24, "value": 0.5})  # Volume param
        assert r.get("ok"), r

        r = post(base + "/format", {"id": 0, "value": 1.5})
        assert r.get("text") is not None or r.get("text") == "", r

        r = post(base + "/note", {"note": 60, "vel": 0, "on": False})
        assert r.get("ok"), r
        r = post(base + "/panic", {})
        assert r.get("ok"), r
    finally:
        try:
            app["process"].kill()
        except Exception:
            pass
        try:
            app["server"].shutdown()
        except Exception:
            pass
