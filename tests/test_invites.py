"""Invite code pool, engine scan/redeem, and admin invite routes (no network).

Run: PYTHONPATH=. python tests/test_invites.py
"""
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import invites  # noqa: E402


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "invites.json")
        self.store = invites.InviteStore(self.path)

    def tearDown(self):
        self.tmp.cleanup()

    def test_import_dedup_and_normalize(self):
        r = self.store.import_codes(["w3ague", " W3AGUE ", "abc123"], source="manual")
        self.assertEqual(r["added"], ["W3AGUE", "ABC123"])
        r2 = self.store.import_codes("W3AGUE", source="scan", source_account_id="acc1")
        self.assertEqual(r2["duplicates"], ["W3AGUE"])
        items = self.store.list_invites()
        self.assertEqual(len(items), 2)
        rec = self.store.get("w3ague")
        self.assertEqual(rec["source_account_id"], "acc1")
        self.assertEqual(rec["source"], "manual")
        for key in ("code", "status", "source_account_id", "source", "used_by_account_id",
                    "discovered_at", "used_at", "note"):
            self.assertIn(key, rec)
        self.assertEqual(rec["status"], "unused")

    def test_freeform_extraction(self):
        text = ("Check out Muse.\n\nCode: W3AGUE\nhttps://muse.ai/join\n"
                "邀请码：QW12ER\nhttps://muse.ai/invite/zz99yy\n"
                "hello world this is plain text\n"
                "KLM789\n")
        codes = invites.extract_codes(text)
        self.assertEqual(codes, ["W3AGUE", "QW12ER", "ZZ99YY", "KLM789"])
        self.assertNotIn("HELLO", codes)
        r = self.store.import_codes(text)
        self.assertEqual(r["added_count"], 4)
        self.assertEqual(invites.extract_codes(["ab", "TOOLONGCODETHATISWAYTOOLONG", "abc-12"]), [])
        self.assertEqual(invites.extract_codes("barcode 123456"), [])

    def test_pick_mark_delete_stats(self):
        self.store.import_codes(["AAA111", "BBB222"])
        first = self.store.pick_unused()
        self.assertEqual(first["code"], "AAA111")
        rec = self.store.mark_used("aaa111", "accX")
        self.assertEqual(rec["status"], "used")
        self.assertEqual(rec["used_by_account_id"], "accX")
        self.assertTrue(rec["used_at"])
        self.assertEqual(self.store.pick_unused()["code"], "BBB222")
        self.store.mark_invalid("BBB222", "used_up")
        self.assertIsNone(self.store.pick_unused())
        self.assertEqual(self.store.list_invites("invalid")[0]["note"], "used_up")
        self.assertEqual(self.store.stats(), {"total": 2, "unused": 0, "used": 1, "invalid": 1})
        self.assertTrue(self.store.delete_code("AAA111"))
        self.assertFalse(self.store.delete_code("AAA111"))
        self.assertEqual(self.store.stats()["total"], 1)
        # persistence across instances
        self.assertEqual(invites.InviteStore(self.path).get("BBB222")["status"], "invalid")

    def test_permissions_0600(self):
        self.store.import_codes(["AAA111"])
        self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(self.path + ".lock").st_mode), 0o600)
        leftovers = [n for n in os.listdir(self.tmp.name) if n.endswith(".tmp")]
        self.assertEqual(leftovers, [])

    def test_corrupt_recovery(self):
        with open(self.path, "w") as f:
            f.write("{not json")
        self.assertEqual(self.store.list_invites(), [])
        quarantined = [n for n in os.listdir(self.tmp.name) if ".corrupt." in n]
        self.assertEqual(len(quarantined), 1)
        self.store.import_codes(["AAA111"])
        self.assertEqual(len(self.store.list_invites()), 1)
        with open(self.path, "w") as f:
            json.dump({"wrong": 1}, f)
        self.assertEqual(self.store.stats()["total"], 0)
        self.assertEqual(len([n for n in os.listdir(self.tmp.name) if ".corrupt." in n]), 2)


