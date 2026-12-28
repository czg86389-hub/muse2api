"""A video answer can span two assistant bubbles: status text first, video card later."""
import importlib.util
import json
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
spec = importlib.util.spec_from_file_location("muse_engine_status_bubble", ROOT / "engine.py")
engine_module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(engine_module)

pending = engine_module.MuseEngine._media_status_pending
for text in (
        "已按纯文本全新生成启动：16:9 横屏、严格 5 秒、720p，不使用任何参考图片。"
        "生成完成后我会核验尺寸和时长，再把成品文件发给你。",
        "按 brief 纯文本全新生成：16:9 横屏、严格 5 秒、720p，不参考任何历史图片。",
        "按纯文本、16:9、严格 5 秒、720p 生成，不参考任何历史图片。",
        "Started generating your video; I will verify and deliver it once complete.",
        "Generation is underway — I'll share the clip when it's ready.",
        "成品保存在\n。",
        "The video has been saved to your downloads.",
):
    assert pending(text), text
for text in (
        "视频生成失败：内容违反使用政策。",
        "视频没生成成功：你这个账号所在的国家/地区目前不支持视频生成。",
        "账号视频额度已用完，今日无法生成视频。",
        "等额度恢复后再按这个 brief 生成\n我上传原视频和中年男性照片",
        "要我按 16:9、严格 5 秒生成吗？",
        "好的，请问你想要什么风格？",
        "成品无法保存在指定位置。",
):
    assert not pending(text), text
print("PASS: status/progress bubbles stay pending; refusals and questions do not")


class FakeClock:
    def __init__(self):
        self.now = 0.0

    def time(self):
        return self.now

    monotonic = time

    def sleep(self, seconds):
        self.now += seconds


def run_wait(text, timeout=300, video_at=None, placeholder_at=None, extra_atts=None, expect="video"):
    clock = FakeClock()
    video_att = {"tid": "hatch-chat-attachment-presentation-video",
                 "src": "https://muse.example/poster.webp",
                 "vSrc": "https://muse.example/result.mp4",
                 "hasVideo": True, "w": 1280, "h": 720}
    placeholder_att = {"tid": "hatch-chat-attachment-presentation-video",
                       "src": "", "vSrc": "", "hasVideo": False, "w": 0, "h": 0,
                       "videoWrapper": True, "videoReady": "false"}

    def js(script):
        if "var cands=" in script:  # _BUILTIN_OPTION_JS
            return ""
        state = {"cnt": 1, "txt": text, "stop": False, "tail": "", "path": "/thread/new"}
        if video_at is not None and clock.now >= video_at:
            state["cnt"] = 2
            state["txt"] = "视频已生成，成品文件在下方。"
        return json.dumps(state)

    def attachments():
        items = list(extra_atts or ())
        if video_at is not None and clock.now >= video_at:
            items.append(video_att)
        elif placeholder_at is not None and clock.now >= placeholder_at:
            items.append(placeholder_att)
        return items

    engine = engine_module.MuseEngine(SimpleNamespace(profile_dir=tempfile.gettempdir()))
    engine.page = SimpleNamespace(js=js)
    engine.attachments = attachments
    engine._scroll_bottom = lambda: None
    with patch.object(engine_module, "time", clock):
        try:
            result = engine._wait_attachment("", timeout, expect)
        except Exception as exc:  # noqa: BLE001
            return clock.now, None, exc
        return clock.now, result, None


elapsed, result, exc = run_wait(
    "已按纯文本全新生成启动：16:9 横屏、严格 5 秒、720p，不使用任何参考图片。"
    "生成完成后我会核验尺寸和时长，再把成品文件发给你。", video_at=80.0)
assert exc is None, exc
assert result and result["vSrc"] == "https://muse.example/result.mp4", result
assert elapsed >= 80.0, elapsed
print("PASS: status bubble does not fail early; video in second bubble is returned")

elapsed, result, exc = run_wait(
    "按 brief 纯文本全新生成：16:9 横屏、严格 5 秒、720p，不参考任何历史图片。",
    video_at=120.0)
assert exc is None and result and elapsed >= 120.0, (elapsed, result, exc)
print("PASS: brief-echo bubble also waits for the later video card")

elapsed, result, exc = run_wait("视频生成失败：内容违反使用政策。")
assert isinstance(exc, engine_module.MuseModelRefusalError), (elapsed, result, exc)
assert elapsed < 30.0, elapsed
print("PASS: genuine text-only refusal still fails fast")

elapsed, result, exc = run_wait("账号视频额度已用完，今日无法生成视频。")
assert isinstance(exc, engine_module.MuseQuotaExhaustedError), (elapsed, result, exc)
assert elapsed < 30.0, elapsed
print("PASS: quota-exhausted reply still fails fast")

elapsed, result, exc = run_wait("成品保存在\n。", video_at=100.0, placeholder_at=30.0)
assert exc is None and result and result["vSrc"] == "https://muse.example/result.mp4", (
    elapsed, result, exc)
assert elapsed >= 100.0, elapsed
print("PASS: save-location bubble plus placeholder card waits for the real video")

elapsed, result, exc = run_wait("成品保存在\n。", timeout=60.0, placeholder_at=5.0)
assert exc is None and result is None and elapsed >= 60.0, (elapsed, result, exc)
print("PASS: placeholder video card suppresses early text-only refusal")

markdown_file_att = {
    "tid": "hatch-chat-attachment-presentation-file",
    "src": "https://muse.ai/_next/static/immutable/media/markdown.0-hw6j",
    "vSrc": "",
    "hasVideo": False,
    "hasImg": False,
    "w": 0,
    "h": 0,
}

assert engine_module.MuseEngine._media_quota_exhausted(
    "等额度恢复后再按这个 brief 生成\n我上传原视频和中年男性照片"
)
elapsed, result, exc = run_wait(
    "等额度恢复后再按这个 brief 生成\n我上传原视频和中年男性照片",
    timeout=300.0,
    extra_atts=[markdown_file_att],
)
assert isinstance(exc, engine_module.MuseQuotaExhaustedError), (elapsed, result, exc)
assert elapsed < 15.0, elapsed
print("PASS: markdown file card + quota-option buttons fast-fail as MuseQuotaExhaustedError")

elapsed, result, exc = run_wait(
    "请先上传原视频和参考照片，我现在无法直接替换脸部。",
    timeout=300.0,
    extra_atts=[markdown_file_att],
)
assert isinstance(exc, engine_module.MuseModelRefusalError), (elapsed, result, exc)
assert elapsed < 20.0, elapsed
print("PASS: markdown file card + refusal text fast-fail as MuseModelRefusalError")

elapsed, result, exc = run_wait(
    "图片未生成，请上传参考图。",
    timeout=60.0,
    extra_atts=[markdown_file_att],
    expect="image",
)
assert isinstance(exc, engine_module.MuseModelRefusalError), (elapsed, result, exc)
assert elapsed < 20.0, elapsed
print("PASS: markdown file card is not mistaken for an image result")

