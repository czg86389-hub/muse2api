"""Regression tests for two-phase in-progress video notices, bounded stall timeout,
and per-account risk-control / scheduled-task failover."""
import importlib.util
import os
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tests.test_video_late_attachment import scenario  # noqa: E402

source = ROOT / "engine.py"

# 1. Two-phase in-progress notices (observed on Muse Video 2 where the assistant first
# posts a short acknowledgement bubble and delivers the video card 1-6 minutes later)
# must wait for the real video attachment instead of failing at ~15 polls.
for idx, notice in enumerate([
    "生成中，完成后直接发你。",
    "正在用你刚上传的这张图生成 8 秒 3:4 竖版视频。",
    "已收到这张参考图，我来按 3:4、8 秒规格生成视频。",
    "已收到，本次只用这张新图生成 8 秒 3:4 视频，生成完直接发你。",
    "Generating your 8-second 3:4 video from the uploaded image.",
]):
    res = scenario(source, notice, ready_at=150, timeout=900)
    assert res["outcome"] == "video" and res["elapsed"] >= 150, (idx, notice, res)

# 2. Bounded pending timeout: if an account replies "生成中…" but silently drops the job
# (or is silently throttled/risk-controlled), stop waiting at ~420s when ample budget
# remains (>=60s) and raise a rotatable MuseGenerationError rather than stalling all 900s.
stalled = scenario(source, "生成中，完成后直接发你。", ready_at=None, timeout=900)
assert stalled["outcome"] == "MuseGenerationError", stalled
assert 420 <= stalled["elapsed"] < 435, stalled
print("PASS: in-progress notices wait for late video and abort after 420s if silently stalled")

# 3. Single-account risk-control placeholder ("This message couldn’t be displayed.") and
# unrequested Scheduled task creation must fast-fail (<20s) with rotatable MuseGenerationError
# (NOT terminal MuseModelRefusalError, which would block rotation to a healthy account).
for rotatable_txt in [
    "This message couldn’t be displayed.",
    "This message couldn't be displayed.",
    "3:4视频自动重试 Scheduled task 重新生成并交付3:4、8秒无声视频 View scheduled task",
]:
    r = scenario(source, rotatable_txt, ready_at=None, timeout=900)
    assert r["outcome"] == "MuseGenerationError" and r["elapsed"] < 20, (rotatable_txt, r)
print("PASS: couldn't-be-displayed placeholder and scheduled-task replies fast-fail as rotatable error")

# 4. Outage replies that also mention delayed auto-retry ("10分钟后再自动重试一次，完成后直接发到这里")
# must NOT be mistaken for active generation; they must fast-fail as MuseServiceBusyError.
for busy_txt in [
    "这次没有生成成功：视频工具两次都在服务端失败，项目目录为空，没有可交付的 MP4，所以我没有自行再重试。",
    "这次没能生成：已按本次上传图和 brief 提交严格 3:4、8 秒的视频，但生成服务两次返回服务器错误，结果无法确认，所以没有可交付的 MP4 附件。",
    "重试仍失败，视频生成服务暂时无法确认结果，本次没有生成视频文件。",
    "刚才自动重试时生成服务仍繁忙，暂未生成成功。我会在约10分钟后再自动重试一次，完成后直接发到这里。",
]:
    b = scenario(source, busy_txt, ready_at=None, timeout=900)
    assert b["outcome"] == "MuseServiceBusyError" and b["elapsed"] < 20, (busy_txt, b)
print("PASS: backend server errors and busy auto-retry notices classify as MuseServiceBusyError")

# 5. End-to-end pool check: app._run_generation_locked rotates onto a second healthy account
# when the first account hits a rotatable risk-control / stalled-pending MuseGenerationError.
with tempfile.TemporaryDirectory() as home:
    os.environ.update(MUSE2API_HOME=home, MUSE2API_PROFILE_ROOT=home, MUSE2API_KEY="test-only")
    spec = importlib.util.spec_from_file_location("risk_rotate_app", ROOT / "app.py")
    app = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = app
    spec.loader.exec_module(app)
    app.store.add_account({"hatch_sess": "acc_risk", "hatch_vml": "1", "hatch_native_auth_device": "1"}, "acc_risk")
    app.store.add_account({"hatch_sess": "acc_good", "hatch_vml": "2", "hatch_native_auth_device": "2"}, "acc_good")
    calls = []

    def fake_gen(cookies, prompt, **kwargs):
        calls.append(cookies["hatch_sess"])
        if len(calls) == 1:
            raise app.MuseGenerationError(
                "单账号返回异常或触发风控拦截（已切换账号重试）: This message couldn’t be displayed.")
        return {"filename": "recovered.mp4", "size": 1024, "kind": "video"}

    with patch.object(app, "_renew_and_persist", side_effect=lambda ident, **_: app.store.get_account(ident)), \
         patch.object(app.engine, "start"), patch.object(app.engine, "generate", side_effect=fake_gen), \
         patch.object(app.engine, "reset_thread"), patch.object(app.engine, "close_current_page"):
        res, _ = app._run_generation_locked("video", "video", 120, deadline=app.time.monotonic() + 120)
        assert res["filename"] == "recovered.mp4", res
        assert len(calls) == 2 and calls[0] != calls[1], calls
print("PASS: pool rotates to a healthy account after single-account risk/display failure")
