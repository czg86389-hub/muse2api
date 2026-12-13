"""Offline unit tests for multimodal (image input) chat support — no live account.

Run: python tests/test_chat_vision.py   (or: pytest tests/test_chat_vision.py)
"""
import asyncio
import base64
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
HOME = tempfile.TemporaryDirectory(prefix="muse-chat-vision-test-")
os.environ.update(MUSE2API_HOME=HOME.name, MUSE2API_PROFILE_ROOT=HOME.name,
                  MUSE2API_KEY="vision-test-key", MUSE2API_AUTO_UPDATE="0")
import app  # noqa: E402
import engine as engine_module  # noqa: E402

PNG = base64.b64encode(b"\x89PNG\r\n\x1a\nfixture").decode()
DATA_URL = "data:image/png;base64," + PNG
HTTP_URL = "https://example.com/cat.png"


def parse_sse(raw: bytes) -> list[dict]:
    events = []
    for block in raw.decode("utf-8").strip().split("\n\n"):
        data = [line[6:] for line in block.splitlines() if line.startswith("data: ")]
        if len(data) == 1 and data[0] == "[DONE]":
            continue
        if data:
            events.append(json.loads("\n".join(data)))
    return events


async def asgi_post(path: str, payload: dict, headers: dict[str, str] | None = None):
    """POST through the real ASGI app so auth, validation and SSE serialization all run."""
    body = json.dumps(payload).encode("utf-8")
    req_headers = [(b"content-type", b"application/json"),
                   (b"content-length", str(len(body)).encode("ascii"))]
    for k, v in (headers or {}).items():
        req_headers.append((k.lower().encode("ascii"), v.encode("utf-8")))
    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
             "method": "POST", "scheme": "http", "path": path,
             "raw_path": path.encode("ascii"), "query_string": b"", "root_path": "",
             "client": ("127.0.0.1", 1), "server": ("127.0.0.1", 18610),
             "headers": req_headers}
    sent, out = [False], {"status": 0, "headers": {}, "body": b""}
    done = asyncio.Event()

    async def receive():
        if sent[0]:
            await done.wait()
            return {"type": "http.disconnect"}
        sent[0] = True
        return {"type": "http.request", "body": body, "more_body": False}

    async def send(msg):
        if msg["type"] == "http.response.start":
            out["status"] = msg["status"]
            out["headers"] = {k.decode().lower(): v.decode() for k, v in msg["headers"]}
        elif msg["type"] == "http.response.body":
            out["body"] += msg.get("body", b"")
            if not msg.get("more_body", False):
                done.set()

    await app.app(scope, receive, send)
    return out


def message(role: str, content):
    return app.ChatMessage(role=role, content=content)


