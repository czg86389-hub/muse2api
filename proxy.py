"""Per-account HTTP proxies and a loopback authentication relay for Chromium."""
from __future__ import annotations

import base64
from contextlib import contextmanager
import logging
import os
import ipaddress
import select
import socket
import socketserver
import threading
from urllib.parse import quote, unquote, urlsplit


log = logging.getLogger("muse2api")

# ---------------- proxy traffic accounting (hostnames + byte counts only) ----------------
# Only the target hostname is ever recorded: never paths, query strings, headers,
# cookies or proxy credentials.
_TRAFFIC_LOCK = threading.Lock()
_TRAFFIC_TOTALS: dict[str, dict[str, int]] = {}
_TRAFFIC_RELAYS = {"opened": 0, "closed": 0}


def _safe_host(host) -> str:
    host = str(host or "").strip().lower().rstrip(".")
    if not host or len(host) > 253 or any(c in host for c in "/\\@?# \t\r\n"):
        return "unknown"
    return host


def target_host(method: bytes, target: bytes) -> str:
    """Hostname of a proxy request target (CONNECT authority or absolute http URL)."""
    try:
        text = target.decode("ascii")
        parsed = urlsplit("//" + text if method == b"CONNECT" else text)
        return _safe_host(parsed.hostname)
    except (ValueError, UnicodeError):
        return "unknown"


def _blank_row() -> dict[str, int]:
    return {"bytes_in": 0, "bytes_out": 0, "requests": 0, "blocked_requests": 0}


def _summarize(rows: dict[str, dict[str, int]], limit: int = 20) -> dict:
    hosts = []
    total_in = total_out = requests = blocked = 0
    for host, row in rows.items():
        total_in += row["bytes_in"]
        total_out += row["bytes_out"]
        requests += row["requests"]
        row_blocked = row.get("blocked_requests", 0)
        blocked += row_blocked
        hosts.append({"host": host, "bytes_in": row["bytes_in"], "bytes_out": row["bytes_out"],
                      "total_bytes": row["bytes_in"] + row["bytes_out"], "requests": row["requests"],
                      "blocked_requests": row_blocked})
    hosts.sort(key=lambda h: (-h["total_bytes"], -h["blocked_requests"], h["host"]))
    return {"total_bytes": total_in + total_out, "bytes_in": total_in, "bytes_out": total_out,
            "requests": requests, "blocked_requests": blocked, "hosts": len(hosts), "top_hosts": hosts[:limit]}


def format_bytes(n: int) -> str:
    n = int(n or 0)
    if n >= 1 << 30:
        return f"{n / (1 << 30):.2f} GiB"
    if n >= 1 << 20:
        return f"{n / (1 << 20):.2f} MiB"
    if n >= 1 << 10:
        return f"{n / (1 << 10):.2f} KiB"
    return f"{n} B"


def traffic_summary_line(stats: dict) -> str:
    tops = ", ".join(f"{h['host']}:{format_bytes(h['total_bytes'])}" for h in stats.get("top_hosts", [])[:5])
    return (f"代理流量统计: {format_bytes(stats.get('total_bytes', 0))} "
            f"(requests={stats.get('requests', 0)}, top={tops or '-'})")


def aggregate_traffic_stats(limit: int = 20) -> dict:
    """Totals across every relay created in this process (closed relays included)."""
    with _TRAFFIC_LOCK:
        rows = {h: dict(r) for h, r in _TRAFFIC_TOTALS.items()}
        relays = dict(_TRAFFIC_RELAYS)
    stats = _summarize(rows, limit)
    stats["relays_opened"] = relays["opened"]
    stats["relays_closed"] = relays["closed"]
    stats["human"] = format_bytes(stats["total_bytes"])
    return stats


def reset_traffic_stats() -> None:
    with _TRAFFIC_LOCK:
        _TRAFFIC_TOTALS.clear()
        _TRAFFIC_RELAYS.update(opened=0, closed=0)