class FakePage:
    def __init__(self, responses, dom_text="", gate=False):
        self.responses = responses
        self.calls = []
        self.dom_text = dom_text
        self.gate = gate

    def js(self, expr, await_promise=False, timeout=None):
        if "fetch(" in expr:
            for key, val in self.responses.items():
                method, path = key.split(" ", 1)
                if json.dumps(path) in expr and f'\"method\": \"{method}\"' in expr:
                    self.calls.append(key)
                    status, payload = val
                    return json.dumps({"status": status, "text": json.dumps(payload) if payload is not None else ""})
            self.calls.append("unknown")
            return json.dumps({"status": 404, "text": ""})
        if "const parts" in expr:
            return self.dom_text
        if "gate:" in expr:
            return json.dumps({"gate": self.gate})
        return ""

    def send(self, *a, **k):
        return {}


def make_engine(page):
    import engine as eng
    e = eng.MuseEngine.__new__(eng.MuseEngine)
    import threading
    e._local = threading.local()
    e.cfg = type("C", (), {"data_dir": None})()
    e.page = page
    e._close_page = lambda: None
    e.ensure_page = lambda cookies, expires=None, account_id=None: page
    return e


ACC = {"id": "acc1", "cookies": {"hatch_sess": "x"}}


class EngineTests(unittest.TestCase):
    def test_scan_api(self):
        page = FakePage({"GET /api/hatch/invite": (200, {
            "invite_state": "ELIGIBLE", "code": "w3ague", "uses_remaining": 3,
            "max_uses": 3, "use_count": 0, "has_redeemed_invite_code": True})})
        res = make_engine(page).scan_account_invites(ACC)
        self.assertEqual(res["via"], "api")
        self.assertEqual(res["invites"][0]["code"], "W3AGUE")
        self.assertEqual(res["invites"][0]["status"], "unused")
        self.assertEqual(res["invites"][0]["source_account_id"], "acc1")
        self.assertTrue(res["has_redeemed_invite_code"])

    def test_scan_exhausted(self):
        page = FakePage({"GET /api/hatch/invite": (200, {
            "invite_state": "EXHAUSTED", "code": "ABC123", "uses_remaining": 0})})
        res = make_engine(page).scan_account_invites(ACC)
        self.assertEqual(res["invites"][0]["status"], "used")

    def test_scan_dom_fallback(self):
        page = FakePage({"GET /api/hatch/invite": (200, {"invite_state": "ELIGIBLE", "code": None})},
                        dom_text="Invite friends\nCode: QQ77ZZ")
        res = make_engine(page).scan_account_invites(ACC)
        self.assertEqual(res["via"], "dom")
        self.assertEqual([r["code"] for r in res["invites"]], ["QQ77ZZ"])

    def test_scan_unauthorized(self):
        page = FakePage({"GET /api/hatch/invite": (401, {})})
        res = make_engine(page).scan_account_invites(ACC)
        self.assertEqual(res["invites"], [])
        self.assertIn("未授权", res["error"])

    def redeem(self, redeem_resp, before=None):
        before = before or (200, {"has_redeemed_invite_code": False, "code": "OWN111"})
        page = FakePage({"GET /api/hatch/invite": before,
                         "POST /api/hatch/invite-code/redeem": redeem_resp})
        return make_engine(page).redeem_invite_code(ACC, "abc123"), page

    def test_redeem_success(self):
        res, page = self.redeem((200, {"success": True, "redemptionStatus": "redeemed"}))
        self.assertEqual(res["outcome"], "success")
        self.assertIn("POST /api/hatch/invite-code/redeem", page.calls)

    def test_redeem_invalid_used_up(self):
        res, _ = self.redeem((200, {"success": False, "reason": "invalid"}))
        self.assertEqual(res["outcome"], "invalid")
        res, _ = self.redeem((400, {"success": False, "reason": "used_up"}))
        self.assertEqual((res["outcome"], res["reason"]), ("invalid", "used_up"))

    def test_redeem_already_used_account_skips_post(self):
        res, page = self.redeem((200, {"success": True}),
                                before=(200, {"has_redeemed_invite_code": True}))
        self.assertEqual(res["outcome"], "already_redeemed")
        self.assertNotIn("POST /api/hatch/invite-code/redeem", page.calls)

    def test_redeem_own_code(self):
        page = FakePage({"GET /api/hatch/invite": (200, {"has_redeemed_invite_code": False, "code": "ABC123"})})
        res = make_engine(page).redeem_invite_code(ACC, "abc123")
        self.assertEqual(res["outcome"], "own_code")

    def test_redeem_errors(self):
        res, _ = self.redeem((500, None))
        self.assertEqual(res["outcome"], "retry")
        res, _ = self.redeem((429, {"success": False, "reason": "rate_limited"}))
        self.assertEqual(res["outcome"], "retry")
        res, _ = self.redeem((200, {"success": False, "reason": "already_redeemed"}))
        self.assertEqual(res["outcome"], "already_redeemed")
        res, _ = self.redeem((200, {"success": False, "reason": "window_expired"}))
        self.assertEqual(res["outcome"], "window_expired")
        e = make_engine(FakePage({}))
        self.assertEqual(e.redeem_invite_code(ACC, "!!")["outcome"], "invalid_format")

    def test_auto_redeem_hook(self):
        tmp = tempfile.TemporaryDirectory()
        pool = invites.InviteStore(os.path.join(tmp.name, "invites.json"))
        pool.import_codes(["ABC123"])
        page = FakePage({"GET /api/hatch/invite": (200, {"has_redeemed_invite_code": False}),
                         "POST /api/hatch/invite-code/redeem": (200, {"success": True})}, gate=True)
        e = make_engine(page)
        e.cfg = type("C", (), {"data_dir": tmp.name})()
        with patch.dict(os.environ, {"MUSE2API_AUTO_REDEEM_INVITE": "0"}):
            self.assertIsNone(e.maybe_auto_redeem_invite("acc1"))
        with patch.dict(os.environ, {"MUSE2API_AUTO_REDEEM_INVITE": "1"}), \
                patch.object(invites, "default_store", lambda cfg=None: pool):
            res = e.maybe_auto_redeem_invite("acc1")
            self.assertEqual(res["outcome"], "success")
            self.assertEqual(pool.get("ABC123")["status"], "used")
            self.assertEqual(pool.get("ABC123")["used_by_account_id"], "acc1")
            # only once per account
            self.assertIsNone(e.maybe_auto_redeem_invite("acc1"))
        tmp.cleanup()

    def test_auto_redeem_no_gate(self):
        page = FakePage({}, gate=False)
        e = make_engine(page)
        with patch.dict(os.environ, {"MUSE2API_AUTO_REDEEM_INVITE": "1"}):
            self.assertIsNone(e.maybe_auto_redeem_invite("acc1"))
        self.assertEqual(page.calls, [])


