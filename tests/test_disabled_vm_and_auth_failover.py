"""Regression tests for Issue #124:
1. vm_state == "DISABLED" in /api/session and "To use Muse again" in DOM raise MuseAuthError
   so disabled workspaces are marked ok=False instead of polluting healthy routing with
   misleading "找不到聊天输入框" / "找不到上传控件" errors.
2. _run_generation_locked skips consecutive MuseAuthError accounts via AUTH_RETRIES onto a
   healthy account, and preserves MuseAuthError (not MuseQuotaExhaustedError) when no healthy
   accounts remain.
3. safe_chat_stream passes extra_exclude={cur_id} on retry so it never loops back onto the
   same failing account.
"""
import importlib.util
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

with tempfile.TemporaryDirectory() as home:
    os.environ.update(MUSE2API_HOME=home, MUSE2API_PROFILE_ROOT=home, MUSE2API_KEY="test-only")
    spec = importlib.util.spec_from_file_location("disabled_vm_auth_failover_app", ROOT / "app.py")
    app = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = app
    spec.loader.exec_module(app)
    import requests

    def make_resp(code, body):
        jar = requests.cookies.RequestsCookieJar()
        jar.set("hatch_sess", "renewed", expires=1900020000)
        return SimpleNamespace(status_code=code, json=lambda: body, cookies=jar)

    # 1. renew_session_http & _probe_account_sync mark VM: DISABLED as ok=False (MuseAuthError).
    acc_dis = app.store.add_account({"hatch_sess": "dis"}, "dis")
    acc_dis["ok"] = True
    disabled_reply = make_resp(200, {"status": "assigned", "vm_id": "vm-dis", "vm_state": "DISABLED"})
    with patch("requests.get", return_value=disabled_reply):
        try:
            app.MuseEngine.renew_session_http({"hatch_sess": "dis"})
            raise AssertionError("expected MuseAuthError on vm_state=DISABLED")
        except app.MuseAuthError as exc:
            assert "DISABLED" in str(exc), str(exc)

        probe_res = app._probe_account_sync(acc_dis["id"])
        assert probe_res["ok"] is False and "DISABLED" in probe_res.get("error", ""), probe_res
        assert app.store.get_account(acc_dis["id"])["ok"] is False
    print("PASS: vm_state=DISABLED raises MuseAuthError and probe marks account ok=False")

    # 2. ensure_page / _send / _set_input_files classify "To use Muse again" as MuseAuthError,
    #    while ordinary missing composer/upload elements remain MuseGenerationError.
    assigned_ok = make_resp(200, {"status": "assigned", "vm_id": "vm-ok", "vm_state": "UNKNOWN"})
    eng = app.MuseEngine(SimpleNamespace(profile_dir=home, login_wait=0))

    disabled_page = SimpleNamespace(
        js=lambda script: "Muse is disconnected\nWe disconnected Muse to protect your information." if "innerText" in script else None,
        send=lambda *a, **k: {"result": {"result": {}}},
        close=lambda: None,
    )
    with patch.object(eng, "_open_page", return_value=disabled_page), \
         patch.object(eng, "_apply_cookies"), \
         patch("requests.get", return_value=assigned_ok):
        try:
            eng.ensure_page({"hatch_sess": "dis"})
            raise AssertionError("expected MuseAuthError in ensure_page for Muse is disconnected")
        except app.MuseAuthError as exc:
            assert "停用" in str(exc), str(exc)

    eng.page = SimpleNamespace(
        js=lambda script: "To use Muse again" if "innerText" in script else None,
        send=lambda *a, **k: {"result": {"result": {}}},
        close=lambda: None,
    )
    try:
        eng._send("hello")
        raise AssertionError("expected MuseAuthError in _send for To use Muse again")
    except app.MuseAuthError as exc:
        assert "停用" in str(exc), str(exc)

    eng.page = disabled_page
    try:
        eng._set_input_files(["/tmp/nonexistent.png"])
        raise AssertionError("expected MuseAuthError in _set_input_files for Muse is disconnected")
    except app.MuseAuthError as exc:
        assert "停用" in str(exc), str(exc)

    plain_missing_page = SimpleNamespace(
        js=lambda script: "Show in library" if "innerText" in script else None,
        send=lambda *a, **k: {"result": {"result": {}}},
        close=lambda: None,
    )
    eng.page = plain_missing_page
    for fn, args in ((eng._send, ("hello",)), (eng._set_input_files, (["/tmp/a.png"],))):
        try:
            fn(*args)
            raise AssertionError("expected MuseGenerationError on plain missing DOM")
        except app.MuseAuthError:
            raise AssertionError("plain missing DOM must not be misclassified as MuseAuthError")
        except app.MuseGenerationError:
            pass
    eng.page = None
    print("PASS: To use Muse again raises MuseAuthError across ensure_page/_send/_set_input_files")

    # 3. _run_generation_locked skips 2 consecutive disabled/invalid accounts via AUTH_RETRIES
    #    onto a 3rd healthy account, marking the first 2 ok=False.
    app.store.accounts.clear()
    a1 = app.store.add_account({"hatch_sess": "bad1"}, "bad1")
    a2 = app.store.add_account({"hatch_sess": "bad2"}, "bad2")
    a3 = app.store.add_account({"hatch_sess": "good3"}, "good3")
    for idx, acc in enumerate((a1, a2, a3), 1):
        acc["ok"] = True
        acc["last_used"] = float(idx)

    seen_pre = []

    def fake_renew(aid, wake_vm=True, force=False):
        acc = app.store.get_account(aid)
        seen_pre.append(acc["label"])
        if acc["label"] in ("bad1", "bad2"):
            exc = app.MuseAuthError("账号工作区已被 muse.ai 停用 (VM: DISABLED)，请在官网查看账号状态")
            app.store.mark(aid, False, str(exc))
            raise exc
        return acc

    with patch.object(app, "_renew_and_persist", side_effect=fake_renew), \
         patch.object(app.engine, "start"), \
         patch.object(app.engine, "reset_thread"), \
         patch.object(app.engine, "close_current_page"), \
         patch.object(app, "_sync_cookies"), \
         patch.object(app.engine, "generate", return_value={"filename": "ok.mp4", "size": 123, "kind": "video"}):
        res, winner = app._run_generation_locked("prompt", "video", 120, deadline=app.time.monotonic() + 120)
    assert res["filename"] == "ok.mp4" and winner == a3["id"], (res, winner)
    assert seen_pre == ["bad1", "bad2", "good3"], seen_pre
    assert app.store.get_account(a1["id"])["ok"] is False
    assert app.store.get_account(a2["id"])["ok"] is False
    assert app.store.get_account(a3["id"])["ok"] is True
    print("PASS: AUTH_RETRIES skips consecutive disabled accounts onto healthy account")

    # 4. When the remaining pool has only ok=False accounts, video retry preserves MuseAuthError
    #    instead of raising a misleading MuseQuotaExhaustedError ("暂无未冷却的可用视频账号").
    seen_all_bad = []

    def all_bad_renew(aid, wake_vm=True, force=False):
        acc = app.store.get_account(aid)
        seen_all_bad.append(acc["label"])
        exc = app.MuseAuthError("账号工作区已被 muse.ai 停用 (VM: DISABLED)，请在官网查看账号状态")
        app.store.mark(aid, False, str(exc))
        raise exc

    with patch.object(app, "_renew_and_persist", side_effect=all_bad_renew), \
         patch.object(app.engine, "start"), \
         patch.object(app.engine, "close_current_page"):
        try:
            app._run_generation_locked("prompt", "video", 120, deadline=app.time.monotonic() + 120)
            raise AssertionError("expected MuseAuthError when last healthy account is disabled")
        except app.MuseQuotaExhaustedError as exc:
            raise AssertionError(f"must preserve MuseAuthError, not quota error: {exc}")
        except app.MuseAuthError as exc:
            assert "DISABLED" in str(exc), str(exc)
    assert seen_all_bad == ["good3"], seen_all_bad
    print("PASS: all-disabled video pool preserves MuseAuthError without misleading quota error")

    # 5. safe_chat_stream retry passes extra_exclude={cur_id} so it rotates to another account
    #    even when cur_id has the oldest last_used timestamp.
    app.store.accounts.clear()
    c1 = app.store.add_account({"hatch_sess": "chat1"}, "chat1")
    c2 = app.store.add_account({"hatch_sess": "chat2"}, "chat2")
    c1["ok"] = True
    c2["ok"] = True
    c1["last_used"] = 1.0
    c2["last_used"] = 100.0  # Much newer than c1; without extra_exclude, retry would pick c1 again!

    chat_seen = []

    def fake_chat_stream(cookies, prompt, expires, timeout, account_id=None, stop_event=None, reference_images=None):
        chat_seen.append(cookies["hatch_sess"])
        if cookies["hatch_sess"] == "chat1":
            raise app.MuseGenerationError("first account failed")
        yield "hello from chat2"

    with patch.object(app, "_renew_and_persist", side_effect=lambda aid, **_: app.store.get_account(aid)), \
         patch.object(app.engine, "start"), \
         patch.object(app.engine, "close_current_page"), \
         patch.object(app, "_sync_cookies"), \
         patch.object(app.engine, "chat_stream", side_effect=fake_chat_stream):
        chunks = list(app.safe_chat_stream(c1["cookies"], "hi", None, 30, account_id=c1["id"]))
    assert chunks == ["hello from chat2"], chunks
    assert chat_seen == ["chat1", "chat2"], chat_seen
    print("PASS: safe_chat_stream excludes failed cur_id on retry and fails over to chat2")

print("ALL DISABLED-VM AND AUTH FAILOVER TESTS PASSED!")