# ---------------- relay-level Chrome background / telemetry blocking ----------------
# Chrome's own background services (component updates, autofill, safe browsing
# updates, variations, GCM) are process-level and bypass page-level CDP blocking,
# so they are refused here, before any connection to the paid upstream proxy.
# Only exact hosts or their subdomains are matched; captcha and core business
# hosts are explicitly protected and can never be blocked.
DEFAULT_BLOCKED_BG_HOSTS = (
    "update.googleapis.com",
    "content-autofill.googleapis.com",
    "optimizationguide-pa.googleapis.com",
    "safebrowsing.googleapis.com",
    "safebrowsing-cache.google.com",
    "clientservices.googleapis.com",
    "clients2.google.com",
    "clients4.google.com",
    "mtalk.google.com",
    "googletagmanager.com",
    "google-analytics.com",
    "analytics.google.com",
    "doubleclick.net",
    "gvt1.com",
)
NEVER_BLOCKED_BG_HOSTS = (
    "muse.ai",
    "metaaivm.com",
    "www.google.com",
    "www.gstatic.com",
    "recaptcha.net",
    "hcaptcha.com",
    "challenges.cloudflare.com",
    "accounts.google.com",
    "ipwho.is",
    "ipapi.co",
)
_BG_BLOCK_OFF = ("0", "false", "no", "off")
_BLOCKED_RESPONSE = b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"


def proxy_block_bg_enabled() -> bool:
    return os.environ.get("MUSE2API_PROXY_BLOCK_BG", "1").strip().lower() not in _BG_BLOCK_OFF


def _host_in(host: str, patterns) -> bool:
    return any(host == p or host.endswith("." + p) for p in patterns)


def is_blocked_bg_host(host) -> bool:
    """True when the relay must refuse this target locally (no upstream connection)."""
    if not proxy_block_bg_enabled():
        return False
    host = _safe_host(host)
    if host == "unknown" or _host_in(host, NEVER_BLOCKED_BG_HOSTS):
        return False
    return _host_in(host, DEFAULT_BLOCKED_BG_HOSTS)


def normalize_server(value: str) -> str:
    """Accept HTTP or SOCKS5 proxy origins; credentials use separate fields."""
    try:
        parsed = urlsplit(value.strip())
        port = parsed.port if parsed.port is not None else (1080 if parsed.scheme in ("socks5", "socks5h") else 80)
        host = parsed.hostname
        if (parsed.scheme not in ("http", "socks5", "socks5h") or not host or parsed.username is not None
                or parsed.password is not None or parsed.path not in ("", "/")
                or parsed.query or parsed.fragment or not 1 <= port <= 65535
                or any(c.isspace() or ord(c) < 32 for c in value)
                or any(c in host for c in "/\\@%")):
            raise ValueError
        host = f"[{host}]" if ":" in host else host.encode("idna").decode("ascii")
        return f"{parsed.scheme}://{host}:{port}"
    except (ValueError, UnicodeError):
        raise ValueError("Use http://host:port, socks5://host:port or socks5h://host:port") from None


def split_proxy_url(value: dict) -> dict:
    """Normalize a pasted proxy URL before field validation; URL credentials take precedence."""
    raw = value.get("server")
    if not isinstance(raw, str):
        return value
    try:
        parsed = urlsplit(raw.strip())
        if parsed.username is None and parsed.password is None:
            return value
        origin = parsed._replace(netloc=parsed.netloc.rsplit("@", 1)[-1]).geturl()
        return {**value, "server": normalize_server(origin),
                "username": unquote(parsed.username or "", errors="strict"),
                "password": unquote(parsed.password or "", errors="strict")}
    except (ValueError, UnicodeError):
        raise ValueError("Invalid proxy URL; use http://user:password@host:port or socks5://user:password@host:port") from None


def public_proxy(proxy: dict | None) -> dict | None:
    if not proxy:
        return None
    return {"server": proxy["server"], "username": proxy.get("username", ""),
            "has_password": bool(proxy.get("password"))}


def request_proxies(proxy: dict | None) -> dict:
    if not proxy:
        return {}
    parsed = urlsplit(proxy["server"])
    auth = ""
    if proxy.get("username") or proxy.get("password"):
        auth = quote(proxy.get("username", ""), safe="") + ":" + quote(proxy.get("password", ""), safe="") + "@"
    url = f"http://{auth}{parsed.netloc}"
    return {"proxies": {"http": url, "https": url}}


@contextmanager
def request_proxy_context(proxy: dict | None):
    """requests uses its native HTTP path or a short-lived local SOCKS adapter."""
    if proxy and urlsplit(proxy["server"]).scheme in ("socks5", "socks5h"):
        relay = HTTPProxyRelay(proxy)
        try:
            yield {"proxies": {"http": relay.url, "https": relay.url}}
        finally:
            relay.close()
    else:
        yield request_proxies(proxy)


class _RelayServer(socketserver.ThreadingTCPServer):
    daemon_threads = True
    block_on_close = False

    def handle_error(self, request, client_address):
        # Socket errors must never print headers or credentials.
        pass


