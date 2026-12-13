"""Offline regression suite for native One-Tap silent 30d/90d session renewal."""
import asyncio
import json
import os
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import requests
from urllib3.response import HTTPHeaderDict

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ["MUSE2API_HOME"] = tempfile.mkdtemp(prefix="m2a-onetap-")
os.environ.setdefault("MUSE2API_KEY", "test-only")

from config import Config
from store import ONE_TAP_COOKIE, DEVICE_COOKIE, Store, account_expiry, needs_one_tap_renewal
import engine as engine_mod
import app


def make_raw_response(status_code: int, payload: dict, set_cookie_headers: list[str]) -> requests.Response:
    r = requests.Response()
    r.status_code = status_code
    r._content = json.dumps(payload).encode("utf-8")
    r.headers["Content-Type"] = "application/json"
    hdrs = HTTPHeaderDict()
    for sc in set_cookie_headers:
        hdrs.add("Set-Cookie", sc)
    r.raw = SimpleNamespace(headers=hdrs)
    return r


def test_account_expiry_and_due_thresholds():
    now = 1_900_000_000
    # When hatch_sess expires in 4h while hatch_vml has 48h, account_expiry reflects the true 4h cliff.
    ce_cliff = {"hatch_vml": now + 48 * 3600, "hatch_sess": now + 4 * 3600}
    assert account_expiry(ce_cliff, now) == now + 4 * 3600

    # Healthy 28d sess + 28d device + 80d one-tap -> not due yet
    ck = {"hatch_sess": "s1", ONE_TAP_COOKIE: "ot1", DEVICE_COOKIE: "dev1"}
    ce_fresh = {
        "hatch_vml": now + 48 * 3600,
        "hatch_sess": now + 28 * 86400,
        DEVICE_COOKIE: now + 28 * 86400,
        ONE_TAP_COOKIE: now + 80 * 86400,
    }
    assert needs_one_tap_renewal(ck, ce_fresh, now) is False

    # sess < 15d -> due
    assert needs_one_tap_renewal(ck, {**ce_fresh, "hatch_sess": now + 14 * 86400}, now) is True
    # device < 15d -> due
    assert needs_one_tap_renewal(ck, {**ce_fresh, DEVICE_COOKIE: now + 8 * 3600}, now) is True
    # one-tap < 30d -> due
    assert needs_one_tap_renewal(ck, {**ce_fresh, ONE_TAP_COOKIE: now + 7 * 3600}, now) is True
    # expired one-tap -> cannot redeem
    assert needs_one_tap_renewal(ck, {**ce_fresh, ONE_TAP_COOKIE: now - 10}, now) is False