class _Resp:
    def __init__(self, status, body):
        self.status_code, self.body = status, body
        self.text = body.decode("utf-8", "replace")

    def json(self):
        return json.loads(self.body)


class Client:
    """Minimal ASGI client (stdlib only, no httpx), supporting JSON bodies and query strings."""

    def __init__(self, app):
        self.app = app

    def request(self, method, path, headers=None, json_body=None):
        import asyncio
        from urllib.parse import urlsplit
        parts = urlsplit(path)
        body = json.dumps(json_body).encode() if json_body is not None else b""
        hdr = dict(headers or {})
        hdr["content-length"] = str(len(body))
        if json_body is not None:
            hdr["content-type"] = "application/json"
        scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
                 "method": method, "scheme": "http", "path": parts.path,
                 "raw_path": parts.path.encode(), "query_string": parts.query.encode(),
                 "root_path": "", "headers": [(k.lower().encode(), v.encode()) for k, v in hdr.items()],
                 "server": ("test", 80), "client": ("test", 1)}
        messages = []
        sent = False

        async def receive():
            nonlocal sent
            if not sent:
                sent = True
                return {"type": "http.request", "body": body, "more_body": False}
            return {"type": "http.disconnect"}

        async def send(message):
            messages.append(message)

        async def run():
            await self.app(scope, receive, send)

        asyncio.run(run())
        status = next(m["status"] for m in messages if m["type"] == "http.response.start")
        return _Resp(status, b"".join(m.get("body", b"") for m in messages))

    def get(self, path, headers=None):
        return self.request("GET", path, headers)

    def post(self, path, headers=None, json=None):
        return self.request("POST", path, headers, json)

    def delete(self, path, headers=None):
        return self.request("DELETE", path, headers)


class AdminTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import app as appmod
        cls.appmod = appmod
        cls.client = Client(appmod.app)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.pool = invites.InviteStore(os.path.join(self.tmp.name, "invites.json"))
        self.p = patch.object(invites, "default_store", lambda cfg=None: self.pool)
        self.p.start()
        key = self.appmod.CFG.api_key
        self.headers = {"Authorization": "Bearer " + key} if key else {}

    def tearDown(self):
        self.p.stop()
        self.tmp.cleanup()

    def test_auth_required(self):
        if not self.appmod.CFG.api_key:
            self.skipTest("no api key configured")
        self.assertEqual(self.client.get("/admin/invites").status_code, 401)

    def test_list_import_delete(self):
        r = self.client.get("/admin/invites", headers=self.headers)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["stats"]["total"], 0)
        r = self.client.post("/admin/invites/import", headers=self.headers,
                             json={"text": "Code: W3AGUE\nabc123\nW3AGUE"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["added"], ["W3AGUE", "ABC123"])
        r = self.client.post("/admin/invites/import", headers=self.headers, json={"codes": ["abc123"]})
        self.assertEqual(r.json()["duplicate_count"], 1)
        r = self.client.post("/admin/invites/import", headers=self.headers, json={"text": "no codes here"})
        self.assertEqual(r.status_code, 400)
        r = self.client.get("/admin/invites?status=unused", headers=self.headers)
        self.assertEqual(len(r.json()["invites"]), 2)
        self.assertEqual(self.client.delete("/admin/invites/w3ague", headers=self.headers).status_code, 200)
        self.assertEqual(self.client.delete("/admin/invites/w3ague", headers=self.headers).status_code, 404)
        self.assertEqual(stat.S_IMODE(os.stat(self.pool.path).st_mode), 0o600)

    def test_scan_route(self):
        appmod = self.appmod
        accounts = [{"id": "acc1", "enabled": True, "cookies": {"hatch_sess": "x"}},
                    {"id": "acc2", "enabled": False, "cookies": {"hatch_sess": "y"}}]
        from contextlib import contextmanager

        @contextmanager
        def fake_op(aid):
            yield dict(next(a for a in accounts if a["id"] == aid))

        def fake_scan(acc):
            return {"account_id": acc["id"], "via": "api", "invite_state": "ELIGIBLE",
                    "has_redeemed_invite_code": True, "uses_remaining": 3,
                    "invites": [{"code": "SCN111", "status": "unused", "note": "muse_state=ELIGIBLE"}]}

        with patch.object(appmod.store, "get_account", lambda aid: next((a for a in accounts if a["id"] == aid), None)), \
                patch.object(appmod.store, "list_accounts", lambda: [{"id": a["id"], "enabled": a["enabled"]} for a in accounts]), \
                patch.object(appmod, "_account_operation", fake_op), \
                patch.object(appmod.engine, "start", lambda: None), \
                patch.object(appmod.engine, "scan_account_invites", fake_scan), \
                patch.object(appmod, "_sync_cookies", lambda aid: {}):
            r = self.client.post("/admin/invites/scan", headers=self.headers, json={})
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual([x["account_id"] for x in r.json()["results"]], ["acc1"])
            self.assertEqual(self.pool.get("SCN111")["source"], "scan")
            self.assertEqual(self.pool.get("SCN111")["source_account_id"], "acc1")
            r = self.client.post("/admin/invites/scan", headers=self.headers, json={"account_id": "nope"})
            self.assertEqual(r.status_code, 404)

    def test_redeem_route(self):
        appmod = self.appmod
        self.pool.import_codes(["AAA111", "BBB222"])
        from contextlib import contextmanager

        @contextmanager
        def fake_op(aid):
            yield {"id": aid, "cookies": {"hatch_sess": "x"}}

        outcomes = {"AAA111": {"outcome": "invalid", "reason": "used_up"},
                    "BBB222": {"outcome": "success", "reason": "redeemed"}}

        def fake_redeem(acc, code):
            return {"account_id": acc["id"], "code": code, **outcomes[code]}

        with patch.object(appmod.store, "get_account", lambda aid: {"id": aid} if aid == "acc9" else None), \
                patch.object(appmod, "_account_operation", fake_op), \
                patch.object(appmod.engine, "start", lambda: None), \
                patch.object(appmod.engine, "redeem_invite_code", fake_redeem), \
                patch.object(appmod, "_sync_cookies", lambda aid: {}):
            r = self.client.post("/admin/invites/redeem", headers=self.headers, json={"account_id": "acc9"})
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(r.json()["code"], "AAA111")
            self.assertTrue(r.json()["auto_picked"])
            self.assertEqual(self.pool.get("AAA111")["status"], "invalid")
            r = self.client.post("/admin/invites/redeem", headers=self.headers, json={"account_id": "acc9"})
            self.assertEqual(r.json()["code"], "BBB222")
            self.assertTrue(r.json()["ok"])
            self.assertEqual(self.pool.get("BBB222")["used_by_account_id"], "acc9")
            r = self.client.post("/admin/invites/redeem", headers=self.headers, json={"account_id": "acc9"})
            self.assertEqual(r.status_code, 400)
            r = self.client.post("/admin/invites/redeem", headers=self.headers,
                                 json={"account_id": "acc9", "code": "bbb222"})
            self.assertEqual(r.json()["code"], "BBB222")
            r = self.client.post("/admin/invites/redeem", headers=self.headers, json={"account_id": "missing"})
            self.assertEqual(r.status_code, 404)
            r = self.client.post("/admin/invites/redeem", headers=self.headers, json={})
            self.assertEqual(r.status_code, 400)

    def test_auth_enforced_on_all_invite_routes(self):
        key = "m2a_invite_auth_test_key"
        with patch.object(self.appmod.CFG, "api_key", key):
            bare = Client(self.appmod.app)
            self.assertEqual(bare.get("/admin/invites").status_code, 401)
            self.assertEqual(bare.post("/admin/invites/import", json={"text": "ABC123"}).status_code, 401)
            self.assertEqual(bare.post("/admin/invites/scan", json={}).status_code, 401)
            self.assertEqual(bare.post("/admin/invites/redeem", json={"account_id": "acc1"}).status_code, 401)
            self.assertEqual(bare.delete("/admin/invites/ABC123").status_code, 401)
            ok = {"Authorization": "Bearer " + key}
            self.assertEqual(bare.get("/admin/invites", headers=ok).status_code, 200)

    def test_admin_html_escapes_invite_fields(self):
        html = (ROOT / "admin.html").read_text(encoding="utf-8")
        self.assertIn("esc(r.code)", html)
        self.assertIn("esc(r.note || '')", html)
        self.assertIn("esc(r.source_account_id || '—')", html)
        self.assertIn("esc(r.used_by_account_id || '—')", html)
        self.assertNotIn("+ r.code +", html)
        self.assertNotIn("+ r.note +", html)


class HardeningStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "invites.json")
        self.store = invites.InviteStore(self.path)

    def tearDown(self):
        self.tmp.cleanup()

    def test_multi_use_code_stays_unused_until_exhausted(self):
        self.store.import_codes(["TRI111"], usage={"TRI111": {"max_uses": 3, "uses_remaining": 3, "use_count": 0}})
        rec = self.store.record_redemption("TRI111", "accA")
        self.assertEqual(rec["status"], "unused")
        self.assertEqual(rec["uses_remaining"], 2)
        self.assertEqual(self.store.pick_unused()["code"], "TRI111")
        self.store.record_redemption("TRI111", "accB")
        rec = self.store.record_redemption("TRI111", "accC")
        self.assertEqual(rec["status"], "used")
        self.assertEqual(rec["uses_remaining"], 0)
        self.assertIsNone(self.store.pick_unused())

    def test_scan_usage_refreshes_remaining(self):
        self.store.import_codes(["TRI111"])
        self.store.mark_used("TRI111", "accA")
        self.assertEqual(self.store.get("TRI111")["status"], "used")
        self.store.import_codes(["TRI111"], source="scan", source_account_id="owner1",
                                usage={"TRI111": {"max_uses": 3, "uses_remaining": 2, "use_count": 1}})
        rec = self.store.get("TRI111")
        self.assertEqual(rec["status"], "unused")
        self.assertEqual(rec["uses_remaining"], 2)

    def test_claim_is_exclusive_and_skips_own_code(self):
        self.store.import_codes(["OWN111"], source="scan", source_account_id="acc1")
        self.store.import_codes(["OTH222"], source="scan", source_account_id="acc2")
        self.assertEqual(self.store.pick_unused("acc1")["code"], "OTH222")
        first = self.store.claim_unused("acc9")
        second = self.store.claim_unused("acc8")
        self.assertEqual({first["code"], second["code"]}, {"OWN111", "OTH222"})
        self.assertIsNone(self.store.claim_unused("acc7"))
        self.store.release_claim(first["code"])
        self.assertEqual(self.store.claim_code(first["code"], "acc7")["code"], first["code"])
        self.assertIsNone(self.store.claim_code(first["code"], "acc6"))

    def test_concurrent_claims_do_not_double_issue(self):
        self.store.import_codes(["AAA111"])
        got = []

        def worker(aid):
            rec = invites.InviteStore(self.path).claim_unused(aid)
            if rec:
                got.append(rec["code"])

        threads = [__import__("threading").Thread(target=worker, args=(f"acc{i}",)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(got, ["AAA111"])

    def test_unreadable_store_is_not_overwritten(self):
        self.store.import_codes(["AAA111"])
        if os.geteuid() == 0:
            self.skipTest("root can read mode 000 files")
        os.chmod(self.path, 0)
        try:
            with self.assertRaises(OSError):
                self.store.list_invites()
            self.assertTrue(os.path.exists(self.path))
            self.assertEqual([n for n in os.listdir(self.tmp.name) if ".corrupt." in n], [])
        finally:
            os.chmod(self.path, 0o600)
        self.assertEqual(self.store.get("AAA111")["code"], "AAA111")

    def test_extract_caps_and_normalizes_whitespace(self):
        self.assertEqual(invites.extract_codes("  w3ague  "), ["W3AGUE"])
        huge = "ABC123\n" + ("x" * (invites.MAX_EXTRACT_CHARS + 50))
        self.assertEqual(invites.extract_codes(huge), ["ABC123"])


class HardeningEngineTests(unittest.TestCase):
    def test_scan_string_zero_remaining_is_exhausted(self):
        page = FakePage({"GET /api/hatch/invite": (200, {
            "invite_state": "ELIGIBLE", "code": "ABC123", "uses_remaining": "0",
            "max_uses": "3", "use_count": "3"})})
        res = make_engine(page).scan_account_invites(ACC)
        self.assertEqual(res["invites"][0]["status"], "used")
        self.assertEqual(res["invites"][0]["uses_remaining"], 0)

    def test_scan_unauthorized_skips_dom_fallback(self):
        page = FakePage({"GET /api/hatch/invite": (401, {})},
                        dom_text="Invite friends\nCode: QQ77ZZ")
        res = make_engine(page).scan_account_invites(ACC)
        self.assertEqual(res["invites"], [])
        self.assertIn("未授权", res["error"])

    def test_auto_redeem_skips_own_code_and_does_not_invalidate_it(self):
        tmp = tempfile.TemporaryDirectory()
        pool = invites.InviteStore(os.path.join(tmp.name, "invites.json"))
        pool.import_codes(["OWN111"], source="scan", source_account_id="acc1")
        page = FakePage({"GET /api/hatch/invite": (200, {"has_redeemed_invite_code": False, "code": "OWN111"}),
                         "POST /api/hatch/invite-code/redeem": (200, {"success": False, "reason": "invalid"})},
                        gate=True)
        e = make_engine(page)
        e.cfg = type("C", (), {"data_dir": tmp.name})()
        with patch.dict(os.environ, {"MUSE2API_AUTO_REDEEM_INVITE": "1"}), \
                patch.object(invites, "default_store", lambda cfg=None: pool):
            res = e.maybe_auto_redeem_invite("acc1")
            self.assertEqual(res["outcome"], "no_code")
            self.assertEqual(pool.get("OWN111")["status"], "unused")
            self.assertNotIn("POST /api/hatch/invite-code/redeem", page.calls)
        tmp.cleanup()

    def test_auto_redeem_no_code_can_retry_after_import(self):
        tmp = tempfile.TemporaryDirectory()
        pool = invites.InviteStore(os.path.join(tmp.name, "invites.json"))
        page = FakePage({"GET /api/hatch/invite": (200, {"has_redeemed_invite_code": False}),
                         "POST /api/hatch/invite-code/redeem": (200, {"success": True})}, gate=True)
        e = make_engine(page)
        e.cfg = type("C", (), {"data_dir": tmp.name})()
        with patch.dict(os.environ, {"MUSE2API_AUTO_REDEEM_INVITE": "1"}), \
                patch.object(invites, "default_store", lambda cfg=None: pool):
            self.assertEqual(e.maybe_auto_redeem_invite("acc1")["outcome"], "no_code")
            pool.import_codes(["ABC123"])
            res = e.maybe_auto_redeem_invite("acc1")
            self.assertEqual(res["outcome"], "success")
            self.assertEqual(pool.get("ABC123")["status"], "used")
        tmp.cleanup()

    def test_dom_redeem_does_not_fill_unrelated_single_input(self):
        class Page:
            def __init__(self):
                self.fill_js = ""
            def js(self, expr, await_promise=False, timeout=None):
                if "invitation code|invite code" in expr and "inputs.find" in expr:
                    self.fill_js = expr
                    return False
                return ""
            def send(self, *a, **k):
                return {}
        page = Page()
        res = make_engine(page)._redeem_invite_via_dom("ABC123")
        self.assertEqual(res["reason"], "no_input")
        self.assertNotIn("inputs.length === 1", page.fill_js)

    def test_ensure_page_auto_redeem_requires_success(self):
        src = (ROOT / "engine.py").read_text(encoding="utf-8")
        self.assertIn('auto.get("outcome") == "success"', src)
        self.assertNotIn("self.maybe_auto_redeem_invite(account_id) \\\n                and self._wait_ws_ready", src)


class HardeningAdminTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import app as appmod
        cls.appmod = appmod
        cls.client = Client(appmod.app)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.pool = invites.InviteStore(os.path.join(self.tmp.name, "invites.json"))
        self.p = patch.object(invites, "default_store", lambda cfg=None: self.pool)
        self.p.start()
        key = self.appmod.CFG.api_key
        self.headers = {"Authorization": "Bearer " + key} if key else {}

    def tearDown(self):
        self.p.stop()
        self.tmp.cleanup()

    def test_multi_use_redeem_keeps_code_available(self):
        self.pool.import_codes(["TRI111"], usage={"TRI111": {"max_uses": 3, "uses_remaining": 3, "use_count": 0}})
        from contextlib import contextmanager

        @contextmanager
        def fake_op(aid):
            yield {"id": aid, "cookies": {"hatch_sess": "x"}}

        def fake_redeem(acc, code):
            return {"account_id": acc["id"], "code": code, "outcome": "success", "reason": "redeemed"}

        with patch.object(self.appmod.store, "get_account", lambda aid: {"id": aid} if aid == "acc9" else None), \
                patch.object(self.appmod, "_account_operation", fake_op), \
                patch.object(self.appmod.engine, "start", lambda: None), \
                patch.object(self.appmod.engine, "redeem_invite_code", fake_redeem), \
                patch.object(self.appmod, "_sync_cookies", lambda aid: {}):
            r = self.client.post("/admin/invites/redeem", headers=self.headers,
                                 json={"account_id": "acc9", "code": "TRI111"})
            self.assertEqual(r.status_code, 200, r.text)
            self.assertTrue(r.json()["ok"])
            rec = self.pool.get("TRI111")
            self.assertEqual(rec["status"], "unused")
            self.assertEqual(rec["uses_remaining"], 2)

    def test_redeem_retry_releases_claim(self):
        self.pool.import_codes(["AAA111"])
        from contextlib import contextmanager

        @contextmanager
        def fake_op(aid):
            yield {"id": aid, "cookies": {"hatch_sess": "x"}}

        def fake_redeem(acc, code):
            return {"account_id": acc["id"], "code": code, "outcome": "retry", "reason": "rate_limited"}

        with patch.object(self.appmod.store, "get_account", lambda aid: {"id": aid} if aid == "acc9" else None), \
                patch.object(self.appmod, "_account_operation", fake_op), \
                patch.object(self.appmod.engine, "start", lambda: None), \
                patch.object(self.appmod.engine, "redeem_invite_code", fake_redeem), \
                patch.object(self.appmod, "_sync_cookies", lambda aid: {}):
            r = self.client.post("/admin/invites/redeem", headers=self.headers, json={"account_id": "acc9"})
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(self.pool.get("AAA111")["status"], "unused")
            self.assertIsNone(self.pool.get("AAA111").get("claimed_by"))
            self.assertEqual(self.pool.pick_unused()["code"], "AAA111")


if __name__ == "__main__":
    unittest.main(verbosity=2)