class _RelayHandler(socketserver.BaseRequestHandler):
    def handle(self):
        relay = self.server.relay
        client = self.request
        upstream = None
        try:
            if not relay.track(client):
                return
            client.settimeout(15)
            # Read exactly through the header boundary: TLS bytes after CONNECT
            # must remain available for the bidirectional tunnel.
            head = bytearray()
            while not head.endswith(b"\r\n\r\n"):
                byte = client.recv(1)
                if not byte:
                    return
                head.extend(byte)
                if len(head) > 65536:
                    return
            lines = bytes(head[:-4]).split(b"\r\n")
            method, target, version = lines[0].split(b" ", 2)
            if method != b"CONNECT" and urlsplit(target.decode("ascii")).scheme != "http":
                return
            host = target_host(method, target)
            if is_blocked_bg_host(host):
                # Refuse locally: zero connections and zero bytes on the paid proxy.
                relay.count_blocked(host)
                try:
                    client.sendall(_BLOCKED_RESPONSE)
                except OSError:
                    pass
                return
            relay.count_request(host)
            headers = [line for line in lines[1:]
                       if line.split(b":", 1)[0].lower() not in
                       (b"proxy-authorization", b"proxy-connection", b"connection")]
            if relay.scheme in ("socks5", "socks5h"):
                parsed = urlsplit(("//" if method == b"CONNECT" else "") + target.decode("ascii"))
                host = parsed.hostname
                port = parsed.port or (443 if method == b"CONNECT" else 80)
                if not host or parsed.username is not None or not 1 <= port <= 65535:
                    return
                upstream = relay.connect_socks(host, port)
                if not relay.track(upstream):
                    return
                if method == b"CONNECT":
                    client.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                else:
                    path = parsed.path or "/"
                    if parsed.query:
                        path += "?" + parsed.query
                    request_line = b" ".join((method, path.encode("ascii"), version))
                    headers.append(b"Connection: close")
                    forwarded = b"\r\n".join([request_line, *headers]) + b"\r\n\r\n"
                    upstream.sendall(forwarded)
                    relay.count_bytes(host, "bytes_out", len(forwarded))
            else:
                upstream = socket.create_connection(relay.address, timeout=15)
                if not relay.track(upstream):
                    return
                if relay.authorization:
                    headers.append(b"Proxy-Authorization: " + relay.authorization)
                if method != b"CONNECT":
                    headers.append(b"Connection: close")
                forwarded = b"\r\n".join([lines[0], *headers]) + b"\r\n\r\n"
                upstream.sendall(forwarded)
                # Counts the Proxy-Authorization header length only; never its value.
                relay.count_bytes(host, "bytes_out", len(forwarded))
            client.settimeout(30)
            upstream.settimeout(30)
            while not relay.closed:
                readable, _, _ = select.select([client, upstream], [], [], 1)
                for source in readable:
                    data = source.recv(65536)
                    if not data:
                        return
                    (upstream if source is client else client).sendall(data)
                    relay.count_bytes(host, "bytes_out" if source is client else "bytes_in", len(data))
        except (OSError, ValueError, UnicodeError):
            # A failed proxy must never trigger a direct connection.
            try:
                client.sendall(b"HTTP/1.1 502 Bad Gateway\r\nConnection: close\r\nContent-Length: 0\r\n\r\n")
            except OSError:
                pass
        finally:
            for sock in (client, upstream):
                if sock:
                    relay.untrack(sock)
                    sock.close()