def test_proactive_and_reactive_401_onetap_renewal():
    now = int(time.time())
    calls = []

    def fake_post(url, headers=None, data=None, **kw):
        calls.append(("POST", url, headers.get("Cookie", ""), headers.get("X-Hatch-CSRF-Token")))
        if url.endswith("/api/auth/native/restart"):
            assert "hatch_sess=" not in headers.get("Cookie", "")
            assert f"{ONE_TAP_COOKIE}=ot-old" in headers.get("Cookie", "")
            return make_raw_response(201, {
                "csrf_token": "csrf-123",
                "flow_state": "started",
                "saved_accounts": [{"saved_account_id": "pfbid-abc", "display_label": "u***@gmail.com", "one_tap_available": True}],
            }, [
                "hatch_native_auth_csrf=; Max-Age=0; Path=/; Domain=.muse.ai; HttpOnly; Secure",
                "hatch_native_auth_csrf=csrf-cookie; Max-Age=600; Path=/; SameSite=Strict; HttpOnly; Secure",
                f"{DEVICE_COOKIE}=dev-new; Max-Age=2592000; Path=/; SameSite=Strict; HttpOnly; Secure",
            ])
        if url.endswith("/api/auth/native/one-tap-login"):
            body = json.loads(data or "{}")
            assert body["saved_account_id"] == "pfbid-abc"
            assert headers.get("X-Hatch-CSRF-Token") == "csrf-123"
            return make_raw_response(200, {"redirect_to": "/"}, [
                "hatch_sess=; Max-Age=0; Path=/; Domain=.muse.ai; HttpOnly; Secure",
                "hatch_sess=sess-renewed-30d; Max-Age=2592000; Path=/; HttpOnly; Secure",
                f"{ONE_TAP_COOKIE}=ot-renewed-90d; Max-Age=7776000; Path=/; SameSite=Strict; HttpOnly; Secure",
                "hatch_native_auth_csrf=; Max-Age=0; Path=/; HttpOnly; Secure",
            ])
        if url.endswith("/api/hatch/vm/wake"):
            return make_raw_response(200, {"ok": True}, [])
        raise AssertionError(f"Unexpected POST {url}")

    def fake_get(url, headers=None, **kw):
        cookie = headers.get("Cookie", "")
        calls.append(("GET", url, cookie))
        if "hatch_sess=sess-expired" in cookie:
            return make_raw_response(401, {"error": "unauthorized"}, [])
        assert "hatch_sess=sess-renewed-30d" in cookie
        assert "hatch_native_auth_csrf" not in cookie
        return make_raw_response(200, {"status": "assigned", "vm_id": "vm-1", "vm_state": "RUNNING"}, [
            "hatch_vml=vml-fresh-48h; Max-Age=172800; Path=/; HttpOnly; Secure",
        ])

    # 1) Reactive 401 self-healing when hatch_sess expired unexpectedly
    with patch("requests.post", side_effect=fake_post), patch("requests.get", side_effect=fake_get):
        res = engine_mod.MuseEngine.renew_session_http(
            {"hatch_sess": "sess-expired", ONE_TAP_COOKIE: "ot-old", "datr": "d1"},
            {"hatch_sess": now + 25 * 86400, ONE_TAP_COOKIE: now + 60 * 86400},
            wake_vm=False,
        )
    assert res["ok"] is True and res["one_tap_renewed"] is True
    assert res["cookies"]["hatch_sess"] == "sess-renewed-30d"
    assert res["cookies"][ONE_TAP_COOKIE] == "ot-renewed-90d"
    assert res["cookies"][DEVICE_COOKIE] == "dev-new"
    assert res["cookies"]["hatch_vml"] == "vml-fresh-48h"
    assert "hatch_native_auth_csrf" not in res["cookies"]
    assert res["cookies_exp"]["hatch_sess"] >= now + 29 * 86400
    assert res["cookies_exp"][ONE_TAP_COOKIE] >= now + 89 * 86400

    # 2) Proactive renewal before /api/session when sess < 15d
    calls.clear()
    with patch("requests.post", side_effect=fake_post), patch("requests.get", side_effect=fake_get):
        res2 = engine_mod.MuseEngine.renew_session_http(
            {"hatch_sess": "sess-aging", ONE_TAP_COOKIE: "ot-old"},
            {"hatch_sess": now + 10 * 86400, ONE_TAP_COOKIE: now + 60 * 86400},
            wake_vm=False,
        )
    assert res2["one_tap_renewed"] is True
    assert calls[0][0] == "POST" and calls[0][1].endswith("/restart")


def test_host_prefix_cookie_cdp_injection_and_keepalive_due():
    eng = app.MuseEngine(SimpleNamespace(profile_dir=os.environ["MUSE2API_HOME"], login_wait=1))
    sent = []
    page = SimpleNamespace(send=lambda method, params=None: sent.append((method, params)) or {})
    now = int(time.time())
    eng._apply_cookies(
        page,
        {"hatch_sess": "s1", ONE_TAP_COOKIE: "ot1", "hatch_native_auth_csrf": "drop-me"},
        {ONE_TAP_COOKIE: now + 86400},
    )
    set_calls = [p for m, p in sent if m == "Network.setCookie"]
    ot_calls = [p for p in set_calls if p["name"] == ONE_TAP_COOKIE]
    assert len(ot_calls) == 1
    assert "domain" not in ot_calls[0] and ot_calls[0]["url"] == "https://muse.ai/"
    assert not any(p["name"] == "hatch_native_auth_csrf" for p in set_calls)
    # Unknown expires on hatch_sess must not fabricate +7d expires
    sess_calls = [p for p in set_calls if p["name"] == "hatch_sess"]
    assert all("expires" not in p for p in sess_calls)

    # Keepalive scheduler triggers when one_tap_due=True even if expires_at > 36h and last_keepalive is recent
    orig_store = app.store
    class FakeStore:
        def list_accounts(self):
            return [{
                "id": "due-ot", "label": "due-ot", "enabled": True, "ok": True,
                "expires_at": now + 47 * 3600, "last_keepalive": now - 600,
                "one_tap_due": True,
            }]
    app.store = FakeStore()
    probed = []
    try:
        with patch.object(app, "_probe_account_sync", side_effect=lambda aid, cq=False: (probed.append(aid) or {"id": aid, "ok": True})), \
             patch.object(app.asyncio, "sleep", return_value=None):
            summary = asyncio.run(app.run_keepalive_all(force=False))
        assert probed == ["due-ot"] and summary["refreshed_count"] == 1
    finally:
        app.store = orig_store




