"""Proxy traffic saver: CDP resource blocking, relay byte accounting, /admin/traffic.

Everything runs offline against local mock servers. No request leaves the box.

Run: PYTHONPATH=. python tests/test_traffic_saver.py
"""
import asyncio
import base64
import fnmatch
import json
import logging
import os
from pathlib import Path
import socket
import sys
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import engine  # noqa: E402
import proxy  # noqa: E402
from proxy import HTTPProxyRelay  # noqa: E402


def chrome_pattern_match(pattern: str, url: str) -> bool:
    """Approximate Chromium URLPattern matching used by Network.setBlockedURLs ('*' wildcard)."""
    return fnmatch.fnmatchcase(url, pattern)


class FakePage:
    def __init__(self, fail=False):
        self.calls = []
        self.fail = fail

    def send(self, method, params=None, timeout=None):
        self.calls.append((method, params))
        if self.fail:
            raise RuntimeError("method not supported")
        return {"result": {}}


class BlockingTests(unittest.TestCase):
    def setUp(self):
        self.env = patch.dict(os.environ, {}, clear=False)
        self.env.start()
        os.environ.pop("MUSE2API_BLOCK_ASSETS", None)
        os.environ.pop("MUSE2API_BLOCK_EXTRA_URLS", None)

    def tearDown(self):
        self.env.stop()

    def blocked(self, page):
        return [p for m, p in page.calls if m == "Network.setBlockedURLs"]

    def test_default_on_blocks_fonts_analytics_fbcdn_promo_video(self):
        page = FakePage()
        self.assertTrue(engine._apply_traffic_saver(page))
        calls = self.blocked(page)
        self.assertEqual(len(calls), 1)
        urls = calls[0]["urls"]
        for pat in ("*.woff2", "*.ttf", "*google-analytics.com*", "*sentry.io*",
                    "*fbcdn.net/*.mp4*", "*fbcdn.net/*.webm*"):
            self.assertIn(pat, urls)

    def test_disabled(self):
        for value in ("0", "false", "off", "no"):
            os.environ["MUSE2API_BLOCK_ASSETS"] = value
            page = FakePage()
            self.assertFalse(engine._apply_traffic_saver(page))
            self.assertEqual(self.blocked(page), [])

    def test_enabled_explicitly(self):
        os.environ["MUSE2API_BLOCK_ASSETS"] = "1"
        page = FakePage()
        self.assertTrue(engine._apply_traffic_saver(page))

    def test_extra_urls(self):
        os.environ["MUSE2API_BLOCK_EXTRA_URLS"] = " *example-cdn.com/*.png* , ,*ads.example.org*"
        urls = engine.traffic_saver_patterns()
        self.assertIn("*example-cdn.com/*.png*", urls)
        self.assertIn("*ads.example.org*", urls)

    def test_extra_urls_cannot_break_core_or_captcha(self):
        os.environ["MUSE2API_BLOCK_EXTRA_URLS"] = (
            "*muse.ai/*,*,*blob:*,*challenges.cloudflare.com/*,*captcha*,*turnstile*")
        urls = engine.traffic_saver_patterns()
        for bad in ("*muse.ai/*", "*", "*blob:*", "*challenges.cloudflare.com/*", "*captcha*", "*turnstile*"):
            self.assertNotIn(bad, urls)

    def test_fail_open_on_old_chrome(self):
        page = FakePage(fail=True)
        self.assertFalse(engine._apply_traffic_saver(page))

    def test_never_blocks_core_captcha_or_generated_media(self):
        os.environ["MUSE2API_BLOCK_EXTRA_URLS"] = ""
        urls = engine.traffic_saver_patterns()
        must_pass = [
            "https://muse.ai/thread/new",
            "https://muse.ai/_next/static/immutable/chunks/41p8scr975gm2.js",
            "https://muse.ai/_next/static/css/app.css",
            "https://muse.ai/api/session",
            "https://muse.ai/api/hatch/vm/wake",
            "https://muse.ai/videos/generated/result.mp4",
            "https://muse.ai/images/generated/result.png",
            "blob:https://muse.ai/6f1c2d3e-0000-1111-2222-333344445555",
            "https://s.metaaiusercontent.com/generated/video.mp4",
            "https://scontent.xx.fbcdn.net/generated/image.jpg",
            "https://challenges.cloudflare.com/turnstile/v0/api.js",
            "https://challenges.cloudflare.com/cdn-cgi/challenge-platform/x.png",
            "https://www.google.com/recaptcha/api2/anchor",
            "https://www.gstatic.com/recaptcha/releases/x/recaptcha__en.js",
            "https://newassets.hcaptcha.com/captcha/v1/static/hcaptcha.html",
            "https://client-api.arkoselabs.com/v2/api.js",
        ]
        for url in must_pass:
            hits = [p for p in urls if chrome_pattern_match(p, url)]
            self.assertEqual(hits, [], f"{url} blocked by {hits}")

    def test_blocks_expected_junk(self):
        urls = engine.traffic_saver_patterns()
        junk = [
            "https://muse.ai/_next/static/immutable/media/OptimisticAI_VF_Optimized-s.p.1qcbydubu9isy.woff2",
            "https://www.google-analytics.com/g/collect?v=2",
            "https://www.googletagmanager.com/gtm.js?id=GTM-X",
            "https://o123.ingest.sentry.io/api/1/envelope/",
            "https://scontent-nrt1-1.xx.fbcdn.net/o1/v/t2/f2/m69/gift.mp4?_nc_cat=1",
            "https://video.xx.fbcdn.net/v/intro.webm",
        ]
        for url in junk:
            self.assertTrue(any(chrome_pattern_match(p, url) for p in urls), url)

    def test_open_page_applies_blocking_after_network_enable(self):
        src = (ROOT / "engine.py").read_text(encoding="utf-8")
        i = src.index('page.send("Network.enable")\n            _apply_traffic_saver(page')
        self.assertGreater(i, 0)
        # muse2api navigates to /thread/new, never the marketing homepage.
        self.assertNotIn('Page.navigate", {"url": "https://muse.ai/"}', src)