class ChatImageExtractionTests(unittest.TestCase):
    def test_chat_image_url_dict_and_string_forms(self):
        messages = [
            message("system", "be brief"),
            message("user", [{"type": "text", "text": "what is this?"},
                             {"type": "image_url", "image_url": {"url": DATA_URL,
                                                                 "detail": "high"}}]),
            message("assistant", "a red square"),
            message("user", [{"type": "image_url", "image_url": HTTP_URL},
                             {"type": "text", "text": "and this one?"}]),
        ]
        self.assertEqual(app.chat_images(messages), [DATA_URL, HTTP_URL])

    def test_responses_input_image_forms(self):
        req = app.ResponsesRequest(input=[
            {"role": "user", "content": [
                {"type": "input_text", "text": "read it"},
                {"type": "input_image", "image_url": DATA_URL}]},
            {"type": "input_image", "image_url": {"url": HTTP_URL}},
        ])
        messages = app._responses_messages(req)
        self.assertEqual(app.chat_images(messages), [DATA_URL, HTTP_URL])
        # Placeholders keep the text history coherent for images not re-sent.
        self.assertIn("[图片]", app._content_text(messages[0].content))

    def test_ignores_non_user_and_malformed_items(self):
        messages = [
            message("assistant", [{"type": "image_url", "image_url": {"url": DATA_URL}}]),
            message("system", [{"type": "image_url", "image_url": {"url": DATA_URL}}]),
            message("user", "plain text"),
            message("user", [{"type": "image_url", "image_url": {"url": "   "}},
                             {"type": "image_url"},
                             {"type": "image_url", "image_url": 42},
                             "not an object",
                             {"type": "text", "text": "kept"}]),
        ]
        self.assertEqual(app.chat_images(messages), [])

    def test_duplicates_are_dropped_across_turns(self):
        messages = [
            message("user", [{"type": "text", "text": "first"},
                             {"type": "image_url", "image_url": {"url": DATA_URL}}]),
            message("assistant", "ok"),
            message("user", [{"type": "text", "text": "again?"},
                             {"type": "image_url", "image_url": {"url": DATA_URL}},
                             {"type": "image_url", "image_url": {"url": HTTP_URL}}]),
        ]
        self.assertEqual(app.chat_images(messages), [DATA_URL, HTTP_URL])

    def test_over_limit_keeps_the_newest_images(self):
        refs = ["data:image/png;base64," + base64.b64encode(f"img{i}".encode()).decode()
                for i in range(app.MAX_REFERENCE_IMAGES + 3)]
        messages = [message("user", [{"type": "image_url", "image_url": {"url": ref}}
                                     for ref in refs])]
        self.assertEqual(app.chat_images(messages), refs[-app.MAX_REFERENCE_IMAGES:])


class ChatVisionEndpointTests(unittest.TestCase):
    def setUp(self):
        app.store.accounts = []
        app.store.tasks = {}
        app.store.add_account({"hatch_sess": "x"}, "a")
        self.calls: list[dict] = []

        def fake_stream(cookies, prompt, expires, timeout, account_id=None,
                        reference_images=None):
            self.calls.append({"prompt": prompt, "images": reference_images})
            yield from ["Looked ", "at it"]

        patches = [patch.object(app, "safe_chat_stream", side_effect=fake_stream),
                   patch.object(app.CFG, "estimate_usage", False)]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def _payload(self, content, stream=False, **extra):
        base = {"model": "muse-spark",
                "messages": [{"role": "user", "content": content}],
                "stream": stream}
        base.update(extra)
        return base

    def _post(self, path, payload):
        return asyncio.run(asgi_post(path, payload,
                                     {"Authorization": "Bearer vision-test-key"}))

    def test_text_only_call_never_prepares_images(self):
        with patch.object(app, "_prepare_reference_images",
                          side_effect=AssertionError("no image path for text")):
            res = self._post("/v1/chat/completions", self._payload("hello"))
        self.assertEqual(res["status"], 200, res["body"])
        self.assertEqual(self.calls[0]["images"], [])
        self.assertEqual(self.calls[0]["prompt"], "hello")

    def test_data_url_is_uploaded_and_prompt_keeps_placeholder(self):
        content = [{"type": "text", "text": "这张图里有什么？"},
                   {"type": "image_url", "image_url": {"url": DATA_URL}}]
        res = self._post("/v1/chat/completions", self._payload(content))
        self.assertEqual(res["status"], 200, res["body"])
        self.assertEqual(self.calls[0]["images"], [DATA_URL])
        self.assertIn("[图片]", self.calls[0]["prompt"])
        self.assertIn("这张图里有什么？", self.calls[0]["prompt"])

    def test_http_url_is_downloaded_and_normalized(self):
        with patch.object(app.engine, "_normalize_image",
                          return_value=("aGVsbG8=", "image/png")) as normalize:
            res = self._post("/v1/chat/completions", self._payload(
                [{"type": "image_url", "image_url": {"url": HTTP_URL}}]))
        normalize.assert_called_once_with(HTTP_URL)
        self.assertEqual(res["status"], 200, res["body"])
        self.assertEqual(self.calls[0]["images"], ["data:image/png;base64,aGVsbG8="])

    def test_streaming_call_receives_images(self):
        content = [{"type": "text", "text": "看看"},
                   {"type": "image_url", "image_url": {"url": DATA_URL}}]
        res = self._post("/v1/chat/completions", self._payload(content, stream=True))
        self.assertEqual(res["status"], 200, res["body"])
        events = parse_sse(res["body"])
        self.assertEqual(events[-1]["choices"][0]["finish_reason"], "stop")
        self.assertEqual(self.calls[0]["images"], [DATA_URL])

    def test_responses_api_input_image_reaches_upload(self):
        res = self._post("/v1/responses", {
            "input": [{"role": "user", "content": [
                {"type": "input_text", "text": "描述一下"},
                {"type": "input_image", "image_url": DATA_URL}]}]})
        self.assertEqual(res["status"], 200, res["body"])
        self.assertEqual(self.calls[0]["images"], [DATA_URL])

    def test_invalid_data_url_is_rejected_before_generation(self):
        res = self._post("/v1/chat/completions", self._payload(
            [{"type": "image_url", "image_url": {"url": "data:image/png;base64,@@@"}}]))
        self.assertEqual(res["status"], 400)
        self.assertIn("images[0]", json.loads(res["body"])["error"]["message"])
        self.assertEqual(self.calls, [])

    def test_unsupported_mime_is_rejected(self):
        res = self._post("/v1/chat/completions", self._payload(
            [{"type": "image_url", "image_url": {"url": "data:text/plain;base64,aGVsbG8="}}]))
        self.assertEqual(res["status"], 400)
        self.assertIn("不受支持", json.loads(res["body"])["error"]["message"])
        self.assertEqual(self.calls, [])

    def test_oversized_image_is_rejected(self):
        payload = "data:image/png;base64," + base64.b64encode(b"12345").decode()
        with patch.object(engine_module, "MAX_REFERENCE_IMAGE_BYTES", 4):
            res = self._post("/v1/chat/completions", self._payload(
                [{"type": "image_url", "image_url": {"url": payload}}]))
        self.assertEqual(res["status"], 400)
        self.assertIn("单个参考素材超过", json.loads(res["body"])["error"]["message"])
        self.assertEqual(self.calls, [])


