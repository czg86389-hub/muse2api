"""Rolling 24h video quota tracking, cooldown, load-balancing, and automatic failover."""
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import time
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

with tempfile.TemporaryDirectory() as home:
    os.environ.update(MUSE2API_HOME=home, MUSE2API_PROFILE_ROOT=home,
                      MUSE2API_KEY="test-only")
    spec = importlib.util.spec_from_file_location("video_rolling_cooldown_candidate", ROOT / "app.py")
    app = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = app
    spec.loader.exec_module(app)

    # 1. Quota reply classification & _media_status_pending guard.
    is_quota = app.MuseEngine._media_quota_exhausted
    is_pending = app.MuseEngine._media_status_pending
    for text in (
        "这条现在还是生成不了：内置视频通道的滚动 24 小时额度仍在耗尽周期内，我没有重复探额度。",
        "这条这次没生成出来——是 Muse 内置视频通道的滚动 24 小时额度已经用完了，系统直接返回了限额。",
        "通道仍返回滚动 24 小时视频额度已耗尽，没有成片文件返回。",
        "当前视频额度已用完，额度恢复后自动生成并交付这一版。",
        "Sorry, your rolling 24h video quota is exhausted.",
        "Daily video limit reached. Please try again later.",
        "这次没能生成成功：视频额度已达到过去 7 天的上限，系统提示稍后再试，所以没有成片可交付。",
        "这次没能生成出成品视频：当前视频生成额度已达最近 7 天上限，通道直接拒绝了生成，所以没有可交付的 MP4 文件。",
        "这次没能生成成品：Muse 内置视频通道提示最近 7 天的视频生成额度已达上限。",
        "原因是视频生成额度已达上限：过去 7 天的视频 limit 已用完，系统提示稍后再试。",
        "Your video quota for the past 7 days has been reached.",
        "Muse: You've reached your weekly video generation limit. Upgrade now to create more videos. Upgrade",
    ):
        assert is_quota(text), f"should detect quota exhaustion: {text}"
        assert not is_pending(text), f"quota reply must not be treated as pending: {text}"

    for text in (
        "已开始使用内置视频通道生成，预计需要 2 分钟。",
        "滚动 24 小时视频额度已恢复，视频已生成，等待附件加载。",
        "过去 7 天视频额度已恢复，视频已生成，等待附件加载。",
        "视频已生成，规格正好：720x1280 竖屏、时长 6 秒。",
        "",
    ):
        assert not is_quota(text), f"false positive on non-quota text: {text}"
    for text in ("You have not reached your weekly video generation limit.",
                 "Your weekly video generation limit resets on Monday.",
                 "You have reached your file size limit.", "File size limit reached.",
                 "每周视频额度还剩 3 次。", "每周视频生成额度尚未达到上限",
                 "本周视频额度已恢复，可以继续生成。", "本周视频生成次数已达到上限？"):
        assert not is_quota(text), text
    print("PASS: rolling 24h quota exhaustion replies are classified cleanly")

    # 2. Load balancing by lowest 24h video count & video-only cooldown isolation.
    a1 = app.store.add_account({"hatch_sess": "one", "hatch_vml": "one",
                                "hatch_native_auth_device": "one"}, "one")
    a2 = app.store.add_account({"hatch_sess": "two", "hatch_vml": "two",
                                "hatch_native_auth_device": "two"}, "two")
    a3 = app.store.add_account({"hatch_sess": "three", "hatch_vml": "three",
                                "hatch_native_auth_device": "three"}, "three")

    now = int(time.time())
    for a in app.store.accounts:
        a["ok"] = True
        if a["id"] == a1["id"]:
            # 35 videos; oldest was 22.5h ago -> rolls off in ~1.5h.
            a["video_timestamps"] = [now - int(22.5 * 3600) + i * 60 for i in range(35)]
            a["last_used"] = now - 600
        elif a["id"] == a2["id"]:
            a["video_timestamps"] = [now - 7200, now - 3600, now - 1800]
            a["last_used"] = now - 500
        elif a["id"] == a3["id"]:
            a["video_timestamps"] = [now - 3600]
            a["last_used"] = now - 10  # Most recently used, yet lowest 24h count.

    picked = app.store.pick_account(kind="video", record_use=False)
    assert picked["id"] == a1["id"], f"expected least-recently-used account {a1['id']}, got {picked['id']}"
    print("PASS: video scheduler prefers least-recently-used account (round-robin)")

    # 3. Rolling cooldown duration calculation & escalation.
    until1 = app.store.mark_video_cooldown(a1["id"], "滚动 24 小时视频额度已耗尽", mode="quota")
    delta1 = until1 - int(time.time())
    assert 5400 <= delta1 <= 6000, f"expected ~1.5h+5m rolling cooldown, got {delta1}s"

    until2 = app.store.mark_video_cooldown(a1["id"], "仍在耗尽周期内", mode="quota")
    delta2 = until2 - int(time.time())
    assert delta2 >= 7100, f"expected >=2h escalated cooldown on streak=2, got {delta2}s"

    # Cooling account is skipped for video, yet still usable for image & chat.
    assert app.store.pick_account(kind="video", exclude_ids={a2["id"], a3["id"]}, record_use=False) is None
    img_acc = app.store.pick_account(kind="image", exclude_ids={a2["id"], a3["id"]}, record_use=False)
    assert img_acc and img_acc["id"] == a1["id"], "video cooldown must not block image generation"
    chat_acc = app.store.pick_account(kind="chat", exclude_ids={a2["id"], a3["id"]}, record_use=False)
    assert chat_acc and chat_acc["id"] == a1["id"], "video cooldown must not block chat"
    print("PASS: rolling cooldown calculation, escalation, and video-only isolation")

    # 4. Timeout cooldown distinguishes fresh accounts (20m) vs high-usage accounts (>=1h).
    u_short = app.store.mark_video_cooldown(a2["id"], "等待生成超时，未出现新的生成结果", mode="timeout")
    assert 1100 <= (u_short - int(time.time())) <= 1300, u_short - int(time.time())
    assert app.store.clear_video_cooldown(a2["id"]) is True
    assert app.store.clear_video_cooldown(a1["id"]) is True
    # Reset a1 timestamps to 0 so we can test intra-task failover deterministically.
    # First attempt must land on a1 ("one"); exhausted account is cooled and
    # excluded, so failover picks a2 ("two").
    for a in app.store.accounts:
        a["video_timestamps"] = []
        a["last_used"] = 0.0
    a1_ref = app.store.get_account(a1["id"])
    a2_ref = app.store.get_account(a2["id"])
    a3_ref = app.store.get_account(a3["id"])
    a1_ref["last_used"] = 1.0
    a2_ref["last_used"] = 2.0
    a3_ref["last_used"] = 3.0

    # 5. Intra-task automatic failover on MuseQuotaExhaustedError.
    calls = []

    def quota_then_ok(cookies, prompt, **kwargs):
        sess = cookies["hatch_sess"]
        calls.append(sess)
        if sess == "one":
            raise app.MuseQuotaExhaustedError("账号视频/媒体额度已耗尽: 滚动 24 小时视频额度已用完")
        return {"filename": f"{sess}.mp4", "size": 42, "kind": "video"}

    with patch.object(app, "_renew_and_persist", side_effect=lambda ident, **_: app.store.get_account(ident)), \
         patch.object(app.engine, "start"), patch.object(app.engine, "reset_thread"), \
         patch.object(app.engine, "close_current_page"), \
         patch.object(app.engine, "generate", side_effect=quota_then_ok):
        res, used_id = app._run_generation_locked("video prompt", "video", 120,
                                                  deadline=app.time.monotonic() + 120)
    assert res["filename"] == "two.mp4" and used_id == a2["id"], (res, used_id)
    assert calls == ["one", "two"], calls
    assert app.store.is_video_cooling(app.store.get_account(a1["id"])), "exhausted account must be cooled"
    assert len(app.store.get_account(a2["id"])["video_timestamps"]) == 1, "winning account must record video timestamp"
    print("PASS: quota exhaustion cools the exhausted account and fails over within the same task")

    # 6. Fast-fail when ALL enabled accounts are cooling.
    app.store.mark_video_cooldown(a2["id"], "quota", mode="quota")
    app.store.mark_video_cooldown(a3["id"], "quota", mode="quota")
    t0 = time.monotonic()
    try:
        app.ACCOUNT_POOL.acquire(kind="video", timeout=10.0)
    except app.MuseQuotaExhaustedError as exc:
        assert time.monotonic() - t0 < 1.0, "all-cooling acquire must fail fast"
        assert "冷却中" in str(exc), str(exc)
    else:
        raise AssertionError("all-cooling acquire did not raise MuseQuotaExhaustedError")
    print("PASS: all-cooling pool fails fast with earliest recovery message")

    # 7. Startup seeding ignores restart-interrupted tasks and restores cooldown from real failures.
    app.store.clear_video_cooldown(a1["id"])
    a1_obj = app.store.get_account(a1["id"])
    a1_obj["video_cooldown_cleared_at"] = 0
    a1_obj["video_timestamps"] = []
    app.store.tasks = {
        "t_ok_1": {"kind": "video", "account": a1["id"], "status": "completed",
                   "created_at": now - int(22 * 3600), "updated_at": now - int(22 * 3600) + 90},
        "t_quota": {"kind": "video", "account": a1["id"], "status": "failed",
                    "created_at": now - 1800, "updated_at": now - 1700,
                    "error": "模型未生成媒体，仅返回文本: 滚动 24 小时视频额度已耗尽"},
        "t_restart": {"kind": "video", "account": a1["id"], "status": "failed",
                      "created_at": now - 60, "updated_at": now - 30,
                      "error": "服务重启中断了任务，请重新提交"},
    }
    app.store.seed_video_history_from_tasks()
    assert len(a1_obj["video_timestamps"]) == 1, a1_obj["video_timestamps"]
    assert app.store.is_video_cooling(a1_obj), "restart-interrupted task must not mask prior quota failure"
    print("PASS: startup seeding ignores restart interruptions and restores rolling cooldown")

    # 8. 7-day quota exhaustion cools for a full 7 days, upgrades legacy short cooldowns on boot, and fast-fails POST /v1/videos with 503.
    app.store.clear_video_cooldown(a1["id"])
    until_7d = app.store.mark_video_cooldown(
        a1["id"],
        "账号视频/媒体额度已耗尽: 这次没能生成成功：视频额度已达到过去 7 天的上限，系统提示稍后再试",
        mode="quota",
    )
    delta_7d = until_7d - int(time.time())
    assert 7 * 86400 - 30 <= delta_7d <= 7 * 86400 + 30, f"expected ~7d cooldown, got {delta_7d}s"
    assert "7天额度冷却" in (app.store.get_account(a1["id"]).get("note") or "")

    # Startup seeding restores 7-day cooldown from tasks.json even >6h after failure,
    # AND upgrades accounts.json saved weekly cooldown reason that previously had a short 30m/6h cap.
    app.store.clear_video_cooldown(a2["id"])
    a2_obj = app.store.get_account(a2["id"])
    a2_obj["video_cooldown_cleared_at"] = 0
    a2_obj["video_timestamps"] = []
    app.store.tasks = {
        "t_7d_fail": {
            "kind": "video", "account": a2["id"], "status": "failed",
            "created_at": now - 10 * 3600, "updated_at": now - 10 * 3600,
            "error": "模型未生成媒体，仅返回文本: 这次没能生成成功：视频额度已达到过去 7 天的上限，系统提示稍后再试",
        },
    }
    a3_obj = app.store.get_account(a3["id"])
    a3_obj["video_cooldown_cleared_at"] = 0
    a3_obj["video_timestamps"] = []
    a3_obj["video_cooldown_until"] = now + 300
    a3_obj["video_cooldown_reason"] = "账号视频/媒体额度已耗尽: 过去 7 天的视频 limit 已用完"
    a3_obj["checked_at"] = now - 3600
    app.store.seed_video_history_from_tasks()
    assert (a2_obj["video_cooldown_until"] - now) > 6 * 86400, f"expected ~6.5d left for a2, got {a2_obj['video_cooldown_until'] - now}s"
    assert (a3_obj["video_cooldown_until"] - now) > 6 * 86400, f"expected ~6.9d left for a3, got {a3_obj['video_cooldown_until'] - now}s"

    # All 3 accounts are now cooling -> POST /v1/videos fast-fails with HTTP 503 ("无可用渠道")
    import asyncio
    try:
        asyncio.run(app.create_video(app.VideoRequest(prompt="test video", model="muse-video-2.0"), _=None))
    except app.HTTPException as exc:
        assert exc.status_code == 503, exc.status_code
        assert "无可用渠道" in str(exc.detail) and "冷却中" in str(exc.detail), exc.detail
    else:
        raise AssertionError("create_video should fast-fail 503 when all video accounts are cooling")
    print("PASS: 7-day cooldown, legacy cooldown upgrade on boot, and 503 fast-fail on all-cooling pool")

    # 9. Startup seeding deduplicates completion times, cleans legacy created_at duplicates,
    #    and preserves distinct same-second completions (v1.6.18).
    app.store.clear_video_cooldown(a1["id"])
    a1_obj = app.store.get_account(a1["id"])
    start, end = now - 500, now - 300
    a1_obj["video_timestamps"] = [start, end - 1, now - 20]
    app.store.tasks = {"a": dict(kind="video", account=a1["id"], status="completed",
                                created_at=start, updated_at=end)}
    for _ in range(2):
        app.store.seed_video_history_from_tasks()
        assert a1_obj["video_timestamps"] == [end, now - 20], a1_obj["video_timestamps"]
    app.store.tasks["b"] = dict(app.store.tasks["a"], created_at=start + 1, video_completed_at=end)
    for _ in range(2):
        app.store.seed_video_history_from_tasks()
        assert a1_obj["video_timestamps"] == [end, end, now - 20], a1_obj["video_timestamps"]

    # Upstream weekly prefix also triggers 7-day video-only cooldown (images stay available).
    app.store.clear_video_cooldown(a1["id"])
    reason = "视频周额度已耗尽（恢复时间未知）"
    with patch.object(app.engine, "reset_thread"):
        app._record_generation_failure(a1_obj, app.MuseQuotaExhaustedError(reason), "video")
    assert 7 * 86400 - 30 <= a1_obj["video_cooldown_until"] - time.time() <= 7 * 86400 + 30
    assert a1_obj["ok"] and "7天额度冷却" in a1_obj["note"]
    assert app.store.pick_account(preferred_id=a1["id"], rotate=False, kind="image", record_use=False)["id"] == a1["id"]
    assert app.store.pick_account(kind="video", record_use=False) is None
    print("PASS: repeated startup de-duplication, same-second jobs and 7-day weekly video-only pause")
    # 10. Issue #102 & PR #101: video_daily_budget_exhausted 7-day text + weekly_reset snapshot timestamp
    msg_102 = "video_daily_budget_exhausted — Your video limit for the last 7 days has been reached. Please try again later."
    assert app.MuseEngine._media_quota_exhausted(msg_102), "Issue #102 message must be detected as quota exhaustion"
    assert app.MuseEngine._QUOTA_EXHAUSTED_WEEKLY_RE.search(msg_102), "Issue #102 message must match weekly/7-day quota regex"
    import datetime as _dt
    future_dt = (_dt.datetime.now() + _dt.timedelta(days=2)).replace(hour=0, minute=0, second=0, microsecond=0)
    app.store.clear_video_cooldown(a1["id"])
    a1_obj["quota"] = {"weekly_reset": future_dt.strftime("%b %d, %Y")}
    until_snap = app.store.mark_video_cooldown(a1["id"], msg_102, mode="quota")
    assert abs(until_snap - int(future_dt.timestamp())) <= 5, (until_snap, int(future_dt.timestamp()))
    print("PASS: Issue #102 video_daily_budget_exhausted weekly detection and PR #101 weekly_reset timestamp")

    # 11. Issue #124: hourly video limit & Chinese 「生成限额已达到」 phrasing (hourly + 7-day),
    #     negation guards, 1-hour cooldown, startup seeding, and intra-task failover.
    msg_hourly_1 = (
        "未能生成：内置视频通道最近一小时的生成限额已达到，没有成品可交付，本轮未重试。"
        " 原始 brief 已保存，限额恢复后可直接重跑，无需重新提供。"
    )
    msg_hourly_2 = "yb-P01.mp4 这次没能生成：内置通道提示已达到最近一小时的视频生成上限，所以暂时没有成品文件。"
    msg_hourly_en = "Your hourly video generation limit has been reached. Please try again later."
    msg_weekly_xian_e = (
        "yb-P16.mp4 未能生成：内置视频通道近 7 天的生成限额已达到，没有成品可交付，本轮未重试。"
        " 参考图和完整 brief 已保存，限额恢复后可直接重跑，无需重新上传。"
    )
    for txt in (msg_hourly_1, msg_hourly_2, msg_hourly_en):
        assert is_quota(txt), f"should detect hourly quota: {txt}"
        assert not app.MuseEngine._QUOTA_EXHAUSTED_WEEKLY_RE.search(txt), f"hourly must not match weekly: {txt}"
        assert app.store.is_hourly_video_quota_reason(txt), f"store must classify as hourly: {txt}"
        assert not app.store.is_weekly_video_quota_reason(txt), f"store must not classify hourly as weekly: {txt}"
        assert not is_pending(txt), f"hourly limit must not be pending: {txt}"

    assert is_quota(msg_weekly_xian_e), "7-day 「生成限额已达到」 must be detected as quota exhaustion"
    assert app.MuseEngine._QUOTA_EXHAUSTED_WEEKLY_RE.search(msg_weekly_xian_e), (
        "7-day 「生成限额已达到」 must match weekly quota regex"
    )
    assert app.store.is_weekly_video_quota_reason(msg_weekly_xian_e)
    assert not app.store.is_hourly_video_quota_reason(msg_weekly_xian_e)

    # Guard against false positives on negations, recovery notices, and non-1h windows.
    for non_quota in (
        "内置视频通道最近一小时的生成限额尚未达到",
        "最近一小时的视频限额已恢复，可以继续生成。",
        "最近一小时的视频限额已达到？",
        "You have not reached your hourly video generation limit.",
        "Your hourly video limit has reset.",
        "已开始使用内置视频通道生成，预计 1 小时内交付。",
    ):
        assert not is_quota(non_quota), f"false positive on non-quota text: {non_quota}"
    assert not app.store.is_hourly_video_quota_reason("滚动 24 小时视频额度已耗尽")
    assert not app.store.is_hourly_video_quota_reason("最近 21 小时视频额度已耗尽")

    # Hourly cooldown lasts ~1 hour (not 2-6h 24h-quota escalation) and labels 「小时额度冷却」.
    for a in app.store.accounts:
        app.store.clear_video_cooldown(a["id"])
        a["quota"] = {}
        a["video_timestamps"] = []
    until_h = app.store.mark_video_cooldown(a1["id"], msg_hourly_1, mode="quota")
    delta_h = until_h - int(time.time())
    assert 3570 <= delta_h <= 3630, f"expected ~1h hourly cooldown, got {delta_h}s"
    assert "小时额度冷却" in (app.store.get_account(a1["id"]).get("note") or "")

    # Startup seeding restores 1h cooldown anchored at failure timestamp.
    app.store.clear_video_cooldown(a2["id"])
    a2_obj = app.store.get_account(a2["id"])
    a2_obj["video_cooldown_cleared_at"] = 0
    fts_recent = int(time.time()) - 1200
    app.store.tasks = {
        "t_hourly_fail": {
            "kind": "video", "account": a2["id"], "status": "failed",
            "created_at": fts_recent - 60, "updated_at": fts_recent,
            "error": f"账号视频/媒体额度已耗尽: {msg_hourly_1}",
        },
    }
    app.store.seed_video_history_from_tasks()
    rem_h = a2_obj["video_cooldown_until"] - int(time.time())
    assert 2350 <= rem_h <= 2450, f"expected ~40m remaining on seeded 1h cooldown, got {rem_h}s"
    assert "小时额度冷却" in (a2_obj.get("note") or "")

    # End-to-end intra-task failover on hourly quota error.
    for idx, acc in enumerate((a1_ref, a2_ref, a3_ref), 1):
        app.store.clear_video_cooldown(acc["id"])
        acc["last_used"] = float(idx)
    h_calls = []

    def hourly_then_ok(cookies, prompt, **kwargs):
        sess = cookies["hatch_sess"]
        h_calls.append(sess)
        if sess == "one":
            raise app.MuseQuotaExhaustedError(f"账号视频/媒体额度已耗尽: {msg_hourly_1}")
        return {"filename": f"{sess}_ok.mp4", "size": 99, "kind": "video"}

    with patch.object(app, "_renew_and_persist", side_effect=lambda ident, **_: app.store.get_account(ident)), \
         patch.object(app.engine, "start"), patch.object(app.engine, "reset_thread"), \
         patch.object(app.engine, "close_current_page"), \
         patch.object(app.engine, "generate", side_effect=hourly_then_ok):
        res_h, winner_h = app._run_generation_locked("video prompt", "video", 120,
                                                     deadline=app.time.monotonic() + 120)
    assert res_h["filename"] == "two_ok.mp4" and winner_h == a2["id"], (res_h, winner_h)
    assert h_calls == ["one", "two"], h_calls
    assert "小时额度冷却" in (app.store.get_account(a1["id"]).get("note") or "")
    print("PASS: Issue #124 hourly & 7-day 限额 detection, 1h cooldown, seeding, and failover")
print("ALL VIDEO ROLLING COOLDOWN TESTS PASSED!")