class HTTPProxyRelay:
    """Forward Chrome's requests to one authenticated HTTP proxy, never direct."""
    def __init__(self, proxy: dict):
        parsed = urlsplit(normalize_server(proxy["server"]))
        self.address = (parsed.hostname, parsed.port)
        self.scheme = parsed.scheme
        self.username = proxy.get("username", "").encode("latin-1")
        self.password = proxy.get("password", "").encode("latin-1")
        if self.scheme in ("socks5", "socks5h") and (len(self.username) > 255 or len(self.password) > 255):
            raise ValueError("SOCKS5 credentials must not exceed 255 bytes")
        self.authorization = None
        if proxy.get("username") or proxy.get("password"):
            credentials = (proxy.get("username", "") + ":" + proxy.get("password", "")).encode("latin-1")
            self.authorization = b"Basic " + base64.b64encode(credentials)
        self.closed = False
        self._traffic: dict[str, dict[str, int]] = {}
        self._traffic_lock = threading.Lock()
        with _TRAFFIC_LOCK:
            _TRAFFIC_RELAYS["opened"] += 1
        self._sockets = set()
        self._lock = threading.Lock()
        self.server = _RelayServer(("127.0.0.1", 0), _RelayHandler)
        self.server.relay = self
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever,
                                       kwargs={"poll_interval": 0.1}, daemon=True)
        self.thread.start()

    @staticmethod
    def _read_exact(sock, size):
        data = bytearray()
        while len(data) < size:
            chunk = sock.recv(size - len(data))
            if not chunk:
                raise OSError("SOCKS5 proxy closed the connection")
            data.extend(chunk)
        return bytes(data)

    def connect_socks(self, host, port):
        sock = socket.create_connection(self.address, timeout=15)
        try:
            method = 2 if self.username or self.password else 0
            sock.sendall(bytes((5, 1, method)))
            if self._read_exact(sock, 2) != bytes((5, method)):
                raise OSError("SOCKS5 authentication method rejected")
            if method == 2:
                sock.sendall(bytes((1, len(self.username))) + self.username
                             + bytes((len(self.password),)) + self.password)
                if self._read_exact(sock, 2) != bytes((1, 0)):
                    raise OSError("SOCKS5 authentication failed")
            try:
                address = ipaddress.ip_address(host)
            except ValueError:
                domain = host.encode("idna")
                if not 1 <= len(domain) <= 255:
                    raise OSError("SOCKS5 hostname is invalid")
                destination = bytes((3, len(domain))) + domain
            else:
                destination = bytes((1 if address.version == 4 else 4,)) + address.packed
            sock.sendall(bytes((5, 1, 0)) + destination + int(port).to_bytes(2, "big"))
            reply = self._read_exact(sock, 4)
            if reply[:3] != bytes((5, 0, 0)):
                raise OSError("SOCKS5 connection rejected")
            length = {1: 4, 4: 16}.get(reply[3])
            if reply[3] == 3:
                length = self._read_exact(sock, 1)[0]
            if length is None:
                raise OSError("SOCKS5 response is invalid")
            self._read_exact(sock, length + 2)
            return sock
        except Exception:
            sock.close()
            raise

    def track(self, sock):
        with self._lock:
            if self.closed:
                sock.close()
                return False
            self._sockets.add(sock)
            return True

    def untrack(self, sock):
        with self._lock:
            self._sockets.discard(sock)

    def count_request(self, host: str):
        host = _safe_host(host)
        try:
            with self._traffic_lock:
                self._traffic.setdefault(host, _blank_row())["requests"] += 1
            with _TRAFFIC_LOCK:
                _TRAFFIC_TOTALS.setdefault(host, _blank_row())["requests"] += 1
        except Exception:
            pass

    def count_blocked(self, host: str):
        host = _safe_host(host)
        try:
            with self._traffic_lock:
                row = self._traffic.setdefault(host, _blank_row())
                row["blocked_requests"] = row.get("blocked_requests", 0) + 1
            with _TRAFFIC_LOCK:
                row = _TRAFFIC_TOTALS.setdefault(host, _blank_row())
                row["blocked_requests"] = row.get("blocked_requests", 0) + 1
        except Exception:
            pass

    def count_bytes(self, host: str, direction: str, nbytes: int):
        if nbytes <= 0 or direction not in ("bytes_in", "bytes_out"):
            return
        host = _safe_host(host)
        try:
            with self._traffic_lock:
                self._traffic.setdefault(host, _blank_row())[direction] += nbytes
            with _TRAFFIC_LOCK:
                _TRAFFIC_TOTALS.setdefault(host, _blank_row())[direction] += nbytes
        except Exception:
            pass

    def traffic_stats(self, limit: int = 20) -> dict:
        """Bytes relayed through this account proxy, grouped by target hostname."""
        with self._traffic_lock:
            rows = {h: dict(r) for h, r in self._traffic.items()}
        return _summarize(rows, limit)

    def close(self):
        with self._lock:
            if self.closed:
                return
            self.closed = True
            for sock in self._sockets:
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                sock.close()
            self._sockets.clear()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        with _TRAFFIC_LOCK:
            _TRAFFIC_RELAYS["closed"] += 1
        try:
            stats = self.traffic_stats()
            if stats["total_bytes"] > 0:
                log.info("%s", traffic_summary_line(stats))
        except Exception:
            pass
