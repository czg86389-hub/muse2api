"""Regression tests for reset_thread() async navigation race and _send() textarea wait."""
import json
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import engine as engine_mod  # noqa: E402


class _FakePage:
    def __init__(self, js_handler):
        self._js_handler = js_handler
        self.sent = []
        self.js_calls = []

    def js(self, expr):
        self.js_calls.append(expr)
        return self._js_handler(expr)

    def send(self, method, params=None):
        self.sent.append((method, params or {}))
        return {}


class TestResetThreadAndSendWait(unittest.TestCase):
    def _make_engine(self, page):
        eng = object.__new__(engine_mod.MuseEngine)
        eng.page = page
        return eng

    def test_reset_thread_ignores_stale_old_document_until_new_page_mounts(self):
        """Page.navigate is async; reset_thread must not exit early on the pre-navigation DOM."""
        poll_states = iter(["old-doc", "old-doc", "loading", "no-ta", "ready"])
        seen_tokens = []

        def handle_js(expr):
            if "var scope = document.querySelector" in expr:
                return True  # needs_nav
            if "window.__m2a_reset_nav_token ===" in expr:
                return next(poll_states)
            if "window.__m2a_reset_nav_token = " in expr:
                seen_tokens.append(expr)
                return True
            raise AssertionError(f"Unexpected js: {expr[:80]}")

        page = _FakePage(handle_js)
        eng = self._make_engine(page)
        ws_waits = []
        eng._wait_ws_ready = lambda p, timeout=15.0: ws_waits.append((p, timeout)) or True

        orig_sleep = engine_mod.time.sleep
        try:
            engine_mod.time.sleep = lambda _: None
            eng.reset_thread(for_chat=False)
        finally:
            engine_mod.time.sleep = orig_sleep

        self.assertEqual(len(seen_tokens), 1, "should stamp old document before Page.navigate")
        self.assertEqual(page.sent, [("Page.navigate", {"url": "https://muse.ai/thread/new"})])
        self.assertEqual(len(ws_waits), 1, "should wait for WS ready after new document finishes loading")
        # Ensure all 5 states were consumed (did not break early on 'old-doc')
        with self.assertRaises(StopIteration):
            next(poll_states)

    def test_reset_thread_recovers_if_old_document_never_unloads(self):
        """If navigation stays on the same document beyond grace period, clear token and finish cleanly."""
        clock = [0.0]
        cleared = []

        def handle_js(expr):
            if "var scope = document.querySelector" in expr:
                return True
            if "delete window.__m2a_reset_nav_token" in expr:
                cleared.append(True)
                return True
            if "window.__m2a_reset_nav_token ===" in expr:
                return "ready" if cleared else "old-doc"
            if "window.__m2a_reset_nav_token = " in expr:
                return True
            raise AssertionError(f"Unexpected js: {expr[:80]}")

        page = _FakePage(handle_js)
        eng = self._make_engine(page)
        eng._RESET_NAV_OLD_DOC_GRACE = 0.5
        eng._RESET_NAV_WAIT = 5.0
        eng._wait_ws_ready = lambda p, timeout=15.0: True

        orig_time, orig_sleep = engine_mod.time.time, engine_mod.time.sleep
        try:
            engine_mod.time.time = lambda: clock[0]
            engine_mod.time.sleep = lambda dt: clock.__setitem__(0, clock[0] + dt)
            eng.reset_thread(for_chat=False)
        finally:
            engine_mod.time.time = orig_time
            engine_mod.time.sleep = orig_sleep

        self.assertTrue(cleared, "should clear stale token after grace period")
        self.assertLess(clock[0], 2.0, "should not wait full timeout after clearing stale token")

    def test_reset_thread_no_nav_waits_when_textarea_temporarily_missing(self):
        """Even when needs_nav is False (e.g. dialog close rerender), wait if textarea vanished."""
        def handle_js(expr):
            if "var scope = document.querySelector" in expr:
                return False
            if expr == "!!document.querySelector('textarea')":
                return False
            raise AssertionError(f"Unexpected js: {expr[:80]}")

        page = _FakePage(handle_js)
        eng = self._make_engine(page)
        ws_calls = []
        eng._wait_ws_ready = lambda p, timeout=10.0: ws_calls.append(timeout) or True

        eng.reset_thread(for_chat=False)
        self.assertEqual(page.sent, [])
        self.assertEqual(ws_calls, [10.0])

    def test_send_waits_for_delayed_textarea_mount(self):
        """_send() should poll briefly for a visible textarea instead of failing immediately."""
        rect_answers = iter([None, None, json.dumps({"x": 676, "y": 2268})])

        def handle_js(expr):
            if "getBoundingClientRect" in expr and "scrollIntoView" in expr:
                return next(rect_answers)
            if "HTMLTextAreaElement.prototype" in expr:
                return 11
            raise AssertionError(f"Unexpected js: {expr[:80]}")

        page = _FakePage(handle_js)
        eng = self._make_engine(page)
        eng._SEND_TEXTAREA_WAIT = 3.0
        eng._SEND_TEXTAREA_POLL = 0.01
        eng._click_send = lambda: "clicked"

        orig_sleep = engine_mod.time.sleep
        try:
            engine_mod.time.sleep = lambda _: None
            result = eng._send("hello world")
        finally:
            engine_mod.time.sleep = orig_sleep

        self.assertEqual(result, "clicked")
        click_events = [m for m, _ in page.sent if m == "Input.dispatchMouseEvent"]
        self.assertEqual(len(click_events), 2)

    def test_send_raises_original_error_when_textarea_never_appears(self):
        """When no visible textarea appears within the wait budget, keep the exact error message."""
        clock = [0.0]

        def handle_js(expr):
            if "getBoundingClientRect" in expr:
                return None
            raise AssertionError(f"Unexpected js: {expr[:80]}")

        page = _FakePage(handle_js)
        eng = self._make_engine(page)
        eng._SEND_TEXTAREA_WAIT = 1.0
        eng._SEND_TEXTAREA_POLL = 0.25

        orig_time, orig_sleep = engine_mod.time.time, engine_mod.time.sleep
        try:
            engine_mod.time.time = lambda: clock[0]
            engine_mod.time.sleep = lambda dt: clock.__setitem__(0, clock[0] + dt)
            with self.assertRaises(engine_mod.MuseGenerationError) as ctx:
                eng._send("hello")
        finally:
            engine_mod.time.time = orig_time
            engine_mod.time.sleep = orig_sleep

        self.assertIn("找不到聊天输入框", str(ctx.exception))
        self.assertGreaterEqual(clock[0], 1.0)


if __name__ == "__main__":
    unittest.main()
