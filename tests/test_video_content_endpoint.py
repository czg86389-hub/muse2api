"""Offline regression for the OpenAI-compatible video content endpoint.

New API / One API 这类网关在拿不到上游直链时，会退回到
`GET /v1/videos/{task_id}/content`；如果上游没有这个路由，网关只能把结果地址
写回它自己的 /content，取片时判定为代理回环并返回 410。这里离线校验该路由的
取片与错误分支——不启动浏览器、不需要 httpx。
"""
import ast
import os
import tempfile
from pathlib import Path

from fastapi import Depends, HTTPException
from fastapi.responses import FileResponse

ROOT = Path(__file__).resolve().parents[1]
tree = ast.parse((ROOT / "app.py").read_text(encoding="utf-8"))
route_fn = next(n for n in tree.body
                if isinstance(n, ast.FunctionDef) and n.name == "get_video_content")
route_fn.decorator_list = []
module = ast.Module(body=[route_fn], type_ignores=[])
ast.fix_missing_locations(module)

PAYLOAD = b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 4096


def expect_404(task_id):
    try:
        handler(task_id)
    except HTTPException as exc:
        assert exc.status_code == 404, (task_id, exc.status_code)
        return
    raise AssertionError("%s should have been rejected" % task_id)


with tempfile.TemporaryDirectory() as media:
    Path(media, "vid_1.mp4").write_bytes(PAYLOAD)

    tasks = {
        "task_ok": {"status": "completed", "url": "/v1/media/vid_1.mp4",
                    "result": {"url": "/v1/media/vid_1.mp4", "filename": "vid_1.mp4"}},
        "task_url_only": {"status": "completed",
                          "url": "http://gateway/v1/media/vid_1.mp4?sig=1"},
        "task_pending": {"status": "processing", "progress": 30},
        "task_no_file": {"status": "failed"},
        "task_missing_file": {"status": "completed", "result": {"filename": "gone.mp4"}},
        "task_traversal": {"status": "completed",
                           "result": {"filename": "../../etc/passwd"}},
        "task_image": {"kind": "image", "status": "completed",
                       "result": {"filename": "vid_1.mp4"}},
    }

    class Store:
        def get_task(self, tid):
            return tasks.get(tid)

    CFG = type("CFG", (), {"media_dir": media})
    namespace = {
        "store": Store(), "CFG": CFG, "os": os,
        "Depends": Depends, "HTTPException": HTTPException, "FileResponse": FileResponse,
        "auth": lambda: True,
    }
    exec(compile(module, "app.py:get_video_content", "exec"), namespace)
    handler = namespace["get_video_content"]

    for name in ("task_ok", "task_url_only"):
        resp = handler(name)
        assert isinstance(resp, FileResponse), (name, type(resp))
        assert resp.media_type == "video/mp4", (name, resp.media_type)
        assert Path(resp.path) == Path(media, "vid_1.mp4"), (name, resp.path)
        assert Path(resp.path).read_bytes() == PAYLOAD, name

    for name in ("task_pending", "task_no_file", "task_missing_file", "task_traversal", "task_image", "nope"):
        expect_404(name)

print("PASS: video content endpoint serves the task result and rejects bad requests")