# ---------------- local mock upstream proxy ----------------
SECRET_USER = "acct-user"
SECRET_PASS = "s3cr3t-proxy-pass"
SECRET_QUERY = "sig=TOPSECRETQUERY"


class MockUpstreamProxy(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def _auth_ok(self):
        token = "Basic " + base64.b64encode(f"{SECRET_USER}:{SECRET_PASS}".encode()).decode()
        if self.headers.get("Proxy-Authorization") != token:
            self.send_response(407)
            self.send_header("Content-Length", "0")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            return False
        return True

    def do_GET(self):
        if not self._auth_ok():
            return
        body = self.server.http_body
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)
        self.close_connection = True

    def do_CONNECT(self):
        if not self._auth_ok():
            return
        self.send_response(200, "Connection Established")
        self.end_headers()
        self.wfile.flush()
        data = self.rfile.read(len(self.server.tunnel_request))
        self.server.tunnel_seen.append(data)
        self.wfile.write(self.server.tunnel_response)
        self.wfile.flush()
        self.close_connection = True


class MockProxy:
    def __init__(self):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), MockUpstreamProxy)
        self.server.daemon_threads = True
        self.server.handle_error = lambda *a: None
        self.server.http_body = b"H" * 5000
        self.server.tunnel_request = b"CLIENTHELLO-1234"
        self.server.tunnel_response = b"S" * 20000
        self.server.tunnel_seen = []
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.config = {"server": f"http://127.0.0.1:{self.server.server_port}",
                       "username": SECRET_USER, "password": SECRET_PASS}

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(2)


def relay_port(relay):
    return int(relay.url.rsplit(":", 1)[1])


def read_until_close(sock):
    out = bytearray()
    while True:
        chunk = sock.recv(65536)
        if not chunk:
            return bytes(out)
        out.extend(chunk)