class EngineChatAttachTests(unittest.TestCase):
    """chat_stream must attach real images and clean up its temp files."""

    def setUp(self):
        self.engine = engine_module.MuseEngine(app.engine.cfg)
        self.upload_dir = tempfile.mkdtemp(prefix="muse-chat-vision-refs-")
        self.chunks = ["Looked ", "at it"]

    def tearDown(self):
        shutil.rmtree(self.upload_dir, ignore_errors=True)

    def _run(self, refs=None):
        with patch.object(self.engine, "ensure_page") as ensure, \
                patch.object(self.engine, "reset_thread") as reset, \
                patch.object(self.engine, "_attach_images",
                             return_value={"dir": self.upload_dir, "hashes": set()}) as attach, \
                patch.object(self.engine, "_chat_stream_turn",
                             return_value=iter(self.chunks)):
            out = list(self.engine.chat_stream({}, "hello", None, 5,
                                               reference_images=refs))
        return out, ensure, reset, attach

    def test_images_are_attached_before_the_turn_and_cleaned_up(self):
        out, ensure, reset, attach = self._run([DATA_URL])
        self.assertEqual(out, self.chunks)
        ensure.assert_called_once()
        reset.assert_called_once_with(for_chat=True)
        attach.assert_called_once_with([DATA_URL])
        self.assertFalse(os.path.exists(self.upload_dir))

    def test_text_only_turn_skips_attachment_pipeline(self):
        with patch.object(self.engine, "ensure_page"), \
                patch.object(self.engine, "reset_thread"), \
                patch.object(self.engine, "_attach_images",
                             side_effect=AssertionError("text-only must not attach")), \
                patch.object(self.engine, "_chat_stream_turn",
                             return_value=iter(self.chunks)):
            self.assertEqual(list(self.engine.chat_stream({}, "hello", None, 5)),
                             self.chunks)


if __name__ == "__main__":
    unittest.main(verbosity=2)