def test_issue84_two_stage_renavigate_and_issue85_multistage_stream():
    # Issue #84: stalled first navigate retries Page.navigate once when login_wait > 20 and no auth/proxy error
    eng = app.MuseEngine(SimpleNamespace(profile_dir=os.environ["MUSE2API_HOME"], login_wait=40))
    nav_calls = []
    page = SimpleNamespace(
        send=lambda method, params=None: nav_calls.append((method, params)) or {},
        js=lambda script: "",
        close=lambda: None,
    )
    ready_seq = iter([False, True])
    with patch.object(eng, "renew_session_http", return_value={"ok": True, "cookies": {"hatch_sess": "s"}, "cookies_exp": {}}),          patch.object(eng, "_open_page", return_value=page),          patch.object(eng, "_apply_cookies"),          patch.object(eng, "_wait_ws_ready", side_effect=lambda p, timeout: next(ready_seq)):
        out = eng.ensure_page({"hatch_sess": "s"}, {}, account_id="acc-84")
    assert out is page
    assert sum(1 for m, _ in nav_calls if m == "Page.navigate") == 2

    # Fast-fail when Sign in is already shown on first stage (must NOT re-navigate)
    nav_calls.clear()
    login_page = SimpleNamespace(
        send=lambda method, params=None: nav_calls.append((method, params)) or {},
        js=lambda script: "Please Sign in to Muse",
        close=lambda: None,
    )
    with patch.object(eng, "renew_session_http", return_value={"ok": True, "cookies": {"hatch_sess": "s"}, "cookies_exp": {}}),          patch.object(eng, "_open_page", return_value=login_page),          patch.object(eng, "_apply_cookies"),          patch.object(eng, "_wait_ws_ready", return_value=False):
        try:
            eng.ensure_page({"hatch_sess": "s"}, {}, account_id="acc-84-auth")
        except engine_mod.MuseAuthError:
            pass
        else:
            raise AssertionError("Expected MuseAuthError on Sign in page")
    assert sum(1 for m, _ in nav_calls if m == "Page.navigate") == 1

    # Issue #85: >5s (e.g. 120 ticks) pause with has_stop=True must NOT cut off stream before second phase text
    eng2 = app.MuseEngine(SimpleNamespace(profile_dir=os.environ["MUSE2API_HOME"], login_wait=1, chat_timeout=30))
    polls = (
        [(0, "", False)]
        + [(1, "我先查一下记录…", True)] * 120
        + [(1, "我先查一下记录…\n排查完毕：一切正常。", False)] * 12
    )
    poll_iter = iter(polls)
    with patch.object(eng2, "_poll_chat", side_effect=lambda: next(poll_iter, (1, "我先查一下记录…\n排查完毕：一切正常。", False))),          patch.object(eng2, "_send"),          patch("time.sleep", return_value=None):
        joined = "".join(eng2._chat_stream_turn("帮我排查", 30, None))
    assert "排查完毕：一切正常。" in joined, joined


if __name__ == "__main__":
    test_issue84_two_stage_renavigate_and_issue85_multistage_stream()
    test_account_expiry_and_due_thresholds()
    test_proactive_and_reactive_401_onetap_renewal()
    test_host_prefix_cookie_cdp_injection_and_keepalive_due()
    print("PASS: One-Tap proactive/reactive silent renewal, __Host- CDP cookie, and keepalive scheduler")
