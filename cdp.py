"""极简 Chrome DevTools Protocol 客户端（仅依赖 websocket-client / requests）。"""
from __future__ import annotations

from contextvars import ContextVar
import json
import time

import threading

import requests
import websocket

command_budget = ContextVar("command_budget", default=None)


class CDPError(RuntimeError):
    pass


class CDP:
    def __init__(self, ws_url: str, timeout: float = 90.0, max_size: int = 256 << 20):
        self.ws = websocket.create_connection(ws_url, timeout=timeout, max_size=max_size)
        self.timeout = timeout
        self._id = 0
        self._lock = threading.Lock()

    def send(self, method: str, params: dict | None = None, timeout: float | None = None):
        budget = command_budget.get()
        if budget is None:
            with self._lock:
                return self._send(method, params, timeout or self.timeout)
        end, stop = budget
        end = min(end, time.monotonic() + (timeout or self.timeout))

        def remaining():
            if stop is not None and stop.is_set():
                raise TimeoutError("任务已取消")
            seconds = end - time.monotonic()
            if seconds <= 0:
                raise TimeoutError(f"CDP {method} 超时")
            return seconds

        if not self._lock.acquire(timeout=remaining()):
            raise TimeoutError(f"CDP {method} 超时")
        try:
            original = self.ws.gettimeout()
            try:
                self.ws.settimeout(remaining())
                return self._send(method, params, remaining(), remaining)
            finally:
                self.ws.settimeout(original)
        finally:
            self._lock.release()

    def _send(self, method, params, timeout, remaining=None):
        self._id += 1
        mid = self._id
        self.ws.send(json.dumps({"id": mid, "method": method, "params": params or {}}))
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if remaining:
                self.ws.settimeout(remaining())
            try:
                msg = json.loads(self.ws.recv())
            except websocket.WebSocketTimeoutException:
                continue
            except Exception:  # noqa: BLE001
                if remaining:
                    raise
                continue
            if msg.get("id") == mid:
                if remaining:
                    remaining()
                if "error" in msg:
                    raise CDPError(f"{method}: {msg['error']}")
                return msg
        raise TimeoutError(f"CDP {method} 超时")

    def js(self, expr: str, await_promise: bool = False, timeout: float | None = None):
        r = self.send("Runtime.evaluate",
                      {"expression": expr, "returnByValue": True,
                       "awaitPromise": await_promise}, timeout)
        res = r.get("result", {}).get("result", {})
        if "value" in res:
            return res["value"]
        return r.get("result")

    def pump(self, seconds: float, on_event=None, sock_timeout: float = 2.0):
        """在 seconds 秒内持续读取事件，交给回调处理。"""
        end = time.time() + seconds
        self.ws.settimeout(sock_timeout)
        while time.time() < end:
            try:
                ev = json.loads(self.ws.recv())
            except Exception:  # noqa: BLE001
                continue
            if on_event and "method" in ev:
                on_event(ev)

    def close(self):
        with self._lock:
            try:
                self.ws.close()
            except Exception:  # noqa: BLE001
                pass


def http_json(url: str, timeout: float = 5.0):
    return requests.get(url, timeout=timeout).json()
