"""Offline regressions for video viewer fallback extraction and repeated-failure circuit-breaker."""
import importlib.util
import json
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
spec = importlib.util.spec_from_file_location("muse_engine_viewer_test", ROOT / "engine.py")
engine_module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(engine_module)


class FakeClock:
    def __init__(self):
        self.now = 0.0

    def time(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


# 1. Viewer fallback: when <video> metadata never loads within 25s, fall back to raw <video> src without closing dialog
with tempfile.TemporaryDirectory() as profile:
    clock = FakeClock()
    closed = []
    e = engine_module.MuseEngine(SimpleNamespace(profile_dir=profile, data_dir=profile))
    e._close_viewer = lambda: closed.append(clock.now)

    def js_with_fallback(script):
        if "map(function(v)" in script:
            return "[]"
        if "no-poster" in script:
            return "clicked"
        if "v.videoWidth>0" in script:
            return "null"
        if "var found=null" in script:
            return json.dumps({"src": "blob:https://muse.ai/slow-video-mp4", "w": 0, "h": 0})
        raise AssertionError(f"unexpected script: {script[:80]}")

    e.page = SimpleNamespace(js=js_with_fallback)
    with patch.object(engine_module, "time", clock):
        res = e._open_video_viewer("blob:https://muse.ai/poster-img", timeout=5.0)
    assert res == {"src": "blob:https://muse.ai/slow-video-mp4", "w": 0, "h": 0}, res
    assert closed == [], "Dialog must remain open so extract_bytes can fetch the video before finally closes it"
print("PASS: viewer falls back to unready <video> src instead of discarding finished video")


# 2. Viewer truly empty: closes dialog and returns None
with tempfile.TemporaryDirectory() as profile:
    clock = FakeClock()
    closed = []
    e = engine_module.MuseEngine(SimpleNamespace(profile_dir=profile, data_dir=profile))
    e._close_viewer = lambda: closed.append(clock.now)

    def js_empty(script):
        if "map(function(v)" in script:
            return "[]"
        if "no-poster" in script:
            return "clicked"
        return "null"

    e.page = SimpleNamespace(js=js_empty)
    with patch.object(engine_module, "time", clock):
        res = e._open_video_viewer("blob:https://muse.ai/poster-img", timeout=5.0)
    assert res is None, res
    assert len(closed) == 1
print("PASS: empty viewer still closes dialog and returns None")


# 3. Circuit-breaker: 4 consecutive viewer failures for the same poster raise retryable MuseGenerationError fast (not 1800s!)
with tempfile.TemporaryDirectory() as profile:
    clock = FakeClock()
    dumps = []
    viewer_calls = []
    e = engine_module.MuseEngine(SimpleNamespace(profile_dir=profile, data_dir=profile))
    e._scroll_bottom = lambda: None
    e._debug_dump = lambda tag: dumps.append(tag)
    e.page = SimpleNamespace(js=lambda _: json.dumps({
        "cnt": 1,
        "txt": "做好了：16:9 横屏、1920×1080、严格 15.000 秒",
        "stop": False,
        "tail": "",
        "path": "/thread/123",
    }))
    e.attachments = lambda: [{
        "tid": "hatch-chat-attachment-presentation-video",
        "src": "blob:https://muse.ai/poster-stuck",
        "vSrc": "",
        "hasVideo": False,
        "w": 1920,
        "h": 1080,
        "videoWrapper": True,
    }]

    def stuck_viewer(_poster):
        viewer_calls.append(clock.now)
        clock.sleep(25.0)
        return None

    e._open_video_viewer = stuck_viewer
    with patch.object(engine_module, "time", clock):
        try:
            e._wait_attachment("", 1800, "video")
        except engine_module.MuseGenerationError as exc:
            assert type(exc) is engine_module.MuseGenerationError, type(exc)
            assert "连续 4 次" in str(exc), str(exc)
            assert len(viewer_calls) == 4, len(viewer_calls)
            assert clock.now < 200.0, f"Expected circuit-breaker under 200s, took {clock.now}s"
            assert dumps == ["viewer-fail"], dumps
        else:
            raise AssertionError("Stuck video viewer waited for full 1800s timeout instead of breaking after 4 attempts")
print("PASS: stuck video viewer breaks after 4 failures (~160s) with retryable MuseGenerationError instead of hanging 1800s")
