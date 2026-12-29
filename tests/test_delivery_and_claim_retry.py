"""Regression tests for completion-claim grace retries, Still sending extra retry, and proxy avoidance."""
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

with tempfile.TemporaryDirectory() as home:
    os.environ.update(
        MUSE2API_HOME=home,
        MUSE2API_PROFILE_ROOT=home,
        MUSE2API_KEY="test-only",
    )
    spec = importlib.util.spec_from_file_location("delivery_claim_candidate", ROOT / "app.py")
    app = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = app
    spec.loader.exec_module(app)

    # 1. Verify _media_completion_claim distinguishes completion claims from in-progress bubbles
    claim = app.MuseEngine._media_completion_claim
    pending = app.MuseEngine._media_status_pending
    assert claim("全新生成 6 秒视频，不参考历史内容。 成品好了：6 秒视频里，一颗光泽的蓝色球在干净的白色地板上平稳滚动，无人物、无文字、无对白。")
    assert claim("成片好了，已按 9:16 交付。")
    assert claim("视频已生成，规格正好。")
    assert not claim("已按纯文本全新生成启动：16:9 横屏、严格 5 秒、720p。生成完成后我会核验尺寸和时长，再把成品文件发给你。")
    assert not claim("Generation is underway — I'll share the clip when it's ready.")
    assert pending("Generation is underway — I'll share the clip when it's ready.")
    assert not claim("成品保存在\n。")
    assert pending("成品保存在\n。")
    assert not claim("这次没能生成成品：视频生成工具的安全检查拦截了编辑。")
    print("PASS: completion claims separated cleanly from in-progress and refusal bubbles")

    # 2. Verify Still sending raises MuseDeliveryError in _wait_attachment
    class FakeClock:
        def __init__(self):
            self.now = 0.0

        def time(self):
            return self.now

        monotonic = time

        def sleep(self, sec):
            self.now += sec

    clock = FakeClock()
    eng = app.MuseEngine(SimpleNamespace(profile_dir=home))
    eng.page = SimpleNamespace(
        js=lambda _s: json.dumps({
            "cnt": 0, "txt": "", "stop": True,
            "tail": "Still sending · Delivery not confirmed", "path": "/thread/new",
        })
    )
    eng.attachments = lambda: []
    eng._scroll_bottom = lambda: None
    eng._composer_unsent = lambda: ""
    with patch.object(sys.modules["engine"], "time", clock):
        try:
            eng._wait_attachment("", 120, "video")
            raise AssertionError("expected MuseDeliveryError")
        except app.MuseDeliveryError as exc:
            assert "Still sending" in str(exc)
            assert 30.0 <= clock.now < 35.0, clock.now
    print("PASS: Still sending raises MuseDeliveryError after 30s")

    # 3. Verify proxy-avoidance on retries & extra retry for MuseDeliveryError
    a1 = app.store.add_account({"hatch_sess": "a1", "hatch_vml": "a1", "hatch_native_auth_device": "a1"}, "acc1-p1")
    a2 = app.store.add_account({"hatch_sess": "a2", "hatch_vml": "a2", "hatch_native_auth_device": "a2"}, "acc2-p1")
    a3 = app.store.add_account({"hatch_sess": "a3", "hatch_vml": "a3", "hatch_native_auth_device": "a3"}, "acc3-p2")
    a4 = app.store.add_account({"hatch_sess": "a4", "hatch_vml": "a4", "hatch_native_auth_device": "a4"}, "acc4-p3")
    app.store.update_account(a1["id"], proxy={"server": "http://2.57.21.80:7317"})
    app.store.update_account(a2["id"], proxy={"server": "http://2.57.21.80:7317"})
    app.store.update_account(a3["id"], proxy={"server": "http://107.172.156.223:5871"})
    app.store.update_account(a4["id"], proxy={"server": "http://198.23.239.134:6540"})

    # Give a2 the lowest last_used so without proxy avoidance it would be picked right after a1
    app.store.update_account(a1["id"], last_used=1.0)
    app.store.update_account(a2["id"], last_used=2.0)
    app.store.update_account(a3["id"], last_used=3.0)
    app.store.update_account(a4["id"], last_used=4.0)

    picked = app.store.pick_account(
        exclude_ids={a1["id"]},
        avoid_proxies={"http://2.57.21.80:7317"},
        record_use=False,
        kind="video",
    )
    assert picked and picked["id"] == a3["id"], f"expected different proxy a3, got {picked}"
    # Fallback still works when only same-proxy account remains
    fallback = app.store.pick_account(
        exclude_ids={a1["id"], a3["id"], a4["id"]},
        avoid_proxies={"http://2.57.21.80:7317"},
        record_use=False,
        kind="video",
    )
    assert fallback and fallback["id"] == a2["id"], f"expected fallback a2, got {fallback}"
    print("PASS: pick_account prefers a different proxy exit and gracefully falls back")

    # End-to-end _run_generation_locked:
    # Attempt #1 (a1, p1) -> ordinary MuseGenerationError (e.g. missing attachment after claim)
    # Attempt #2 must pick a3 (p2, skipping a2 on p1!) -> raises MuseDeliveryError (Still sending)
    # Attempt #3 gets extra DELIVERY_RETRIES slot, picks a4 (p3, skipping a2 on p1!) -> succeeds!
    app.store.update_account(a1["id"], last_used=1.0)
    app.store.update_account(a2["id"], last_used=2.0)
    app.store.update_account(a3["id"], last_used=3.0)
    app.store.update_account(a4["id"], last_used=4.0)

    seen_attempts = []
    common = [
        patch.object(app, "_renew_and_persist", side_effect=lambda ident, **_: app.store.get_account(ident)),
        patch.object(app.engine, "start"),
        patch.object(app.engine, "reset_thread"),
        patch.object(app.engine, "close_current_page"),
    ]

    def fake_generate(cookies, prompt, **kwargs):
        sess = cookies["hatch_sess"]
        seen_attempts.append(sess)
        if len(seen_attempts) == 1:
            raise app.MuseGenerationError("模型宣称成品已生成但超过 30 秒未出现媒体附件，终止等待并重试: 成品好了")
        if len(seen_attempts) == 2:
            raise app.MuseDeliveryError("提示词未成功送达后端（Still sending / Delivery not confirmed），终止等待并重试")
        return {"filename": "recovered.mp4", "size": 123, "kind": "video"}

    for p in common:
        p.start()
    try:
        with patch.object(app.engine, "generate", side_effect=fake_generate):
            result, winner_id = app._run_generation_locked(
                "A blue ball rolling on a white floor.", "video", 300,
                deadline=app.time.monotonic() + 300,
            )
    finally:
        for p in reversed(common):
            p.stop()

    assert result["filename"] == "recovered.mp4", result
    assert seen_attempts == ["a1", "a3", "a4"], f"expected proxy-avoiding sequence [a1, a3, a4], got {seen_attempts}"
    assert winner_id == a4["id"], winner_id
    print("PASS: claim-timeout + Still sending failover avoids same proxy and recovers on attempt #3")