class RelayAccountingTests(unittest.TestCase):
    def setUp(self):
        proxy.reset_traffic_stats()
        self.mock = MockProxy()

    def tearDown(self):
        self.mock.close()

    def test_http_and_connect_counted_per_host(self):
        relay = HTTPProxyRelay(self.mock.config)
        try:
            req = (f"GET http://media.example/video.mp4?{SECRET_QUERY} HTTP/1.1\r\n"
                   "Host: media.example\r\n\r\n").encode()
            with socket.create_connection(("127.0.0.1", relay_port(relay)), timeout=5) as s:
                s.sendall(req)
                resp = read_until_close(s)
            self.assertIn(b"200", resp.split(b"\r\n", 1)[0])
            self.assertTrue(resp.endswith(self.mock.server.http_body))

            with socket.create_connection(("127.0.0.1", relay_port(relay)), timeout=5) as s:
                s.sendall(b"CONNECT muse.ai:443 HTTP/1.1\r\nHost: muse.ai:443\r\n\r\n")
                head = bytearray()
                while not head.endswith(b"\r\n\r\n"):
                    head.extend(s.recv(1))
                self.assertIn(b"200", bytes(head))
                s.sendall(self.mock.server.tunnel_request)
                tunnel = read_until_close(s)
            self.assertEqual(tunnel, self.mock.server.tunnel_response)
            time.sleep(0.1)

            stats = relay.traffic_stats()
            by_host = {h["host"]: h for h in stats["top_hosts"]}
            self.assertEqual(set(by_host), {"media.example", "muse.ai"})
            self.assertEqual(by_host["media.example"]["requests"], 1)
            self.assertEqual(by_host["muse.ai"]["requests"], 1)
            # Outbound: forwarded request headers (incl. injected Proxy-Authorization) .
            self.assertGreaterEqual(by_host["media.example"]["bytes_out"], len(req))
            self.assertEqual(by_host["media.example"]["bytes_in"], len(resp))
            connect_req = b"CONNECT muse.ai:443 HTTP/1.1\r\nHost: muse.ai:443\r\n\r\n"
            self.assertGreaterEqual(by_host["muse.ai"]["bytes_out"],
                                    len(connect_req) + len(self.mock.server.tunnel_request))
            self.assertEqual(by_host["muse.ai"]["bytes_in"], len(bytes(head)) + len(tunnel))
            self.assertEqual(stats["requests"], 2)
            self.assertEqual(stats["total_bytes"], stats["bytes_in"] + stats["bytes_out"])
            self.assertEqual(stats["top_hosts"][0]["host"], "muse.ai")

            blob = json.dumps(stats) + json.dumps(proxy.aggregate_traffic_stats())
            for secret in (SECRET_PASS, SECRET_USER, SECRET_QUERY, "video.mp4", "Basic "):
                self.assertNotIn(secret, blob)
        finally:
            relay.close()

        agg = proxy.aggregate_traffic_stats()
        self.assertEqual(agg["requests"], 2)
        self.assertEqual(agg["relays_closed"], 1)

    def test_close_logs_summary_without_credentials(self):
        relay = HTTPProxyRelay(self.mock.config)
        with socket.create_connection(("127.0.0.1", relay_port(relay)), timeout=5) as s:
            s.sendall(f"GET http://cdn.example/a?{SECRET_QUERY} HTTP/1.1\r\nHost: cdn.example\r\n\r\n".encode())
            read_until_close(s)
        time.sleep(0.1)
        with self.assertLogs("muse2api", level="INFO") as cm:
            relay.close()
        text = "\n".join(cm.output)
        self.assertIn("代理流量统计", text)
        self.assertIn("cdn.example", text)
        for secret in (SECRET_PASS, SECRET_USER, SECRET_QUERY):
            self.assertNotIn(secret, text)
        relay.close()  # idempotent, no second summary

    def test_target_host_parsing(self):
        self.assertEqual(proxy.target_host(b"CONNECT", b"Muse.AI:443"), "muse.ai")
        self.assertEqual(proxy.target_host(b"CONNECT", b"[::1]:443"), "::1")
        self.assertEqual(proxy.target_host(b"GET", b"http://user:pw@cdn.example/x?y=1"), "cdn.example")
        self.assertEqual(proxy.target_host(b"GET", b"http:///bad"), "unknown")


class _Resp:
    def __init__(self, status, body):
        self.status_code = status
        self.body = body

    def json(self):
        return json.loads(self.body or b"{}")


class Client:
    def __init__(self, app):
        self.app = app

    def get(self, path, headers=None):
        raw_headers = [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
        messages = []
        sent = False

        async def receive():
            nonlocal sent
            if not sent:
                sent = True
                return {"type": "http.request", "body": b"", "more_body": False}
            return {"type": "http.disconnect"}

        async def send(message):
            messages.append(message)

        async def run():
            await self.app({"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
                            "method": "GET", "scheme": "http", "path": path, "raw_path": path.encode(),
                            "query_string": b"", "headers": raw_headers, "client": ("127.0.0.1", 1),
                            "server": ("127.0.0.1", 80)}, receive, send)

        asyncio.run(run())
        status = next(m["status"] for m in messages if m["type"] == "http.response.start")
        return _Resp(status, b"".join(m.get("body", b"") for m in messages))


class AdminTrafficTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import app as appmod
        cls.appmod = appmod
        cls.client = Client(appmod.app)

    def test_auth_enforced(self):
        key = self.appmod.CFG.api_key
        if not key:
            self.skipTest("no api key configured")
        self.assertEqual(self.client.get("/admin/traffic").status_code, 401)
        self.assertEqual(self.client.get("/admin/traffic", headers={"x-api-key": "wrong"}).status_code, 401)
        r = self.client.get("/admin/traffic", headers={"Authorization": "Bearer " + key})
        self.assertEqual(r.status_code, 200)
        data = r.json()
        for k in ("total_bytes", "bytes_in", "bytes_out", "requests", "top_hosts", "block_assets"):
            self.assertIn(k, data)
        self.assertNotIn(key, r.body.decode())


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    unittest.main(verbosity=2)
