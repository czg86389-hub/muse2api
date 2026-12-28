"""Muse 生成引擎：用真实网页会话驱动 muse.ai 完成生图/生视频。

已验证流程：
  注入 cookie -> 打开 https://muse.ai/ -> 定位 textarea(placeholder=消息)
  -> Input.insertText 填入 -> 点「发送」
  -> 等待新的附件容器 [data-testid^=hatch-chat-attachment-presentation-]
  -> 从该容器内的 img/video 取 blob 字节 -> 落盘
"""
from __future__ import annotations

import base64
import binascii
import copy
import hashlib
import http.client
import ipaddress
import mimetypes
import math
import urllib.error
import urllib.parse
import urllib.request
import json
import logging
import os
import re
import shutil
import struct
import socket
import subprocess
import tempfile
import threading
import time
import uuid
import unicodedata

from cdp import CDP, http_json
from proxy import HTTPProxyRelay, request_proxy_context
import fingerprint

log = logging.getLogger("muse2api")


def _invite_int(value):
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str):
        raw = value.strip()
        if raw.isdigit() or (raw.startswith("-") and raw[1:].isdigit()):
            try:
                return int(raw)
            except ValueError:
                return None
    return None

ATT_SEL = '[data-testid^="hatch-chat-attachment-presentation-"]'
# 参考素材上限对齐 muse.ai 网页端（maxFilesPerUpload=10 / maxFileSize=40 MiB /
# maxVideoDurationSeconds=120）。常量名沿用 *_IMAGES，但统计的是全部素材。
MAX_REFERENCE_IMAGES = 10
MAX_REFERENCE_IMAGE_BYTES = 40 * 1024 * 1024
MAX_REFERENCE_TOTAL_BYTES = 100 * 1024 * 1024
MAX_REFERENCE_VIDEO_SECONDS = 120
_MIB = 1024 * 1024
# muse.ai 网页端聊天输入框所有图片附件共享 8 MiB（8,388,608 字节）总内联预算，
# 且前端仅支持自动压缩 JPEG/PNG（超预算的 WEBP 会直接报错拒收）。
# 上传前按 7 MiB 预算做公平分配并预转码为 JPEG，留出 1 MiB 安全余量。
MUSE_IMAGE_INLINE_BUDGET_BYTES = 7 * _MIB
_IMAGE_COMPRESS_STEPS = (
    (4096, 3),
    (3072, 4),
    (2560, 5),
    (2048, 6),
    (1600, 8),
    (1280, 10),
    (960, 12),
    (720, 15),
)

# 允许上传到 muse 输入框的素材类型 -> 落盘扩展名。
# 图片/视频/文档取自 muse 前端白名单；音频不在白名单里，但输入框接受，
# 且实测模型能读出 wav 的内容，所以一并放开。
REFERENCE_MIME_EXT = {
    "image/jpeg": ".jpg", "image/png": ".png", "image/gif": ".gif",
    "image/webp": ".webp", "image/heic": ".heic", "image/heif": ".heif",
    "image/avif": ".avif",
    "video/mp4": ".mp4", "video/quicktime": ".mov", "video/webm": ".webm",
    "video/3gpp": ".3gp",
    "audio/mpeg": ".mp3", "audio/wav": ".wav", "audio/mp4": ".m4a",
    "audio/ogg": ".ogg", "audio/flac": ".flac", "audio/aac": ".aac",
    "audio/opus": ".opus",
    "application/pdf": ".pdf", "application/msword": ".doc",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
}
_MIME_ALIASES = {
    "image/jpg": "image/jpeg", "image/pjpeg": "image/jpeg",
    "video/x-m4v": "video/mp4", "video/mov": "video/quicktime",
    "audio/mp3": "audio/mpeg", "audio/x-mp3": "audio/mpeg", "audio/mpeg3": "audio/mpeg",
    "audio/x-wav": "audio/wav", "audio/wave": "audio/wav", "audio/vnd.wave": "audio/wav",
    "audio/x-m4a": "audio/mp4", "audio/m4a": "audio/mp4", "audio/x-flac": "audio/flac",
    "audio/x-aac": "audio/aac", "audio/aacp": "audio/aac",
}
# 这些声明类型不可信，按文件头识别
_GENERIC_MIMES = {"", "application/octet-stream", "binary/octet-stream",
                  "application/binary", "application/unknown"}


def reference_kind(mime: str) -> str:
    """image / video / audio / document。"""
    head = (mime or "").split("/", 1)[0]
    return head if head in ("image", "video", "audio") else "document"


def _sniff_mime(data: bytes) -> str | None:
    """按文件头识别素材类型；识别不了返回 None。"""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[:4] == b"RIFF" and data[8:12] == b"WAVE":
        return "audio/wav"
    if data[4:8] == b"ftyp":
        brand = data[8:12]
        if brand == b"qt  ":
            return "video/quicktime"
        if brand in (b"M4A ", b"M4B "):
            return "audio/mp4"
        if brand in (b"heic", b"heix", b"hevc", b"heim", b"heis"):
            return "image/heic"
        if brand in (b"mif1", b"msf1", b"heif"):
            return "image/heif"
        if brand in (b"avif", b"avis"):
            return "image/avif"
        if brand.startswith(b"3g"):
            return "video/3gpp"
        return "video/mp4"
    if data.startswith(b"\x1a\x45\xdf\xa3"):
        return "video/webm"
    if data.startswith(b"ID3") or data[:2] in (b"\xff\xfb", b"\xff\xf3", b"\xff\xf2"):
        return "audio/mpeg"
    if data[:2] in (b"\xff\xf1", b"\xff\xf9"):
        return "audio/aac"
    if data.startswith(b"OggS"):
        return "audio/opus" if b"OpusHead" in data[:64] else "audio/ogg"
    if data.startswith(b"fLaC"):
        return "audio/flac"
    if data.startswith(b"%PDF"):
        return "application/pdf"
    return None


def _mp4_duration(data: bytes) -> float | None:
    """读 mp4/mov 的 moov/mvhd 时长（秒）；解析不了返回 None。"""
    def boxes(start: int, end: int):
        pos = start
        while pos + 8 <= end:
            size = int.from_bytes(data[pos:pos + 4], "big")
            kind = data[pos + 4:pos + 8]
            header = 8
            if size == 1 and pos + 16 <= end:
                size = int.from_bytes(data[pos + 8:pos + 16], "big")
                header = 16
            elif size == 0:
                size = end - pos
            if size < header or pos + size > end:
                return
            yield kind, pos + header, pos + size
            pos += size

    for kind, body, end in boxes(0, len(data)):
        if kind != b"moov":
            continue
        for sub, sbody, send in boxes(body, end):
            if sub != b"mvhd" or send - sbody < 20:
                continue
            if data[sbody] == 1:
                if send - sbody < 32:
                    return None
                scale = int.from_bytes(data[sbody + 20:sbody + 24], "big")
                duration = int.from_bytes(data[sbody + 24:sbody + 32], "big")
            else:
                scale = int.from_bytes(data[sbody + 12:sbody + 16], "big")
                duration = int.from_bytes(data[sbody + 16:sbody + 20], "big")
            return duration / scale if scale else None
    return None


def _webm_duration(data: bytes) -> float | None:
    """Read EBML Segment/Info duration; unknown or malformed metadata fails closed."""
    def vint(pos, end, keep_marker=False):
        if pos >= end or not data[pos]:
            raise ValueError("invalid EBML integer")
        width = 1
        while width <= 8 and not (data[pos] & (0x80 >> (width - 1))):
            width += 1
        if width > 8 or pos + width > end:
            raise ValueError("truncated EBML integer")
        value = int.from_bytes(data[pos:pos + width], "big")
        if not keep_marker:
            value &= (1 << (7 * width)) - 1
            if value == (1 << (7 * width)) - 1:
                value = None
        return value, pos + width

    def elements(start, end):
        while start < end:
            tag, pos = vint(start, end, True)
            size, body = vint(pos, end)
            stop = end if size is None else body + size
            if stop > end or stop <= start:
                raise ValueError("invalid EBML element size")
            yield tag, body, stop
            start = stop

    try:
        for tag, body, end in elements(0, len(data)):
            if tag != 0x18538067:  # Segment
                continue
            for tag, body, end in elements(body, end):
                if tag != 0x1549A966:  # Info
                    continue
                scale, duration = 1000000, None
                for tag, body, end in elements(body, end):
                    if tag == 0x2AD7B1 and 0 < end - body <= 8:
                        scale = int.from_bytes(data[body:end], "big")
                    elif tag == 0x4489 and end - body in (4, 8):
                        duration = struct.unpack(">f" if end - body == 4 else ">d", data[body:end])[0]
                return duration * scale / 1e9 if duration is not None and scale else None
    except (ValueError, struct.error):
        return None
    return None


# 决定账号生死的核心 cookie（缺失或过期 = 会话失效）
# hatch_sess 是登录凭据；hatch_vml 可由工作区签发，缺少不阻止导入
ESSENTIAL_COOKIES = ("hatch_sess",)


# ---------------- 代理省流：CDP 资源拦截 ----------------
# 只拦截网页字体、第三方统计/埋点，以及 fbcdn 上的引导/礼包/宣传视频。
# 绝不拦截 muse.ai 核心 JS/CSS/API、生成结果（blob:、muse.ai 媒体/网关、非 fbcdn 用户媒体）
# 以及 Cloudflare / Turnstile / 各类验证码资源。
TRAFFIC_SAVER_FONT_PATTERNS = (
    "*.woff", "*.woff2", "*.ttf", "*.otf", "*.eot",
    "*.woff?*", "*.woff2?*", "*.ttf?*", "*.otf?*", "*.eot?*",
)
TRAFFIC_SAVER_ANALYTICS_PATTERNS = (
    "*google-analytics.com*", "*googletagmanager.com*", "*sentry.io*", "*segment.io*",
    "*segment.com*", "*posthog.com*", "*datadoghq.com*", "*amplitude.com*", "*mixpanel.com*",
    "*hotjar.com*", "*intercom.io*", "*clarity.ms*", "*doubleclick.net*", "*connect.facebook.net*",
)
TRAFFIC_SAVER_PROMO_VIDEO_PATTERNS = (
    "*fbcdn.net/*.mp4*", "*fbcdn.net/*.webm*",
)
_TRAFFIC_SAVER_OFF = ("0", "false", "off", "no", "disabled")
# 防止通过 MUSE2API_BLOCK_EXTRA_URLS 误伤核心业务或验证码：命中这些片段的额外规则一律忽略。
_TRAFFIC_SAVER_PROTECTED = (
    "muse.ai", "blob:", "captcha", "turnstile", "cloudflare", "hcaptcha", "recaptcha",
    "arkoselabs", "funcaptcha", "gstatic.com",
)


def traffic_saver_enabled() -> bool:
    return os.environ.get("MUSE2API_BLOCK_ASSETS", "1").strip().lower() not in _TRAFFIC_SAVER_OFF


def _extra_block_patterns() -> list[str]:
    out: list[str] = []
    for raw in os.environ.get("MUSE2API_BLOCK_EXTRA_URLS", "").split(","):
        pat = raw.strip()
        if not pat or len(pat) > 512 or any(ord(c) < 32 for c in pat):
            continue
        low = pat.lower()
        if any(tok in low for tok in _TRAFFIC_SAVER_PROTECTED) or set(pat) <= {"*"}:
            log.warning("MUSE2API_BLOCK_EXTRA_URLS 中有规则可能拦截 muse.ai 核心资源或验证码，已忽略")
            continue
        if pat not in out:
            out.append(pat)
    return out


def traffic_saver_patterns(mode: str = "normal") -> list[str]:
    """Blocked URL patterns for Network.setBlockedURLs (mode reserved for future tuning)."""
    patterns = [*TRAFFIC_SAVER_FONT_PATTERNS, *TRAFFIC_SAVER_ANALYTICS_PATTERNS,
                *TRAFFIC_SAVER_PROMO_VIDEO_PATTERNS, *_extra_block_patterns()]
    seen, out = set(), []
    for pat in patterns:
        if pat not in seen:
            seen.add(pat)
            out.append(pat)
    return out


def _apply_traffic_saver(page, mode: str = "normal") -> bool:
    """Install URL blocking on a page session before navigation; fail-open."""
    if not traffic_saver_enabled():
        return False
    try:
        page.send("Network.setBlockedURLs", {"urls": traffic_saver_patterns(mode)})
        return True
    except Exception as e:
        log.debug("省流资源拦截未生效（忽略）: %s", type(e).__name__)
        return False



class MuseAuthError(RuntimeError):
    pass


class MuseGenerationError(RuntimeError):
    pass


class MuseProxyError(MuseGenerationError):
    """The account's configured proxy failed; this is not Cookie invalidation."""


class MuseDeliveryError(MuseGenerationError):
    """The prompt was not acknowledged by Muse's gateway (Still sending / Delivery not confirmed)."""


class MuseSessionUnavailable(MuseGenerationError):
    """/api/session returned 200 without an assigned workspace.

    muse.ai may rotate hatch_sess / hatch_gw in that same response and revoke the old
    values, so the merged cookies are carried here and callers must keep using them.
    """

    def __init__(self, message: str, cookies: dict | None = None,
                 cookies_exp: dict | None = None, rotated: bool = False):
        super().__init__(message)
        self.cookies = cookies or {}
        self.cookies_exp = cookies_exp or {}
        self.rotated = rotated


class MuseModelRefusalError(MuseGenerationError):
    """Muse completed the turn with text instead of the requested media."""


class MuseAttachmentRejectedError(MuseGenerationError):
    """Muse's composer deterministically rejected an attachment (e.g. image budget / format)."""


def _allocate_inline_budgets(sizes: list[int], total_budget: int) -> list[int]:
    """Fair-share budget allocation matching muse.ai's inline image budget allocator."""
    budgets = [0] * len(sizes)
    ordered = sorted(((idx, max(0, int(sz))) for idx, sz in enumerate(sizes)), key=lambda item: item[1])
    remaining = max(0, int(total_budget))
    count = len(ordered)
    for pos, (idx, sz) in enumerate(ordered):
        share = remaining // (count - pos)
        if sz <= share:
            budgets[idx] = sz
            remaining -= sz
        else:
            for tail_idx, _ in ordered[pos:]:
                budgets[tail_idx] = share
            break
    return budgets


def _compress_image_to_budget(
    data: bytes, mime: str, max_bytes: int, work_dir: str, stem: str
) -> tuple[bytes, str] | None:
    """Transcode/downscale an oversized image to JPEG within max_bytes via ffmpeg."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        log.warning("参考图 %s 超出预算但系统未安装 ffmpeg，跳过预压缩", stem)
        return None
    ext = REFERENCE_MIME_EXT.get(mime, ".bin")
    src_path = os.path.join(work_dir, f"_src_{stem}{ext}")
    dst_path = os.path.join(work_dir, f"_out_{stem}.jpg")
    best_bytes: bytes | None = None
    try:
        with open(src_path, "wb") as f:
            f.write(data)
        for max_side, qv in _IMAGE_COMPRESS_STEPS:
            vf = (
                f"[0:v]scale=min({max_side}\\,iw):min({max_side}\\,ih)"
                ":force_original_aspect_ratio=decrease[fg];"
                "color=c=white:s=16x16[bg];"
                "[bg][fg]scale2ref[bg2][fg2];"
                "[bg2][fg2]overlay=0:0:shortest=1,format=yuvj420p"
            )
            proc = subprocess.run(
                [ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                 "-i", src_path, "-filter_complex", vf,
                 "-frames:v", "1", "-q:v", str(qv), dst_path],
                capture_output=True, text=True, timeout=30, check=False,
            )
            if proc.returncode != 0 or not os.path.isfile(dst_path):
                log.warning("ffmpeg 预压缩参考图 %s 失败 (%dx q=%d): %s",
                            stem, max_side, qv, (proc.stderr or "").strip()[:200])
                continue
            with open(dst_path, "rb") as f:
                candidate = f.read()
            if not candidate:
                continue
            if best_bytes is None or len(candidate) < len(best_bytes):
                best_bytes = candidate
            if len(candidate) <= max_bytes:
                return candidate, "image/jpeg"
        if best_bytes is not None and len(best_bytes) < len(data):
            return best_bytes, "image/jpeg"
        return None
    except Exception as exc:  # noqa: BLE001
        log.warning("预压缩参考图 %s 异常: %s", stem, exc)
        return None
    finally:
        for tmp in (src_path, dst_path):
            try:
                if os.path.exists(tmp):
                    os.unlink(tmp)
            except OSError:
                pass


class MuseServiceBusyError(MuseGenerationError):
    """Muse's own media backend reported a temporary outage (overload / HTTP 503).

    Unlike a refusal this says nothing about the prompt or the account, so the
    generation is retried after a short pause while the time budget allows.
    """


class MuseQuotaExhaustedError(MuseGenerationError):
    """Muse reported an exhausted media quota. The reset time may be unknown."""


class RefImageSafetyError(MuseGenerationError):
    """A reference image source is forbidden by the configured input policy."""


class _RefImageHTTPHandler(urllib.request.HTTPHandler, urllib.request.HTTPSHandler):
    def __init__(self, address: str):
        super().__init__()
        self.address = address

    def _connection(self, host, connection_type, **kwargs):
        connection = connection_type(host, **kwargs)

        def create_connection(address, timeout, source_address):
            return socket.create_connection((self.address, address[1]), timeout, source_address)

        # Keep the original host for Host, TLS SNI and certificate validation;
        # only the socket destination is pinned to the checked address.
        connection._create_connection = create_connection
        return connection

    def http_open(self, req):
        return self.do_open(lambda host, **kw: self._connection(
            host, http.client.HTTPConnection, **kw), req)

    def https_open(self, req):
        return self.do_open(lambda host, **kw: self._connection(
            host, http.client.HTTPSConnection, **kw), req)


class _NoRefImageRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _open_public_ref_image(url: str):
    """Open one public HTTP(S) URL with DNS rebinding and redirect checks."""
    for _ in range(11):
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise RefImageSafetyError("参考图重定向仅允许有效的 http(s) URL")
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        addresses = socket.getaddrinfo(parsed.hostname, port, type=socket.SOCK_STREAM)
        checked = []
        for address in addresses:
            ip = ipaddress.ip_address(address[4][0])
            if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
                ip = ip.ipv4_mapped
            if not ip.is_global:
                raise RefImageSafetyError(
                    "参考图地址被拒绝：仅允许公网地址；如确需私网抓取，请显式设置 "
                    "MUSE2API_REF_IMAGE_PRIVATE_FETCH=1")
            checked.append(str(ip))
        if not checked:
            raise urllib.error.URLError("参考图域名未解析到地址")
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), _NoRefImageRedirect(),
            _RefImageHTTPHandler(checked[0]))
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        try:
            return opener.open(req, timeout=20)
        except urllib.error.HTTPError as exc:
            location = exc.headers.get("Location")
            if exc.code not in (301, 302, 303, 307, 308) or not location:
                raise
            exc.close()
            url = urllib.parse.urljoin(url, location)
    raise urllib.error.URLError("参考图重定向次数过多")


class MuseEngine:
    def __init__(self, cfg):
        self.cfg = cfg
        self.proc: subprocess.Popen | None = None
        self.browser: CDP | None = None
        self._local = threading.local()
        self._start_lock = threading.Lock()
        self._active_contexts: set[str] = set()
        self._contexts_lock = threading.Lock()
        self._proxy_relays: set[HTTPProxyRelay] = set()
        self._download_dirs: set[str] = set()
        self.proxy_resolver = None
        self._last_http_renew: dict[str, float] = {}
        self._log = None
        os.makedirs(cfg.profile_dir, exist_ok=True)

    def _ensure_local(self):
        local = getattr(self, "_local", None)
        if local is None:
            local = threading.local()
            self._local = local
        return local

    @property
    def page(self) -> CDP | None:
        return getattr(self._ensure_local(), "page", None)

    @page.setter
    def page(self, val: CDP | None):
        self._ensure_local().page = val

    @property
    def current_acc_id(self) -> str | None:
        return getattr(self._ensure_local(), "current_acc_id", None)

    @current_acc_id.setter
    def current_acc_id(self, val: str | None):
        self._ensure_local().current_acc_id = val

    @property
    def current_context_id(self) -> str | None:
        return getattr(self._ensure_local(), "current_context_id", None)

    @current_context_id.setter
    def current_context_id(self, val: str | None):
        self._ensure_local().current_context_id = val

    # ---------------- 浏览器生命周期 ----------------
    def _debug_url(self):
        return f"http://127.0.0.1:{self.cfg.cdp_port}/json/version"

    def start(self):
        with self._start_lock:
            if self.proc and self.proc.poll() is None and self.browser:
                return
            env = dict(os.environ)
            env.setdefault("HOME", self.cfg.home_dir)
            env["PATH"] = (self.cfg.extra_path + os.pathsep + env.get("PATH", "")) if self.cfg.extra_path else env.get("PATH", "")
            args = [
                self.cfg.chromium,
                "--headless=new", "--no-sandbox", "--disable-gpu",
                "--disable-dev-shm-usage", "--disable-background-networking",
                "--disable-component-update", "--disable-default-apps", "--disable-sync",
                "--metrics-recording-only", "--disable-domain-reliability",
                "--disable-client-side-phishing-detection", "--safebrowsing-disable-auto-update",
                "--no-first-run", "--no-default-browser-check",
                "--autoplay-policy=no-user-gesture-required",
                "--window-size=1440,2400",
                f"--remote-debugging-port={self.cfg.cdp_port}",
                "--remote-allow-origins=*",
                f"--user-data-dir={self.cfg.profile_dir}",
                "about:blank",
            ]
            if fingerprint.fingerprint_enabled(self.cfg):
                # 仅合入与账号无关的反自动化开关；按账号指纹在各账号页面会话上经 CDP 覆盖
                args = fingerprint.merge_launch_args(args)
            # 尝试复用已有健康 CDP
            if not self.proc:
                try:
                    v = http_json(self._debug_url(), timeout=1)
                    if v and "webSocketDebuggerUrl" in v:
                        self.browser = CDP(v["webSocketDebuggerUrl"], timeout=180)
                        return
                except Exception:
                    pass

            # 清理残留锁
            for lock_name in ("SingletonLock", "SingletonSocket", "SingletonCookie"):
                lp = os.path.join(self.cfg.profile_dir, lock_name)
                if os.path.exists(lp) or os.path.islink(lp):
                    try:
                        os.unlink(lp)
                    except Exception:
                        pass

            if self.proc is not None or getattr(self, "_log", None) is not None:
                self._reap_proc()

            os.makedirs(self.cfg.data_dir, exist_ok=True)
            self._log = open(os.path.join(self.cfg.data_dir, "chromium.log"), "ab", buffering=0)
            cwd_dir = self.cfg.home_dir if (self.cfg.home_dir and os.path.isdir(self.cfg.home_dir)) else None
            self.proc = subprocess.Popen(args, stdout=self._log, stderr=subprocess.STDOUT,
                                         env=env, cwd=cwd_dir)
            last = None
            for _ in range(90):
                try:
                    v = http_json(self._debug_url(), timeout=2)
                    self.browser = CDP(v["webSocketDebuggerUrl"], timeout=180)
                    return
                except Exception as exc:  # noqa: BLE001
                    last = exc
                    time.sleep(1)
            self._reap_proc()
            raise MuseGenerationError(f"Chromium 启动失败: {last}")

    def _reap_proc(self, terminate_timeout: float = 10, kill_timeout: float = 5):
        proc = self.proc
        self.proc = None
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=terminate_timeout)
            except Exception:  # noqa: BLE001
                try:
                    proc.kill()
                except Exception:  # noqa: BLE001
                    pass
                try:
                    proc.wait(timeout=kill_timeout)
                except Exception:  # noqa: BLE001
                    pass
        log_f = getattr(self, "_log", None)
        self._log = None
        if log_f is not None:
            try:
                log_f.close()
            except Exception:  # noqa: BLE001
                pass

    def stop(self):
        with self._start_lock:
            self._close_page()
            if self.browser:
                with self._contexts_lock:
                    for ctx_id in list(self._active_contexts):
                        try:
                            self.browser.send("Target.disposeBrowserContext", {"browserContextId": ctx_id})
                        except Exception:
                            pass
                    self._active_contexts.clear()
                try:
                    self.browser.close()
                except Exception:
                    pass
                self.browser = None
            self._reap_proc()
            with self._contexts_lock:
                relays = list(self._proxy_relays)
                self._proxy_relays.clear()
            for relay in relays:
                relay.close()
            with self._contexts_lock:
                download_dirs = list(self._download_dirs)
                self._download_dirs.clear()
            for directory in download_dirs:
                shutil.rmtree(directory, ignore_errors=True)

    # ---------------- 页面 ----------------
    @property
    def download_dir(self) -> str:
        return getattr(self._ensure_local(), "download_dir", None) or self.cfg.download_dir

    def _new_download_dir(self) -> str:
        os.makedirs(self.cfg.download_dir, exist_ok=True)
        directory = tempfile.mkdtemp(prefix="context-", dir=self.cfg.download_dir)
        self._ensure_local().download_dir = directory
        with self._contexts_lock:
            self._download_dirs.add(directory)
        return directory

    def _close_page(self):
        """关闭当前线程专属的页面并销毁隔离的 BrowserContext，彻底释放内存与 Session。"""
        p = self.page
        ctx_id = self.current_context_id
        if p:
            try:
                p.close()
            except Exception:
                pass
            self.page = None
        if ctx_id and self.browser:
            try:
                self.browser.send("Target.disposeBrowserContext", {"browserContextId": ctx_id})
            except Exception:
                pass
            with self._contexts_lock:
                self._active_contexts.discard(ctx_id)
            self.current_context_id = None
        self.current_acc_id = None
        local = self._ensure_local()
        relay = getattr(local, "proxy_relay", None)
        if relay:
            relay.close()
            with self._contexts_lock:
                self._proxy_relays.discard(relay)
            local.proxy_relay = None
        local.proxy_config = None
        directory = getattr(local, "download_dir", None)
        if directory:
            shutil.rmtree(directory, ignore_errors=True)
            with self._contexts_lock:
                self._download_dirs.discard(directory)
            local.download_dir = None

    def _open_page(self, proxy: dict | None = None):
        """Create an isolated account context; never fall back to shared cookies."""
        if not self.browser:
            error = MuseProxyError if proxy else MuseGenerationError
            raise error("浏览器未连接，无法创建独立账号会话；未回退共享标签页")
        page = None
        try:
            if proxy:
                relay = HTTPProxyRelay(proxy)
                self._ensure_local().proxy_relay = relay
                with self._contexts_lock:
                    self._proxy_relays.add(relay)
                res = self.browser.send("Target.createBrowserContext", {
                    "proxyServer": relay.url,
                    "proxyBypassList": "<-loopback>",
                })
            else:
                res = self.browser.send("Target.createBrowserContext")
            ctx_id = res.get("result", {}).get("browserContextId")
            if not ctx_id:
                raise MuseGenerationError("Chromium 未返回独立上下文 ID")
            self.current_context_id = ctx_id
            with self._contexts_lock:
                self._active_contexts.add(ctx_id)
            t_res = self.browser.send("Target.createTarget", {
                "url": "about:blank", "browserContextId": ctx_id,
            })
            target_id = t_res.get("result", {}).get("targetId")
            if not target_id:
                raise MuseGenerationError("Chromium 未返回独立页面 ID")
            ws_url = f"ws://127.0.0.1:{self.cfg.cdp_port}/devtools/page/{target_id}"
            page = CDP(ws_url, timeout=180)
            page.send("Network.enable")
            _apply_traffic_saver(page, mode="normal")
            page.send("Page.enable")
            page.send("Runtime.enable")
            page.send("Browser.setDownloadBehavior", {
                "behavior": "allow", "downloadPath": self._new_download_dir(),
                "browserContextId": ctx_id,
            })
            return page
        except Exception:
            if page:
                try:
                    page.close()
                except Exception:
                    pass
            self._close_page()
            error = MuseProxyError if proxy else MuseGenerationError
            raise error("无法创建该账号的独立浏览器会话；未回退共享标签页或直连") from None

    @staticmethod
    def _harvest_response_cookies(resp, cur_cookies: dict, cur_exp: dict,
                                  ignore_deletions: bool = False) -> bool:
        """按原始 Set-Cookie 顺序提取轮换 Cookie（兼容同响应先 Max-Age=0 清旧域再下发新值，及测试桩 CookieJar）。"""
        from email.utils import parsedate_to_datetime
        from http.cookies import SimpleCookie
        from store import EPHEMERAL_AUTH_COOKIES

        rotated = False
        raw_list: list[str] = []
        raw_obj = getattr(resp, "raw", None)
        raw_headers = getattr(raw_obj, "headers", None)
        if raw_headers is not None:
            if hasattr(raw_headers, "getlist"):
                raw_list = list(raw_headers.getlist("Set-Cookie") or [])
            elif hasattr(raw_headers, "get_all"):
                raw_list = list(raw_headers.get_all("Set-Cookie") or [])

        if raw_list:
            now_ts = int(time.time())
            for header in raw_list:
                sc = SimpleCookie()
                try:
                    sc.load(header)
                except Exception:
                    continue
                for name, morsel in sc.items():
                    val = morsel.value
                    max_age = str(morsel["max-age"] or "").strip()
                    expires_raw = str(morsel["expires"] or "").strip()
                    is_delete = (
                        val == ""
                        or max_age == "0"
                        or (max_age.lstrip("-").isdigit() and int(max_age) <= 0)
                    )
                    if is_delete:
                        if not ignore_deletions:
                            cur_cookies.pop(name, None)
                            cur_exp.pop(name, None)
                        continue
                    if cur_cookies.get(name) != val and name not in EPHEMERAL_AUTH_COOKIES:
                        rotated = True
                    cur_cookies[name] = val
                    exp_ts = None
                    if max_age.isdigit():
                        exp_ts = now_ts + int(max_age)
                    elif expires_raw:
                        try:
                            exp_ts = int(parsedate_to_datetime(expires_raw).timestamp())
                        except Exception:
                            exp_ts = None
                    if exp_ts and exp_ts > 0:
                        cur_exp[name] = exp_ts
            return rotated

        for c in (getattr(resp, "cookies", None) or []):
            if getattr(c, "value", None):
                if cur_cookies.get(c.name) != c.value and c.name not in EPHEMERAL_AUTH_COOKIES:
                    rotated = True
                cur_cookies[c.name] = c.value
            if getattr(c, "expires", None):
                cur_exp[c.name] = int(float(c.expires))
        return rotated

    @staticmethod
    def needs_one_tap_renewal(cookies: dict | None,
                              expires: dict | None = None,
                              now: float | None = None) -> bool:
        from store import needs_one_tap_renewal as _needs
        return _needs(cookies, expires, now)

    @staticmethod
    def _renew_one_tap_with_proxy(cookies: dict, expires: dict | None,
                                  proxy: dict | None, proxy_options: dict) -> dict:
        """通过 muse.ai 原生 One-Tap 协议静默续签 hatch_sess (+30d) / __Host-hatch_one_tap (+90d) / device (+30d)。"""
        import requests
        from store import EPHEMERAL_AUTH_COOKIES, ONE_TAP_COOKIE, clean_auth_cookies

        base_cookies, base_exp = clean_auth_cookies(cookies, expires)
        if not base_cookies.get(ONE_TAP_COOKIE):
            raise MuseAuthError("账号缺少 __Host-hatch_one_tap 免密凭据，无法自动免密续签")

        # 构造未登录态握手 Cookie 罐（剥离旧 hatch_sess / hatch_vml，保留 __Host-hatch_one_tap / device / datr）
        flow_jar = {k: v for k, v in base_cookies.items() if k not in ("hatch_sess", "hatch_vml")}
        flow_exp = {k: v for k, v in base_exp.items() if k in flow_jar}

        base_headers = {
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/135.0.0.0 Safari/537.36",
            "Accept": "*/*",
            "Content-Type": "application/json",
            "Origin": "https://muse.ai",
            "Referer": "https://muse.ai/login",
            "Sec-Fetch-Site": "same-origin",
            "Sec-Fetch-Mode": "cors",
            "Sec-Fetch-Dest": "empty",
        }

        def _post_native(endpoint: str, payload: dict, csrf_token: str | None = None, timeout: int = 15):
            hdrs = dict(base_headers)
            if csrf_token:
                hdrs["X-Hatch-CSRF-Token"] = csrf_token
            hdrs["Cookie"] = "; ".join(f"{k}={v}" for k, v in flow_jar.items() if v)
            try:
                resp = requests.post(
                    f"https://muse.ai/api/auth/native/{endpoint}",
                    headers=hdrs,
                    data=json.dumps(payload),
                    timeout=timeout,
                    allow_redirects=False,
                    **proxy_options,
                )
            except requests.RequestException as exc:
                if proxy:
                    raise MuseProxyError(
                        f"账号代理请求 One-Tap /{endpoint} 失败 ({type(exc).__name__})；未回退直连") from None
                raise MuseGenerationError(
                    f"One-Tap /{endpoint} 网络请求失败 ({type(exc).__name__})") from None
            if proxy and resp.status_code == 407:
                raise MuseProxyError("账号代理认证失败 (HTTP 407)，One-Tap 免密续签中止")
            MuseEngine._harvest_response_cookies(resp, flow_jar, flow_exp)
            return resp

        r_restart = _post_native("restart", {})
        if r_restart.status_code not in (200, 201):
            raise MuseGenerationError(f"One-Tap /restart 返回 HTTP {r_restart.status_code}")
        try:
            j_restart = r_restart.json()
        except ValueError:
            raise MuseGenerationError("One-Tap /restart 返回非 JSON") from None
        csrf = j_restart.get("csrf_token") if isinstance(j_restart, dict) else None
        if not isinstance(csrf, str) or not csrf:
            raise MuseGenerationError("One-Tap /restart 未返回有效 csrf_token")

        saved_accounts = j_restart.get("saved_accounts") if isinstance(j_restart, dict) else None
        if not isinstance(saved_accounts, list) or not saved_accounts:
            r_saved = _post_native("saved-accounts", {}, csrf_token=csrf)
            if r_saved.status_code != 200:
                raise MuseGenerationError(f"One-Tap /saved-accounts 返回 HTTP {r_saved.status_code}")
            try:
                j_saved = r_saved.json()
            except ValueError:
                raise MuseGenerationError("One-Tap /saved-accounts 返回非 JSON") from None
            saved_accounts = j_saved.get("saved_accounts") if isinstance(j_saved, dict) else None

        candidate = next(
            (item for item in (saved_accounts or [])
             if isinstance(item, dict)
             and isinstance(item.get("saved_account_id"), str)
             and item["saved_account_id"]
             and item.get("one_tap_available", True) is not False),
            None,
        )
        if not candidate:
            raise MuseAuthError("One-Tap 免密卡片不可用或已失效，请在官网重新登录一次")

        r_login = _post_native(
            "one-tap-login",
            {"saved_account_id": candidate["saved_account_id"], "security_key_related_origins": False},
            csrf_token=csrf,
            timeout=20,
        )
        if r_login.status_code not in (200, 201, 302, 303):
            raise MuseAuthError(f"One-Tap 免密续签被拒 (HTTP {r_login.status_code})")
        if r_login.status_code in (200, 201):
            try:
                j_login = r_login.json()
            except ValueError:
                j_login = {}
            if isinstance(j_login, dict):
                if j_login.get("one_tap") == "unavailable":
                    raise MuseAuthError(f"One-Tap 免密续签不可用 ({j_login.get('reason') or 'unavailable'})")
                if j_login.get("registration_state") == "two_factor_required":
                    raise MuseAuthError("One-Tap 免密续签需二次验证 (2FA)")
                if j_login.get("reactivation_required") is True:
                    raise MuseAuthError("账号需在官网确认重新激活 (reactivation_required)")

        if not flow_jar.get("hatch_sess"):
            raise MuseAuthError("One-Tap 免密续签未下发新 hatch_sess")

        merged_cookies = {
            **{k: v for k, v in base_cookies.items() if k not in EPHEMERAL_AUTH_COOKIES},
            **{k: v for k, v in flow_jar.items() if v and k not in EPHEMERAL_AUTH_COOKIES},
        }
        merged_exp = {
            **{k: v for k, v in base_exp.items() if k not in EPHEMERAL_AUTH_COOKIES},
            **{k: v for k, v in flow_exp.items() if k not in EPHEMERAL_AUTH_COOKIES},
        }
        merged_cookies, merged_exp = clean_auth_cookies(merged_cookies, merged_exp)
        return {
            "ok": True,
            "one_tap_renewed": True,
            "cookies": merged_cookies,
            "cookies_exp": merged_exp,
            "display_label": candidate.get("display_label"),
        }

    @staticmethod
    def renew_one_tap_http(cookies: dict, expires: dict | None = None,
                           proxy: dict | None = None) -> dict:
        """独立调用 One-Tap 静默免密续签（严格遵循账号独立代理上下文）。"""
        with request_proxy_context(proxy) as proxy_options:
            return MuseEngine._renew_one_tap_with_proxy(cookies, expires, proxy, proxy_options)

    @staticmethod
    def renew_session_http(cookies: dict, expires: dict | None = None,
                           wake_vm: bool = True, proxy: dict | None = None,
                           allow_one_tap: bool = True) -> dict:
        """双层静默保活续签：
        1. 当 hatch_sess(<15d) / device(<15d) / one_tap(<30d) 进入续签窗口，或 /api/session 返回 401 时，
           自动调用原生 One-Tap 免密协议续签 hatch_sess (+30d) 与 __Host-hatch_one_tap (+90d)；
        2. 调用 muse.ai/api/session 续签 hatch_vml (+48h)，并按需调用 /api/hatch/vm/wake 唤醒工作区 VM。"""
        import requests
        from store import EPHEMERAL_AUTH_COOKIES, ONE_TAP_COOKIE, clean_auth_cookies

        with request_proxy_context(proxy) as proxy_options:
            cur_cookies, cur_exp = clean_auth_cookies(cookies, expires)
            one_tap_renewed = False
            one_tap_pruned = False
            one_tap_attempted = False

            if allow_one_tap and MuseEngine.needs_one_tap_renewal(cur_cookies, cur_exp):
                one_tap_attempted = True
                try:
                    ot_res = MuseEngine._renew_one_tap_with_proxy(
                        cur_cookies, cur_exp, proxy, proxy_options)
                    cur_cookies = ot_res["cookies"]
                    cur_exp = ot_res["cookies_exp"]
                    one_tap_renewed = True
                    log.info("【One-Tap 免密续签】已自动续签 30 天 hatch_sess 与 90 天 one_tap (%s)",
                             ot_res.get("display_label") or "ok")
                except MuseProxyError:
                    raise
                except MuseAuthError as ot_auth_exc:
                    # 免密凭据本身已被上游判定失效（如 invalidNonce / 2FA / 无可用卡片），剔除死令牌避免每 15 分钟重复空刷
                    cur_cookies.pop(ONE_TAP_COOKIE, None)
                    cur_exp.pop(ONE_TAP_COOKIE, None)
                    one_tap_pruned = True
                    if not cur_cookies.get("hatch_sess"):
                        raise
                    log.warning("【One-Tap 预续签】免密令牌已失效并自动剔除，继续使用现有 hatch_sess: %s", ot_auth_exc)
                except Exception as ot_exc:
                    if not cur_cookies.get("hatch_sess"):
                        raise
                    log.warning("【One-Tap 预续签】免密刷新未成功，继续使用现有 hatch_sess 检测: %s", ot_exc)

            def _fetch_session():
                hdrs = {
                    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/135.0.0.0 Safari/537.36",
                    "Origin": "https://muse.ai",
                    "Referer": "https://muse.ai/thread/new",
                    "Sec-Fetch-Site": "same-origin",
                    "Sec-Fetch-Mode": "cors",
                    "Sec-Fetch-Dest": "empty",
                    "Cookie": "; ".join(f"{k}={v}" for k, v in cur_cookies.items()
                                        if v and k not in EPHEMERAL_AUTH_COOKIES),
                }
                try:
                    return hdrs, requests.get("https://muse.ai/api/session", headers=hdrs,
                                              timeout=12, allow_redirects=False, **proxy_options)
                except requests.RequestException as exc:
                    # 不回显请求内容：异常可能包含带凭据的代理 URL。
                    if proxy:
                        raise MuseProxyError(
                            f"账号代理请求失败 ({type(exc).__name__})；请检查代理连接或认证，未回退直连") from None
                    raise MuseGenerationError(
                        f"/api/session 网络请求失败 ({type(exc).__name__})；请检查服务器网络/代理后重试") from None

            headers, r = _fetch_session()
            if proxy and r.status_code == 407:
                raise MuseProxyError("账号代理认证失败 (HTTP 407)，请检查代理用户名和密码")

            # 被动自愈：hatch_sess 已满 30 天过期返回 401 时，若持有 __Host-hatch_one_tap 立即静默免密重登一次
            if r.status_code == 401 and allow_one_tap and not one_tap_attempted and cur_cookies.get(ONE_TAP_COOKIE):
                one_tap_attempted = True
                try:
                    ot_res = MuseEngine._renew_one_tap_with_proxy(
                        cur_cookies, cur_exp, proxy, proxy_options)
                    cur_cookies = ot_res["cookies"]
                    cur_exp = ot_res["cookies_exp"]
                    one_tap_renewed = True
                    log.info("【One-Tap 401 自愈】账号 hatch_sess 已过期，免密自动重登成功 (%s)",
                             ot_res.get("display_label") or "ok")
                    headers, r = _fetch_session()
                    if proxy and r.status_code == 407:
                        raise MuseProxyError("账号代理认证失败 (HTTP 407)，请检查代理用户名和密码")
                except MuseProxyError:
                    raise
                except Exception as ot_exc:
                    log.warning("【One-Tap 401 自愈】免密重登未通过: %s", ot_exc)

            if r.status_code == 401:
                raise MuseAuthError("会话认证失败 (/api/session HTTP 401)，请在官网确认登录后重新导入 cookie")
            if r.status_code != 200:
                hint = ("访问被拒绝，请检查服务器出口/地区/访问限制；不能据此判定 Cookie 失效"
                        if r.status_code == 403 else "上游请求未成功，请稍后重试并检查服务器网络")
                raise MuseGenerationError(f"/api/session HTTP {r.status_code}：{hint}")
            try:
                sj = r.json()
            except ValueError:
                raise MuseGenerationError("/api/session HTTP 200 返回非 JSON；会话状态未确认") from None
            if not isinstance(sj, dict):
                raise MuseGenerationError("/api/session HTTP 200 未返回 assigned 会话；请在官网检查账号/工作区状态")
            # A genuine session answer may rotate credentials even when no workspace is
            # assigned. Harvest Set-Cookie before evaluating the workspace status.
            rotated = MuseEngine._harvest_response_cookies(
                r, cur_cookies, cur_exp, ignore_deletions=True) or one_tap_renewed or one_tap_pruned
            cur_cookies, cur_exp = clean_auth_cookies(cur_cookies, cur_exp)
            if sj.get("status") != "assigned":
                status = sj.get("status")
                raise MuseSessionUnavailable(
                    f"/api/session HTTP 200 未返回 assigned 会话（status={status}）；"
                    f"工作区暂未分配，已保留 muse.ai 轮换下发的新 cookie",
                    cur_cookies, cur_exp, rotated)
            vm_id = sj.get("vm_id")
            vm_state = sj.get("vm_state")
            wake_ok = False
            wake_requested = False
            if wake_vm and vm_id and vm_state != "DISABLED":
                try:
                    headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in cur_cookies.items() if v)
                    rw = requests.post("https://muse.ai/api/hatch/vm/wake", headers=headers, json={
                        "vm_id": vm_id,
                        "retry_count": 0,
                        "connect_attempt_id": str(uuid.uuid4()),
                    }, timeout=8, allow_redirects=False, **proxy_options)
                    if proxy and rw.status_code == 407:
                        raise MuseProxyError("账号代理认证失败 (HTTP 407)，未完成 VM 唤醒")
                    wake_requested = rw.status_code == 200
                    MuseEngine._harvest_response_cookies(
                        rw, cur_cookies, cur_exp, ignore_deletions=True)
                    headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in cur_cookies.items() if v)
                    if wake_requested:
                        # HTTP 200 acknowledges the request; only session state confirms the VM woke.
                        verify = requests.get("https://muse.ai/api/session", headers=headers,
                                              timeout=12, allow_redirects=False, **proxy_options)
                        if proxy and verify.status_code == 407:
                            raise MuseProxyError("账号代理认证失败 (HTTP 407)，未完成 VM 状态确认")
                        MuseEngine._harvest_response_cookies(
                            verify, cur_cookies, cur_exp, ignore_deletions=True)
                        if verify.status_code == 200:
                            verified_session = verify.json()
                            if isinstance(verified_session, dict) and verified_session.get("status") == "assigned":
                                vm_state = verified_session.get("vm_state") or vm_state
                                wake_ok = vm_state == "RUNNING"
                except MuseProxyError:
                    raise
                except requests.RequestException as exc:
                    if proxy:
                        raise MuseProxyError(
                            f"经账号代理唤醒或确认 VM 失败 ({type(exc).__name__})；未回退直连") from None
                except Exception:
                    pass
            cur_cookies, cur_exp = clean_auth_cookies(cur_cookies, cur_exp)
            return {
                "ok": sj.get("status") == "assigned",
                "status": sj.get("status"),
                "vm_id": vm_id,
                "vm_state": vm_state,
                "wake_ok": wake_ok,
                "wake_requested": wake_requested,
                "one_tap_renewed": one_tap_renewed,
                "cookies": cur_cookies,
                "cookies_exp": cur_exp,
            }

    def _apply_cookies(self, page: CDP, cookies: dict, expires: dict | None = None):
        """注入 cookie。彻底清空旧账号 cookie 保证隔离；__Host- 前缀按 RFC 注入无 domain 主机级凭据；未知 expires 不伪造 7 天有效期。"""
        from store import EPHEMERAL_AUTH_COOKIES
        try:
            page.send("Network.clearBrowserCookies")
        except Exception:
            pass
        now = time.time()
        for name, value in cookies.items():
            if not value or name in EPHEMERAL_AUTH_COOKIES:
                continue
            exp = (expires or {}).get(name)
            exp_val = None
            if exp:
                try:
                    raw_exp = float(exp)
                    if raw_exp > 0:
                        exp_val = raw_exp if raw_exp > now + 300 else (now + 300)
                except (TypeError, ValueError):
                    exp_val = None
            if name.startswith("__Host-"):
                params = {
                    "name": name,
                    "value": value,
                    "url": "https://muse.ai/",
                    "path": "/",
                    "secure": True,
                    "httpOnly": True,
                    "sameSite": "Strict",
                }
                if exp_val is not None:
                    params["expires"] = exp_val
                try:
                    page.send("Network.setCookie", params)
                except Exception:  # noqa: BLE001
                    pass
                continue
            for dom in (".muse.ai", "muse.ai"):
                params = {
                    "name": name,
                    "value": value,
                    "domain": dom,
                    "path": "/",
                    "secure": True,
                }
                if exp_val is not None:
                    params["expires"] = exp_val
                try:
                    page.send("Network.setCookie", params)
                except Exception:  # noqa: BLE001
                    pass

    def read_cookies(self) -> dict[str, dict]:
        """从当前页面读回 cookie（**包含 httpOnly**，这是网页 JS 做不到的）。

        返回 {name: {"value":..., "expires": unix秒 或 -1}}。
        用途：muse.ai 在访问时会续期部分 cookie，生成完读回来写进账号池，
        账号就不容易过期。
        """
        if not self.page:
            return {}
        try:
            msg = self.page.send("Network.getCookies",
                                 {"urls": [self.cfg.site_url]}, timeout=20)
        except Exception:  # noqa: BLE001
            return {}
        out: dict[str, dict] = {}
        for c in (msg.get("result", {}).get("cookies") or []):
            name = c.get("name")
            if not name:
                continue
            try:
                exp = int(float(c.get("expires", -1)))
            except (TypeError, ValueError):
                exp = -1
            out[name] = {"value": c.get("value", ""), "expires": exp}
        return out

    def _wait_ws_ready(self, page: CDP, timeout: float = 15.0) -> bool:
        """等待 muse.ai 页面完成 React hydration 且不再处于 Connecting... 状态。"""
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                st = page.js("""(function(){
                    if (document.readyState !== 'complete') return 'loading';
                    if (!document.querySelector('textarea')) return 'no-ta';
                    var h = document.querySelector('[data-hatch-shell-hydration-state]');
                    if (h && h.getAttribute('data-hatch-shell-hydration-state') !== 'hydrated') return 'hydrating';
                    var b = document.body ? (document.body.innerText || '') : '';
                    if (b.indexOf('Connecting...') !== -1) return 'connecting';
                    // Empty composers may not render Send until text has been entered.
                    if (document.querySelector('textarea').disabled) return 'input-disabled';
                    return 'ready';
                })()""")
                if st == "ready":
                    return True
            except Exception:
                pass
            time.sleep(0.1)
        return False

    def reset_thread(self, for_chat: bool = False):
        """关闭残留弹窗并确保处于干净会话且 WebSocket 已就绪。
        对于纯文本对话（for_chat=True），若当前热页面无附件、无卡死且气泡数较少，直接复用现有热连接以实现 2s 级秒回。"""
        if not self.page:
            return
        try:
            needs_nav = self.page.js("""(function(forChat){
                var d = document.querySelector('[role="dialog"]');
                if (d) {
                    // 优先点明确的关闭按钮；视频查看器里第一个按钮可能是「下载」，不能盲点
                    var c = d.querySelector('button[aria-label*="close" i], button[aria-label*="关闭"], [data-testid*="close" i]');
                    if (c) c.click();
                    else if (d.querySelector('video')) {
                        var t = document.activeElement || document.body;
                        t.dispatchEvent(new KeyboardEvent('keydown', {key:'Escape', code:'Escape', keyCode:27, which:27, bubbles:true, cancelable:true}));
                    } else {
                        var b = d.querySelector('button');
                        if (b) b.click();
                    }
                }
                var scope = document.querySelector('main,[class*="chat-scroll"],[class*="hatch-chat-scroll"]') || document.body;
                var bubbleCount = scope ? scope.querySelectorAll('div[class*="hatch-chat-groupable-bubble"]').length : 0;
                var hasAtts = document.querySelectorAll('[data-testid^="hatch-chat-attachment-presentation-"]').length > 0;
                var hasStop = !!(document.querySelector('[data-testid="hatch-composer-stop-button"]')
                    || document.querySelector('button[aria-label*="Stop" i]')
                    || document.querySelector('button[aria-label*="停止"]'));
                var bodyTxt = document.body ? (document.body.innerText || '') : '';
                var hasStuck = bodyTxt.indexOf('Still sending') !== -1 || bodyTxt.indexOf('Connecting...') !== -1;
                if (hasStop || hasStuck || hasAtts) return true;
                if (forChat) {
                    return bubbleCount >= 24;
                }
                return (window.location.pathname !== '/thread/new') || bubbleCount > 0;
            })(%s)""" % ("true" if for_chat else "false"))
            if needs_nav:
                self.page.send("Page.navigate", {"url": "https://muse.ai/thread/new"})
                t_end = time.time() + 10.0
                while time.time() < t_end:
                    time.sleep(0.08)
                    ready = self.page.js("""(function(){
                        return document.readyState === 'complete'
                            && !!document.querySelector('textarea')
                            && document.querySelectorAll('div[class*="hatch-chat-groupable-bubble"]').length === 0;
                    })()""")
                    if ready:
                        break
                self._wait_ws_ready(self.page, timeout=12.0)
        except Exception:
            pass

    # Set by the app: persist cookies that muse.ai rotated during an engine-side renewal.
    cookie_sink = None

    def _report_rotated_cookies(self, account_id, cookies: dict, expires: dict | None):
        sink = self.cookie_sink
        if not (sink and account_id and cookies):
            return
        try:
            sink(account_id, dict(cookies), dict(expires or {}))
        except Exception as e:  # noqa: BLE001
            log.warning("保存轮换后的 cookie 失败 %s: %s", account_id, e)

    def _apply_account_fingerprint(self, page, account_id: str | None, proxy: dict | None = None):
        """为该账号应用持久化的独立浏览器指纹（UA/Client Hints、视口、时区、语言、注入脚本）。

        传入 proxy 时，档案时区会按该代理出口 IP 所在地对齐（带缓存，失败沿用原时区）。
        """
        if not fingerprint.fingerprint_enabled(self.cfg):
            return None
        try:
            profile = fingerprint.get_profile(self.cfg, account_id, proxy=proxy)
            fingerprint.apply_to_page(page, profile)
            return profile
        except Exception as e:  # noqa: BLE001
            log.warning("应用账号指纹失败（%s），本次不应用指纹覆盖", type(e).__name__)
            return None

    def ensure_page(self, cookies: dict, expires: dict | None = None, account_id: str | None = None):
        resolver = getattr(self, "proxy_resolver", None)
        local = self._ensure_local()
        # A lease snapshots routing; a concurrent config edit must never change its exit.
        proxy = copy.deepcopy(local.proxy_snapshot if hasattr(local, "proxy_snapshot")
                              else resolver(account_id) if resolver and account_id else None)
        if (self.page is not None
                and getattr(self._ensure_local(), "proxy_config", None) == proxy
                and (account_id is None or getattr(self, "current_acc_id", None) == account_id)):
            try:
                if self.page.js("!!document.querySelector('textarea')") and self._wait_ws_ready(self.page, timeout=8.0):
                    return self.page
            except Exception:
                pass
        self._close_page()
        # 仅当距离上次 HTTP 续签超过 10 分钟时才在主链路调用 /api/session，避免每次切号重复阻塞
        last_map = getattr(self, "_last_http_renew", None)
        if last_map is None:
            last_map = {}
            self._last_http_renew = last_map
        now_ts = time.time()
        if not account_id or (now_ts - last_map.get(account_id, 0) > 600):
            try:
                renewed = self.renew_session_http(cookies, expires, wake_vm=True,
                                                  **({"proxy": proxy} if proxy else {}))
                if renewed.get("cookies"):
                    cookies = renewed["cookies"]
                if renewed.get("cookies_exp"):
                    expires = renewed["cookies_exp"]
                if account_id:
                    last_map[account_id] = now_ts
            except (MuseAuthError, MuseProxyError):
                raise
            except MuseSessionUnavailable as e:
                if e.cookies:
                    cookies = e.cookies
                    expires = e.cookies_exp or expires
                    if e.rotated:
                        self._report_rotated_cookies(account_id, cookies, expires)
                if account_id:
                    last_map[account_id] = now_ts
                log.warning("预续签 /api/session 未分配工作区（继续用%s cookie 加载页面）: %s",
                            "轮换后的新" if e.rotated else "现有", e)
            except Exception as e:
                log.warning("预续签 /api/session 失败（继续尝试浏览器加载）: %s", e)

        page = self._open_page(proxy=proxy) if proxy else self._open_page()
        self.page = page  # Cleanup must also own pages that never become ready.
        self._ensure_local().proxy_config = proxy
        # 指纹覆盖必须在首次 Page.navigate 之前注入，且在该账号独立 BrowserContext 的页面会话上生效
        self._apply_account_fingerprint(page, account_id, proxy=proxy)
        self._apply_cookies(page, cookies, expires)
        page.send("Page.navigate", {"url": "https://muse.ai/thread/new"})
        _raw_lw = getattr(self.cfg, "login_wait", None)
        login_wait = 60.0 if _raw_lw is None else float(_raw_lw)
        try:
            first_nav_cap = max(8.0, float(os.environ.get("MUSE2API_FIRST_NAV_WAIT", "12") or "12"))
        except ValueError:
            first_nav_cap = 12.0
        if login_wait > 20.0:
            first_wait = min(first_nav_cap, login_wait * 0.5)
            if self._wait_ws_ready(page, timeout=first_wait):
                self.current_acc_id = account_id
                self.maybe_auto_redeem_invite(account_id)
                return page
            try:
                early_body = (page.js("document.body ? document.body.innerText.slice(0,1200) : ''") or "").lower()
            except Exception:
                early_body = ""
            fast_fail = (
                (proxy and re.search(r"err_(?:proxy|tunnel)|proxy authentication|代理认证失败", early_body, re.I))
                or re.search(r"log in|sign in|create an account|登录|use another account", early_body)
            )
            if not fast_fail:
                rest_wait = max(15.0, login_wait - first_wait)
                log.warning("muse.ai 首轮导航 %.0fs 未就绪，正在重发 Page.navigate（剩余预算 %.0fs）...",
                            first_wait, rest_wait)
                try:
                    page.send("Page.navigate", {"url": "https://muse.ai/thread/new"})
                except Exception:
                    pass
                if self._wait_ws_ready(page, timeout=rest_wait):
                    self.current_acc_id = account_id
                    self.maybe_auto_redeem_invite(account_id)
                    return page
        elif self._wait_ws_ready(page, timeout=login_wait):
            self.current_acc_id = account_id
            self.maybe_auto_redeem_invite(account_id)
            return page
        try:
            body = (page.js("document.body ? document.body.innerText.slice(0,1200) : ''") or "").lower()
        except Exception:
            body = ""
        # 邀请码门槛页可能没有聊天输入框：开启自动兑换时先尝试兑换一次，成功后再等待页面就绪
        auto = self.maybe_auto_redeem_invite(account_id) if self.auto_redeem_enabled() else None
        if auto and auto.get("outcome") == "success":
            try:
                page.send("Page.navigate", {"url": "https://muse.ai/thread/new"})
            except Exception:
                pass
            if self._wait_ws_ready(page, timeout=15.0):
                self.current_acc_id = account_id
                return page
        self._close_page()
        if proxy and re.search(r"err_(?:proxy|tunnel)|proxy authentication|代理认证失败", body, re.I):
            raise MuseProxyError("账号代理浏览器连接失败，请检查节点或认证；未回退直连")
        if "connecting..." in body:
            raise MuseGenerationError("页面网关连接超时 (Connecting...)，正在自动切换账号")
        # Distinguish an expired session from a page that never became ready.
        if re.search(r"log in|sign in|create an account|登录|use another account", body):
            raise MuseAuthError("此账号的 Muse 页面要求重新登录，无法据此判断是否受限；"
                                "请用浏览器扩展重新导入 cookie")
        raise MuseGenerationError("muse.ai 页面加载超时（未出现聊天输入框），请检查服务器网络后重试；未确认会话失效")

    def close_current_page(self):
        """显式释放当前线程所持有的页面和隔离上下文。"""
        self._close_page()

    def refresh(self, cookies: dict, expires: dict | None = None, account_id: str | None = None):
        self._close_page()
        return self.ensure_page(cookies, expires, account_id=account_id)

    # ---------------- 额度查询（Settings 面板） ----------------
    # muse.ai 的额度在底部 Settings 菜单 → Settings 项 → 设置面板的
    # General → Usage 区块里，形如：
    #   Free plan
    #   Weekly limit resets on Sep 30
    #   1% used
    #   Additional tokens / Never expires / 0% used (2B tokens left)
    def _click_point(self, x: int, y: int):
        for t in ("mousePressed", "mouseReleased"):
            self.page.send("Input.dispatchMouseEvent",
                           {"type": t, "x": x, "y": y,
                            "button": "left", "clickCount": 1})

    _CLICK_JS = (
        "(function(){var sel=%s;"
        "var b=[...document.querySelectorAll(sel)]"
        ".filter(function(x){return x.offsetParent!==null;})[0];"
        "if(!b)return null;var r=b.getBoundingClientRect();"
        "return JSON.stringify({x:Math.round(r.x+r.width/2),"
        "y:Math.round(r.y+r.height/2)});})()")

    _QUOTA_SETTINGS_JS = r"""(() => {
        const visible = e => e.getClientRects().length > 0
            && getComputedStyle(e).visibility !== 'hidden';
        const labels = ['Settings', '設定', '设置'];
        const b = [...document.querySelectorAll('[data-testid="hatch-dock-more"]')].find(visible)
            || [...document.querySelectorAll('button,[role=button]')].find(e =>
                visible(e) && labels.includes((e.getAttribute('aria-label') || '').trim()));
        if (!b) return null;
        const r = b.getBoundingClientRect();
        return JSON.stringify({x:Math.round(r.x+r.width/2),y:Math.round(r.y+r.height/2)});
    })()"""

    _QUOTA_MENU_JS = r"""(() => {
        const visible = e => e.getClientRects().length > 0
            && getComputedStyle(e).visibility !== 'hidden';
        const labels = ['Settings', '設定', '设置'];
        const exact = e => labels.includes((e.textContent || '').trim());
        // Menu items include a shortcut suffix (for example 設定Ctrl+,).
        const b = [...document.querySelectorAll('[role=menuitem]')].find(e =>
            visible(e) && (exact(e) || [...e.querySelectorAll('span,div')].some(exact)))
            || [...document.querySelectorAll('[role=menu] button,[role=menu] span,[role=menu] div')]
                .find(e => visible(e) && exact(e));
        if (!b) return null;
        const r = b.getBoundingClientRect();
        return JSON.stringify({x:Math.round(r.x+r.width/2),y:Math.round(r.y+r.height/2)});
    })()"""

    _QUOTA_DIALOG_JS = r"""(() => {
        const d = [...document.querySelectorAll('[role=dialog],[aria-modal=true]')]
            .find(e => e.getClientRects().length > 0 && getComputedStyle(e).visibility !== 'hidden');
        return d ? (d.innerText || '') : '';
    })()"""

    def _quota_click(self, expr: str, error: str, timeout: float = 8.0):
        deadline = time.monotonic() + timeout
        while True:
            raw = self.page.js(expr)
            if raw:
                pt = json.loads(raw)
                self._click_point(pt['x'], pt['y'])
                return
            if time.monotonic() >= deadline:
                raise MuseGenerationError(error)
            time.sleep(0.15)

    def _dismiss_quota_ui(self):
        # A failed lookup can leave a menu open; clean up menus and dialogs.
        for _ in range(2):
            for typ in ('keyDown', 'keyUp'):
                self.page.send('Input.dispatchKeyEvent',
                               {'type': typ, 'key': 'Escape', 'code': 'Escape',
                                'windowsVirtualKeyCode': 27, 'nativeVirtualKeyCode': 27})
            time.sleep(0.1)  # Let the UI finish closing before the next interaction.

    def quota(self, cookies: dict, expires: dict | None = None,
              account_id: str | None = None) -> dict:
        """Read one account's quota in a fresh, disposable browser context."""
        # Muse's Settings menu can remain in a half-closed React state after a read.
        # A disposable context is slower, but prevents consecutive reads from
        # inheriting stale UI and keeps account cookies strictly isolated.
        self._close_page()
        try:
            self.ensure_page(cookies, expires, account_id=account_id)
            self._quota_click(self._QUOTA_SETTINGS_JS, '找不到设置入口（Settings／設定／设置）')
            self._quota_click(self._QUOTA_MENU_JS, '设置菜单未出现可识别的设置项')
            deadline = time.monotonic() + 12.0
            while True:
                parsed = self._parse_quota(self.page.js(self._QUOTA_DIALOG_JS) or '')
                if parsed['found']:
                    return parsed
                if time.monotonic() >= deadline:
                    raise MuseGenerationError('额度面板未读到有效用量；旧缓存未覆盖')
                time.sleep(0.2)
        finally:
            self._close_page()

    @staticmethod
    def _parse_quota(txt: str) -> dict:
        """Parse English, traditional Chinese and simplified Chinese usage text."""
        normalized = unicodedata.normalize('NFKC', txt or '')
        lines = [ln.strip() for ln in normalized.splitlines() if ln.strip()]
        # Avoid unrelated account/profile text before the Usage section.
        start = next((i + 1 for i, ln in enumerate(lines)
                      if ln.lower() in ('usage', '用量', '使用量')), 0)
        lines = lines[start:]
        end = next((i for i, ln in enumerate(lines)
                    if ln.lower() in ('language', '语言', '語言')), len(lines))
        lines = lines[:end]
        out: dict = {'raw': '\n'.join(lines[:40])}
        for ln in lines:
            if re.fullmatch(r'.{1,60}?(?:\s+plan|計劃|计划|方案)', ln, re.I):
                out['plan'] = ln
                break
        text = '\n'.join(lines)
        reset = re.search(r'Weekly limit resets? on ([^\n]+)', text, re.I)
        if not reset:
            reset = re.search(
                r'(?:每(?:週|周|星期)|週|周)(?:上限|限額|限额|額度|额度)'
                r'(?:會|会|將|将)?(?:於|于|在)\s*([^\n]+?)\s*(?:重設|重置)', text)
        if reset:
            out['weekly_reset'] = reset.group(1).strip()

        extra_at = next((i for i, ln in enumerate(lines) if re.match(
            r'^(?:(?:Additional|Extra)\s+tokens|(?:額外|额外)(?:的)?(?:符元|符記|代幣|代币|令牌|憑證|凭证|tokens))',
            ln, re.I)), len(lines))

        def percentage(line):
            m = re.search(r'(\d+(?:\.\d+)?)\s*%\s*(?:used\b|已(?:使)?用)', line, re.I)
            if not m:
                m = re.search(r'已(?:使)?用\s*(\d+(?:\.\d+)?)\s*%', line)
            if not m:
                return None
            value = float(m.group(1))
            if not 0 <= value <= 100:
                return None
            return int(value) if value.is_integer() else value

        for ln in lines[:extra_at]:
            value = percentage(ln)
            if value is not None:
                out['weekly_used_pct'] = value
                break
        for ln in lines[extra_at:]:
            value = percentage(ln)
            if value is not None:
                out['extra_used_pct'] = value
                left = re.search(r'\(([^)]+)\)', ln)
                if left:
                    out['extra_left'] = left.group(1).strip()
                break
        if re.search(r'Never expires|永不過期|永不过期', text, re.I):
            out['extra_expires'] = 'never'
        # A plan label alone is not a successful quota read. Preserve old cache.
        out['found'] = 'weekly_used_pct' in out
        return out

    # ---------------- 附件（生成结果） ----------------
    _ATT_JS = (
        "(function(){"
        "var list = []; var seen = new Set();"
        "function addEl(el, tid){"
        "  if(!el || seen.has(el)) return;"
        "  seen.add(el);"
        "  if(el.closest('form, [class*=chat-user-bubble], [class*=\"group/msg\"]')) return;"
        "  if(el.closest('[data-testid*=presentation-file]')) return;"
        "  var v = el.querySelector('video') || (el.tagName === 'VIDEO' ? el : null);"
        "  var img = el.querySelector('img') || (el.tagName === 'IMG' ? el : null);"
        "  var isVid = (tid || '').includes('video') || !!v;"
        "  var primary = isVid ? (v || img) : (img || v);"
        "  var src = primary ? (primary.currentSrc || primary.src || '') : '';"
        "  var wrap = el.querySelector('[data-hatch-video-wrapper]');"
        "  var isPresentation = (tid || '').indexOf('hatch-chat-attachment-presentation-') === 0;"
        "  if(!src && !isPresentation) return;"
        "  if(src && seen.has(src)) return;"
        "  if(src) seen.add(src);"
        "  list.push({"
        "    tid: tid || el.getAttribute('data-testid') || (isVid ? 'video' : 'image'),"
        "    hasVideo: !!v,"
        "    hasImg: !!img,"
        "    src: src,"
        "    vSrc: v ? (v.currentSrc || v.src || '') : '',"
        "    iSrc: img ? (img.currentSrc || img.src || '') : '',"
        "    w: primary ? (primary.videoWidth || primary.naturalWidth || 0) : 0,"
        "    h: primary ? (primary.videoHeight || primary.naturalHeight || 0) : 0,"
        "    videoWrapper: !!wrap,"
        "    videoReady: wrap ? (wrap.getAttribute('data-hatch-video-ready') || '') : '',"
        "    label: (wrap || el).getAttribute('aria-label') || ''"
        "  });"
        "}"
        "document.querySelectorAll('[data-testid^=\"hatch-chat-attachment-presentation-\"]').forEach(function(a){ addEl(a, a.getAttribute('data-testid')); });"
        "document.querySelectorAll('div[class*=\"hatch-agent-bubble-bg\"] img, div[class*=\"hatch-agent-bubble-bg\"] video').forEach(function(m){"
        "  var s = m.currentSrc || m.src || '';"
        "  if(s && !s.includes('avatar') && !s.includes('emoji')) addEl(m.parentElement || m, 'agent-media');"
        "});"
        "return JSON.stringify(list);"
        "})()"
    )

    def attachments(self) -> list[dict]:
        try:
            raw = self.page.js(self._ATT_JS)
            return json.loads(raw) if raw else []
        except Exception:  # noqa: BLE001
            return []

    # ---------------- 发送 ----------------
    # 检查「文字真的进了输入框 + Send 按钮真的被渲染出来」。
    # 两个条件缺一不可：Send 按钮只有 React state 里有文字才会渲染 ——
    # 它在，就说明 React 真的收到了输入（不是 DOM value 被改了而已）。
    _SEND_BUTTON_JS = r"""(function(){
        function visible(e){
            return e.getClientRects().length > 0
                && getComputedStyle(e).visibility !== 'hidden';
        }
        var ta = document.activeElement;
        if (!ta || !ta.matches('textarea') || !visible(ta)) {
            ta = Array.from(document.querySelectorAll('textarea')).find(visible);
        }
        if (!ta) return null;
        var label = /^(?:send(?:\s+message)?|发送(?:消息)?|發送(?:訊息)?|傳送(?:訊息)?|送出)$/i;
        var testId = /^(?:hatch-composer-send-button|composer-send-button|send-button)$/i;
        function isSend(b){
            // The Send button itself uses the bg-chat-user-bubble color class.
            // Exclude message containers, not buttons carrying that color token.
            if (!visible(b) || b.closest('aside,nav,[role="navigation"],'
                + 'div[class*="chat-user-bubble"],div[class*="group/msg"],'
                + 'div[class*="hatch-chat-groupable-bubble"]')) return false;
            return label.test((b.getAttribute('aria-label') || '').trim())
                || testId.test((b.getAttribute('data-testid') || '').trim())
                || label.test((b.innerText || '').trim());
        }
        // Search the nearest composer first. Never search the whole document:
        // a history preview may itself contain "send", "Resend" or "Send feedback".
        for (var r = ta.parentElement; r && r !== document.body; r = r.parentElement) {
            var b = Array.from(r.querySelectorAll('button,[role="button"]')).find(isSend);
            if (b) return b;
            if (r.matches('form,main,[role="main"]')) break;
        }
        return null;
    })()"""
    _SEND_DISABLED_JS = (
        "b.disabled || b.matches(':disabled')"
        " || b.getAttribute('aria-disabled') === 'true' || b.closest('[inert]')"
    )
    _SEND_STATE_JS = (
        "(function(){var ta=document.querySelector('textarea');"
        "var b=" + _SEND_BUTTON_JS + ";"
        "return JSON.stringify({v:ta?ta.value:'',btn:b?("
        + _SEND_DISABLED_JS + "?2:1):0});})()"
    )
    _CLICK_SEND_JS = (
        "(function(){var b=" + _SEND_BUTTON_JS + ";"
        "if(!b)return 'no-button';"
        "if(" + _SEND_DISABLED_JS + ")return 'disabled';"
        "b.click();return 'clicked';})()"
    )

    def _send(self, prompt: str):
        # 1. 确保 textarea 滚动到视口中央并获得真实焦点
        try:
            self.page.js("""(function(){
                var ta = document.querySelector('textarea');
                if (ta) {
                    ta.scrollIntoView({block: 'center', inline: 'nearest'});
                    ta.focus();
                }
            })()""")
        except Exception:
            pass
        time.sleep(0.1)

        rect = self.page.js(
            "(function(){var t=document.querySelector('textarea');if(!t)return null;"
            "var r=t.getBoundingClientRect();"
            "return JSON.stringify({x:Math.round(r.left+r.width/2),"
            "y:Math.round(r.top+r.height/2)});})()")
        if not rect:
            raise MuseGenerationError("找不到聊天输入框；请检查页面加载、服务器网络和账号代理，未确认会话失效")
        c = json.loads(rect)
        for t in ("mousePressed", "mouseReleased"):
            self.page.send("Input.dispatchMouseEvent",
                           {"type": t, "x": c["x"], "y": c["y"],
                            "button": "left", "clickCount": 1})
        time.sleep(0.1)

        # 触发 React 18 原型 setter 以及 input/change 事件以同步发送按钮状态
        # （对于 DeepSeek/Codex 等 100KB+ 超长上下文，直接走原型 setter 仅需 <1s，避免 Input.insertText 逐字注入卡死）
        _SETTER_JS = (
            "(function(t){var ta=document.querySelector('textarea');"
            "if(!ta) return 0;"
            "ta.focus();"
            "var s=Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype,'value').set;"
            "s.call(ta,t);"
            "ta.dispatchEvent(new Event('input',{bubbles:true}));"
            "ta.dispatchEvent(new Event('change',{bubbles:true}));"
            "return (ta.value||'').length;})(%s)")
        val_len = self.page.js(_SETTER_JS % json.dumps(prompt)) or 0
        if not val_len and len(prompt) < 500:
            self.page.send("Input.insertText", {"text": prompt})
            self.page.js(_SETTER_JS % json.dumps(prompt))

        # 等待发送按钮就绪并点击
        clicked = "no-button"
        t_deadline = time.time() + 3.0
        while time.time() < t_deadline:
            res = self._click_send()
            if res == "clicked":
                clicked = "clicked"
                break
            time.sleep(0.08)

        if clicked != "clicked":
            # 兜底：Ctrl+Enter 或普通 Enter
            for combo in ({"modifiers": 1}, {}):
                for t in ("keyDown", "char", "keyUp"):
                    params = {"type": t, "key": "Enter", "code": "Enter",
                              "windowsVirtualKeyCode": 13, "nativeVirtualKeyCode": 13,
                              "modifiers": combo.get("modifiers", 0)}
                    if t == "char":
                        params["text"] = "\r"
                        params["unmodifiedText"] = "\r"
                    self.page.send("Input.dispatchKeyEvent", params)
                time.sleep(1.0)
                try:
                    if self.page.js("!(document.querySelector('textarea')||{value:''}).value"):
                        clicked = "enter-sent"
                        break
                except Exception:
                    pass
        time.sleep(0.3)
        return clicked

    def _composer_unsent(self) -> str:
        """输入框里还留着什么（没发出去的附件 / 文字）；空串 = 输入框是空的。读不到时按空处理（不误判）。"""
        try:
            n = int(self.page.js(self._ATTACHED_COUNT_JS) or 0)
            t = int(self.page.js("(document.querySelector('textarea')||{value:''}).value.length") or 0)
        except Exception:  # noqa: BLE001
            return ""
        parts = []
        if n:
            parts.append("%d 个附件" % n)
        if t:
            parts.append("%d 字提示词" % t)
        return "、".join(parts)

    def _click_send(self) -> str:
        """只点当前输入框的发送按钮（不重新填字），不把点击等同于上游送达。"""
        try:
            return str(self.page.js(self._CLICK_SEND_JS))
        except Exception:  # noqa: BLE001
            return "error"

    # ---------------- 等待生成 ----------------
    def _last_attachment(self) -> dict | None:
        atts = self.attachments()
        return atts[-1] if atts else None

    def _scroll_bottom(self):
        """滚到聊天底部。muse.ai 的聊天滚动容器是内层 div（不是 document），
        虚拟列表按滚动位置渲染节点 —— 不滚到底，新消息根本不在 DOM 里。"""
        try:
            self.page.js(
                "(function(){"
                "var els=[...document.querySelectorAll('*')].filter(function(e){"
                "var s=getComputedStyle(e);"
                "return (s.overflowY==='auto'||s.overflowY==='scroll')"
                "&&e.scrollHeight>e.clientHeight+100;});"
                "els.sort(function(a,b){return b.scrollHeight-a.scrollHeight;});"
                "if(els[0])els[0].scrollTop=els[0].scrollHeight;"
                "var s=document.scrollingElement||document.body;"
                "s.scrollTop=s.scrollHeight;"
                "var el=document.querySelector('textarea');"
                "if(el)el.scrollIntoView({block:'end'});return 1;})()")
        except Exception:  # noqa: BLE001
            pass

    def _wait_attachment(self, baseline_src: str, timeout: int, expect: str,
                         on_progress=None, base_agent_cnt: int = 0,
                         base_att_cnt: int = 0, stop_event=None, baseline_sources=None) -> dict | None:
        baseline_sources = set(baseline_sources or ()) | {baseline_src}
        deadline = time.time() + timeout
        t_start = time.time()
        stable_src, stable_n = "", 0
        last_txt, txt_stable = "", 0
        claim_txt, claim_since = "", 0.0
        refusal_last, refusal_stable = "", 0
        quota_last, quota_stable = "", 0
        seen_stop = False
        previous_state = None
        last_activity = t_start
        progress_sent = 0
        resent = False
        viewer_retry_at = 0.0
        option_clicks = 0
        option_txt, option_stable = "", 0
        option_retry_at = 0.0
        while time.time() < deadline:
            if stop_event is not None and stop_event.is_set():
                raise MuseGenerationError("客户端已断开连接，终止生成任务")
            time.sleep(0.6)
            self._scroll_bottom()
            atts = self.attachments()
            # 严格按期望类型挑选附件，绝不接受跨模态兜底（如将视频请求降级为图片封面）
            # 同时区分真正的媒体卡片（含尚未加载出视频源的 video 占位卡片）与非媒体文件卡片
            # （如助手保存 brief 的 markdown.0-hw6j 文件卡片）：非媒体文件卡片不得屏蔽拒答/额度耗尽快失败。
            matching_atts = []
            media_att_cnt = 0
            pending_card = False
            for a in atts:
                tid = (a.get("tid") or "").lower()
                has_video = bool(a.get("hasVideo"))
                src = a.get("src") or ""
                v_src = a.get("vSrc") or ""
                if "presentation-file" in tid or tid.endswith("-file"):
                    continue
                if expect == "video":
                    # A new placeholder protects slow renders from text-only failure.
                    # It must never count as a playable result.
                    if ("video" in tid or a.get("videoWrapper")) and (
                            (src and src not in baseline_sources) or
                            (not src and len(atts) > base_att_cnt)):
                        pending_card = True
                    # tid 含 "video" 不足以命中：muse 会先把 data-testid 标成
                    # ...-presentation-video，此时 <video> 可能尚未挂上，_ATT_JS 的
                    # primary = v || img 会退回封面 img，src/w/h 全是静帧。
                    # 只认真正的视频源（vSrc / hasVideo / 视频扩展名）。
                    # 2026-12-13 起新版页面在聊天里只画封面（data-hatch-video-wrapper，
                    # <video> 要点开查看器才挂载）：这类附件先收为候选，真源由查看器取。
                    is_match = (
                        has_video
                        or bool(v_src)
                        or src.endswith((".mp4", ".webm", ".mov"))
                        or bool(a.get("videoWrapper"))
                    )
                    is_media_card = is_match or ("video" in tid)
                else:
                    is_match = bool(src) and "video" not in tid and not a.get("videoWrapper") and (
                        ("image" in tid) or (not has_video and not src.endswith((".mp4", ".webm", ".mov"))))
                    is_media_card = is_match or ("image" in tid)
                if is_match:
                    matching_atts.append(a)
                if is_media_card:
                    media_att_cnt += 1

            unseen_atts = [
                a for a in matching_atts
                if ((a.get("vSrc") if expect == "video" else None) or a.get("src") or "") not in baseline_sources
            ]
            att = (unseen_atts[-1] if unseen_atts else matching_atts[-1]) if matching_atts else None
            if att:
                src = att.get("src") or ""
                v_src = att.get("vSrc") or ""
                w = att.get("w", 0) or 0
                h = att.get("h", 0) or 0
                # 视频任务禁止用封面 src 冒充成品；无 vSrc 时仅接受显式视频后缀的 src
                if expect == "video":
                    check_src = v_src if v_src else (
                        src if src.endswith((".mp4", ".webm", ".mov")) else ""
                    )
                else:
                    check_src = src
                if check_src and check_src not in baseline_sources:
                    if w > 0 and h > 0:
                        return att
                    if check_src == stable_src:
                        stable_n += 1
                    else:
                        stable_src, stable_n = check_src, 0
                    if stable_n >= 1:
                        return att
                elif (expect == "video" and not check_src and att.get("videoWrapper")
                      and src and src not in baseline_sources
                      and time.time() >= viewer_retry_at):
                    # 聊天里只有封面：点开查看器取真正的 <video> 源，绝不拿封面冒充成品。
                    resolved = self._open_video_viewer(src)
                    viewer_retry_at = time.time() + 20.0
                    if resolved and resolved.get("src") and resolved["src"] not in baseline_sources:
                        found = dict(att)
                        found.update({"vSrc": resolved["src"], "w": resolved["w"],
                                      "h": resolved["h"], "viewer": True})
                        return found
            elapsed = time.time() - t_start
            cur_cnt = base_agent_cnt
            cur_txt = ""
            has_stop = False
            tail = ""
            try:
                st_raw = self.page.js("""(function(baseCnt){
                    var bs=[].slice.call(document.querySelectorAll('div[class*="hatch-chat-groupable-bubble"]'))
                        .filter(function(b){return /hatch-agent-bubble-bg/.test(b.className||'');});
                    var turn = bs.slice(Math.max(0, baseCnt));
                    var picked = turn.length ? turn : bs.slice(-1);
                    var turnTxt = picked.map(function(b){return (b.innerText||'').trim();})
                        .filter(Boolean).join('\\n');
                    var hasStop = !!(document.querySelector('[data-testid="hatch-composer-stop-button"]')
                        || document.querySelector('button[aria-label*="Stop" i]')
                        || document.querySelector('button[aria-label*="停止"]'));
                    var tail = document.body ? (document.body.innerText||'').slice(-1200) : '';
                    return JSON.stringify({cnt: bs.length, txt: turnTxt, stop: hasStop, tail: tail,
                        path: location.pathname || '', href: location.href || ''});
                })(%d)""" % max(0, int(base_agent_cnt)))
                st = json.loads(st_raw) if st_raw else {}
            except Exception:
                st = {}
            tail = st.get("tail") or ""
            cur_cnt = int(st.get("cnt") or 0)
            cur_txt = st.get("txt") or ""
            has_stop = bool(st.get("stop"))
            path = st.get("path") or ""
            seen_stop = seen_stop or has_stop
            state = (cur_cnt, cur_txt, len(atts), has_stop, path)
            if previous_state is None or state != previous_state:
                last_activity = time.time()
                previous_state = state

            if on_progress:
                milestone = 25 if seen_stop else 20
                if cur_cnt > base_agent_cnt:
                    milestone = 40
                if milestone > progress_sent:
                    try:
                        on_progress(milestone)
                        progress_sent = milestone
                    except Exception:
                        pass

            # 发出 25 秒后模型毫无回复、输入框里还留着附件 / 文字 = 这条消息没发出去。
            # 补点一次发送；60 秒仍没发出就报错，交给外层换号重试（以前要干等到总超时 10 分钟）。
            if elapsed > 25.0 and cur_cnt == base_agent_cnt:
                unsent = self._composer_unsent()
                if unsent and not resent:
                    resent = True
                    log.warning("提示词发出 %.0f 秒后仍在输入框（%s），补点一次发送", elapsed, unsent)
                    self._click_send()
                elif unsent and elapsed > 60.0:
                    raise MuseGenerationError("提示词没有发出去（%s 仍在输入框里），终止等待并换号重试" % unsent)

            # A Stop button is also shown for messages never acknowledged by the gateway.
            if elapsed > 30.0 and cur_cnt == base_agent_cnt and re.search(
                    r"Still sending|Delivery not confirmed|正在发送|未确认送达", tail, re.I):
                raise MuseDeliveryError(
                    "提示词未成功送达后端（Still sending / Delivery not confirmed），终止等待并重试")

            # 新版 muse 在会话没有 MuseGate 视频连接时，助手会只回一段文字并给出选项
            # （「等 Muse 通道可用再生成…」/「仅本次改用内置通道生成…」），不点就永远等不到附件。
            # 视频任务里自动点「内置通道」，点了之后继续等真正的视频。
            if (expect == "video" and option_clicks < 3 and cur_cnt > base_agent_cnt
                    and cur_txt and not has_stop and not pending_card and media_att_cnt <= base_att_cnt
                    and not self._media_quota_exhausted(cur_txt)):
                if cur_txt == option_txt:
                    option_stable += 1
                else:
                    option_txt, option_stable = cur_txt, 0
                if option_stable >= 3 and time.time() >= option_retry_at:
                    option_retry_at = time.time() + 3.0
                    clicked = self._click_builtin_option()
                    if clicked:
                        option_clicks += 1
                        option_txt, option_stable = "", 0
                        last_txt, txt_stable = "", 0
                        claim_txt, claim_since = "", 0.0
                        refusal_last, refusal_stable = "", 0
                        log.info("【视频通道】助手只回了文字并给出通道选项，已自动点击: %s", clicked)
            else:
                option_txt, option_stable = "", 0

            refusal_source = cur_txt if cur_cnt > base_agent_cnt else (
                tail if seen_stop and not has_stop and elapsed > 20.0 else "")
            refusal = self._media_refusal_text(refusal_source, expect)
            if refusal and not has_stop and (cur_cnt > base_agent_cnt or media_att_cnt <= base_att_cnt):
                if refusal == refusal_last:
                    refusal_stable += 1
                else:
                    refusal_last, refusal_stable = refusal, 0
                if refusal_stable >= 4 and elapsed > 8.0:
                    ref_probe = refusal_source or refusal
                    if self._media_quota_exhausted(ref_probe):
                        clean_ref = self._clean_model_text(ref_probe)
                        if self._QUOTA_EXHAUSTED_WEEKLY_RE.search(ref_probe):
                            raise MuseQuotaExhaustedError(f"视频周额度已耗尽（恢复时间未知）: {clean_ref}")
                        raise MuseQuotaExhaustedError(f"账号视频/媒体额度已耗尽: {clean_ref}")
                    raise MuseModelRefusalError(f"模型未生成媒体，仅返回文本: {refusal}")
            else:
                refusal_last, refusal_stable = "", 0

            if cur_cnt > base_agent_cnt and cur_txt and not has_stop:
                # Fast-fail when Muse explicitly says this account's rolling quota is exhausted
                # (including "额度恢复后自动生成" which would otherwise stall 600s).
                if self._media_quota_exhausted(cur_txt):
                    if cur_txt == quota_last:
                        quota_stable += 1
                    else:
                        quota_last, quota_stable = cur_txt, 0
                    if quota_stable >= 3 and elapsed > 5.0:
                        clean = self._clean_model_text(cur_txt)
                        if self._QUOTA_EXHAUSTED_WEEKLY_RE.search(cur_txt):
                            raise MuseQuotaExhaustedError(f"视频周额度已耗尽（恢复时间未知）: {clean}")
                        raise MuseQuotaExhaustedError(f"账号视频/媒体额度已耗尽: {clean}")
                else:
                    quota_last, quota_stable = "", 0

                # Media-status text can precede a real attachment; do not fail on it.
                # Completion claims ("成品好了"/"视频已生成") with no media card yet get a
                # bounded 30s grace window (still polled every 0.6s) so late cards mount
                # immediately while genuinely missing attachments fail over cleanly.
                if (not pending_card and media_att_cnt <= base_att_cnt
                        and self._media_completion_claim(cur_txt)):
                    txt_stable = 0
                    if cur_txt == claim_txt:
                        if claim_since and time.time() - claim_since >= self._COMPLETION_CLAIM_GRACE_SEC:
                            clean = self._clean_model_text(cur_txt)
                            raise MuseGenerationError(
                                f"模型宣称成品已生成但超过 {int(self._COMPLETION_CLAIM_GRACE_SEC)} 秒未出现媒体附件，终止等待并重试: {clean}"
                            )
                    else:
                        claim_txt, claim_since = cur_txt, time.time()
                else:
                    claim_txt, claim_since = "", 0.0
                    is_media_report = self._media_status_pending(cur_txt) or (
                        pending_card and not self._media_service_busy(cur_txt)
                        and not re.search(r"失败|无法|不能|不支持|未能|failed|unable|cannot", cur_txt, re.I))
                    if not is_media_report:
                        if cur_txt == last_txt:
                            txt_stable += 1
                        else:
                            last_txt, txt_stable = cur_txt, 0
                        if txt_stable >= 15 and elapsed > 8.0:
                            clean = self._clean_model_text(cur_txt)
                            if self._media_quota_exhausted(cur_txt):
                                if self._QUOTA_EXHAUSTED_WEEKLY_RE.search(cur_txt):
                                    raise MuseQuotaExhaustedError(f"视频周额度已耗尽（恢复时间未知）: {clean}")
                                raise MuseQuotaExhaustedError(f"账号视频/媒体额度已耗尽: {clean}")
                            if self._media_service_busy(cur_txt):
                                raise MuseServiceBusyError(
                                    f"Muse 媒体服务暂时不可用（上游过载/503），本次未生成媒体: {clean}")
                            if re.search(
                                    r"This message couldn['’]t be displayed|"
                                    r"Message formatting couldn['’]t load|"
                                    r"\bScheduled\s+task\b|\bView\s+scheduled\s+task\b",
                                    cur_txt, re.I):
                                raise MuseGenerationError(
                                    f"单账号返回异常或触发风控拦截（已切换账号重试）: {clean}")
                            raise MuseModelRefusalError(
                                f"模型未生成媒体，仅返回文本: {clean}")
                    else:
                        txt_stable = 0
            else:
                txt_stable = 0
                quota_last, quota_stable = "", 0
                claim_txt, claim_since = "", 0.0

            # Muse accepted the click but never created a thread. Requiring a completed
            # Stop-button lifecycle, an idle page, no messages/attachments and /thread/new
            # avoids treating ordinary long video rendering as failure.
            if (expect == "video" and seen_stop and not has_stop
                    and path.rstrip("/").endswith("/thread/new")
                    and cur_cnt <= base_agent_cnt and media_att_cnt <= base_att_cnt
                    and elapsed >= 180.0 and time.time() - last_activity >= 90.0):
                raise MuseGenerationError(
                    "Muse 未建立视频任务线程，页面在提交结束后持续无响应（已提前停止等待）")
        return None

    # ---------------- 视频查看器 / 通道选项 ----------------
    # 2026-12-13 起 muse 聊天里的视频附件只画封面（data-hatch-video-ready="false"，
    # 里面只有 <img>），<video> 要点开查看器（role=dialog）才挂载。封面绝不能当成品交付，
    # 所以这里点开查看器、等对话框里出现真正可播放的 <video> 再返回它的源。
    _OPEN_VIDEO_VIEWER_JS = r"""(function(src){
      var img=[...document.querySelectorAll('img')].find(function(m){return (m.currentSrc||m.src||'')===src;});
      if(!img) return 'no-poster';
      var box=img.closest('[data-testid^="hatch-chat-attachment-presentation-"]');
      var b=img.closest('button,[role=button]');
      if(!b||!box||!box.contains(b)) return 'no-button';
      if(b.disabled||b.getAttribute('aria-disabled')==='true') return 'disabled';
      b.click(); return 'clicked';
    })(%s)"""
    _VIEWER_VIDEO_JS = r"""(function(stale){
      var best=null;
      document.querySelectorAll('video').forEach(function(v){
        var s=v.currentSrc||v.src||'';
        if(!s||stale.indexOf(s)!==-1) return;
        // 只认查看器对话框里的视频：聊天缩略图和侧栏历史预览里的 <video> 都不算
        if(!v.closest('[role=dialog],[aria-modal=true]')) return;
        if(!(v.videoWidth>0)||!(v.videoHeight>0)) return;
        if(!(v.duration>0)||!isFinite(v.duration)) return;
        var area=v.videoWidth*v.videoHeight;
        if(!best||area>best.area) best={src:s,w:v.videoWidth,h:v.videoHeight,area:area,dur:v.duration};
      });
      return JSON.stringify(best);
    })(%s)"""
    _DIALOG_VIDEO_SRCS_JS = (
        "JSON.stringify([].slice.call(document.querySelectorAll("
        "'[role=dialog] video,[aria-modal=true] video')).map(function(v){"
        "return v.currentSrc||v.src||'';}))"
    )

    def _open_video_viewer(self, poster_src: str, timeout: float = 25.0) -> dict | None:
        """点开视频封面，在查看器里等真正可播放的 <video>；取不到就关掉查看器返回 None。"""
        if not self.page:
            return None
        # 上一个任务若残留了查看器，它里面的旧视频不算本次结果
        try:
            stale_raw = self.page.js(self._DIALOG_VIDEO_SRCS_JS)
            stale = json.loads(stale_raw) if stale_raw else []
        except Exception:  # noqa: BLE001
            stale = []
        try:
            opened = self.page.js(self._OPEN_VIDEO_VIEWER_JS % json.dumps(poster_src))
        except Exception as exc:  # noqa: BLE001
            opened = "error: %s" % type(exc).__name__
        if opened != "clicked":
            log.warning("视频附件只有封面，没能打开查看器（%s）", opened)
            return None
        best, stable = None, 0
        deadline = time.time() + timeout
        while time.time() < deadline:
            time.sleep(0.5)
            try:
                raw = self.page.js(self._VIEWER_VIDEO_JS % json.dumps(stale))
                cur = json.loads(raw) if raw else None
            except Exception:  # noqa: BLE001
                cur = None
            if not cur:
                continue
            if best and cur["src"] == best["src"]:
                stable += 1
            else:
                best, stable = cur, 0
            if stable >= 2:     # 同一个视频源稳定出现约 1 秒：已可取回
                break
        if not best:
            self._close_viewer()
            log.warning("查看器里没有出现可播放的视频，继续等待")
            return None
        return best

    _BUILTIN_OPTION_JS = r"""(function(){
      var bs=[].slice.call(document.querySelectorAll('div[class*="hatch-chat-groupable-bubble"]'))
        .filter(function(b){return /hatch-agent-bubble-bg/.test(b.className||'');});
      if(!bs.length) return '';
      var last=bs[bs.length-1];
      function txt(e){return (e.innerText||e.textContent||'').replace(/\s+/g,' ').trim();}
      var cands=[].slice.call(last.querySelectorAll(
        'button,a,[role="button"],[role="option"],[role="menuitem"],[tabindex]'));
      var hits=cands.filter(function(e){
        var t=txt(e);
        if(!t||t.length>160) return false;
        if(!e.getClientRects().length) return false;
        if(/MuseGate|不接|没接|待生成清单|拒绝|不要用|不用内置|额度恢复|耗尽|用完/.test(t)) return false;
        return /内置|built[-\s]?in/i.test(t);
      });
      // 只点最深的命中元素，避免点到包住选项的大容器
      var best=hits.filter(function(e){return !hits.some(function(o){return o!==e&&e.contains(o);});})[0];
      if(!best) return '';
      if(best.disabled||best.getAttribute('aria-disabled')==='true') return 'disabled';
      var r=best.getBoundingClientRect();
      best.click();
      return JSON.stringify({t:txt(best), x:r.left+r.width/2, y:r.top+r.height/2});
    })()"""
    _ACTIVITY_JS = (
        "(function(){"
        "var bs=[].slice.call(document.querySelectorAll("
        "'div[class*=\"hatch-chat-groupable-bubble\"]'))"
        ".filter(function(b){return /hatch-agent-bubble-bg/.test(b.className||'');});"
        "var lastTxt=bs.length?(bs[bs.length-1].innerText||''):'';"
        "var stop=!!(document.querySelector('[data-testid=\"hatch-composer-stop-button\"]')"
        "||document.querySelector('button[aria-label*=\"Stop\" i]')"
        "||document.querySelector('button[aria-label*=\"停止\"]'));"
        "return JSON.stringify({cnt:bs.length,len:lastTxt.length,stop:stop});})()"
    )

    def _click_builtin_option(self) -> str:
        """助手气泡里出现「改用内置通道」类选项时点它；返回被点的文字，没有则返回空串。"""
        if not self.page:
            return ""
        try:
            before = self.page.js(self._ACTIVITY_JS) or ""
            raw = self.page.js(self._BUILTIN_OPTION_JS) or ""
        except Exception as exc:  # noqa: BLE001
            log.debug("builtin option click: %s", exc)
            return ""
        if not raw or raw == "disabled":
            return ""
        try:
            info = json.loads(raw)
        except Exception:  # noqa: BLE001
            return ""
        label = (info.get("t") or "").strip()
        time.sleep(1.5)
        try:
            after = self.page.js(self._ACTIVITY_JS) or ""
        except Exception:  # noqa: BLE001
            after = before
        if after == before and info.get("x") is not None:
            # JS click 没触发 React 事件：按坐标补一次真实鼠标点击
            try:
                for kind in ("mousePressed", "mouseReleased"):
                    self.page.send("Input.dispatchMouseEvent",
                                   {"type": kind, "x": info["x"], "y": info["y"],
                                    "button": "left", "clickCount": 1})
            except Exception as exc:  # noqa: BLE001
                log.debug("builtin option real click: %s", exc)
            time.sleep(1.0)
        return label or "内置通道"

    @staticmethod
    def _clean_model_text(text: str, limit: int = 240) -> str:
        clean = re.sub(r"\s+", " ", text or "").strip()
        return clean[:limit]

    # Require an actual exhaustion statement; a weekly allowance or a reset notice isn't one.
    _QUOTA_EXHAUSTED_WEEKLY_RE = re.compile(
        r"\bvideo_weekly_budget_exhausted\b|"
        r"\b(?:(?:video|media|generation)\s+)?limit\s+for\s+(?:the\s+)?(?:past|last|rolling)\s*7\s*days?\s+"
        r"(?:(?:is|has\s+been)\s+)?(?:exhausted|reached|exceeded|used\s+up|depleted)\b|"
        r"\b(?:you(?:['’]ve| have)?|we(?:['’]ve| have)?)\s+(?:already\s+)?(?:reached|exceeded|used up)\s+"
        r"(?:your |the |our )?(?:weekly|7[- ]day) (?:video|media)(?: generation)? (?:limit|quota)\b|"
        r"\b(?:weekly|7[- ]day) (?:video|media)(?: generation)? (?:limit|quota)\s+"
        r"(?:(?:is|has been)\s+)?(?:exhausted|reached|exceeded|used up|depleted)\b|"
        r"(?:本周|每周|(?:过去|最近|滚动)?\s*7\s*天)(?:的)?(?:视频|媒体)(?:生成)?(?:次数|额度|配额|限额)?"
        r"(?:已(?:经)?(?:耗尽|用完|用尽|达(?:到)?(?:了)?上限)|耗尽|用尽)|"
        r"已(?:经)?达(?:到)?(?:了)?(?:本周|每周|滚动\s*7\s*天)(?:的)?(?:视频|媒体)(?:生成)?(?:次数|额度)?(?:上限|限额)",
        re.I,
    )
    _QUOTA_EXHAUSTED_RE = re.compile(
        r"(?:滚动\s*(?:24\s*小时|7\s*天)[^。！？!?\n]{0,40}(?:已耗尽|耗尽|已用完|用完|用尽|已达(?:到)?[^。！？!?\n]{0,16}上限|达到上限|达上限|上限|已满|不足|限额|耗尽周期|同一额度周期|没法|无法|不能|没能|恢复后)|"
        r"(?:视频|内置视频|图片|媒体|生成)?(?:通道|额度|配额|限额|积分)[^。！？!?\n]{0,24}(?:已耗尽|已用完|用尽|已达(?:到)?[^。！？!?\n]{0,16}上限|达到上限|达上限|已满|不足|仍在耗尽周期)|"
        r"(?:等)?额度恢复后[^。！？!?\n]{0,20}(?:生成|交付|重试|处理)|"
        r"(?:今日|今天|24\s*小时|每日|每天|过去\s*7\s*天|最近\s*7\s*天|近\s*7\s*天|7\s*天|本周|每周|一周)[^。！？!?\n]{0,20}(?:视频|图片|媒体|生成)?(?:额度|配额|次数|限额|limit)[^。！？!?\n]{0,16}(?:耗尽|用完|已达|达到|上限|已满|不足|reached|exhausted|exceeded)|"
        r"返回了?限额|仍在耗尽周期|仍在同一额度周期|没有重复探额度|不再重复探额度|"
        r"(?:rolling\s*(?:24[\s-]*h(?:our)?|7[\s-]*days?)|past\s*7\s*days?|last\s*7\s*days?|daily|weekly|24[\s-]*h(?:our)?|7[\s-]*days?)\s*(?:video\s*)?(?:quota|limit|allowance|credits?)\s*(?:is\s*|has\s*been\s*)?(?:exhausted|reached|used\s*up|exceeded|depleted)|"
        r"(?:quota|allowance|credits?)\s*(?:for\s+(?:the\s+)?(?:past|last|rolling)\s*(?:24[\s-]*h(?:ours?)?|7\s*days?)\s*)?(?:is\s*|has\s*been\s*)?(?:exhausted|exceeded|reached|depleted|used\s*up)|"
        r"(?:(?:video|media|generation|token)\s+)?limit\s+for\s+(?:the\s+)?(?:past|last|rolling)\s*(?:24[\s-]*h(?:ours?)?|7\s*days?)\s*(?:is\s*|has\s*been\s*)?(?:exhausted|exceeded|reached|depleted|used\s*up)|"
        r"(?:video|media|generation|token)\s+limit\s*(?:is\s*|has\s*been\s*)?(?:exhausted|exceeded|reached|depleted|used\s*up)|"
        r"\b(?:video|media|image)_(?:daily|weekly)_budget_exhausted\b|"
        r"out\s*of\s*(?:credits?|quota)|\btoken limit (?:reached|exceeded)\b)",
        re.I,
    )

    @classmethod
    def _media_quota_exhausted(cls, text: str) -> bool:
        clean = cls._clean_model_text(text, limit=2000)
        if not clean or clean.endswith(("?", "？")) or re.search(
                r"(?:尚未|仍未|没有|未)(?:达|用完|耗尽)|(?:额度|配额)(?:已经?)?恢复(?!后)|(?:额度|配额)(?:还|仍)?(?:剩余?|可用)|"
                r"\b(?:not|never|haven['’]t|hasn['’]t)\s+(?:yet\s+)?(?:reached|exhausted|exceeded|used up)\b|"
                r"\b(?:limit|quota)\s+(?:has\s+)?(?:reset|recovered|been restored)\b", clean, re.I):
            return False
        return bool(cls._QUOTA_EXHAUSTED_WEEKLY_RE.search(clean) or cls._QUOTA_EXHAUSTED_RE.search(clean))

    # Muse can answer a video request in two assistant bubbles: a first status
    # bubble ("已按…生成启动…完成后交付" / "按 brief 生成：…") and the result with
    # the video card in a later bubble. The first bubble is not a refusal.
    _MEDIA_PROGRESS_RE = re.compile(
        r"(?:已|已经|正在|开始|启动|提交|排队|按|按照|根据)[^。！？!?\n]{0,48}(?:生成|制作|渲染|创作)|"
        r"^(?:收到[，,。]\s*)?(?:视频|影片|短片|图片|图像)?(?:生成|渲染)中(?:[，,。.!！…\s]|$)|"
        r"(?:生成|渲染|制作)[^。！？!?\n]{0,12}(?:启动|开始|已提交|排队|进行中|执行中)|"
        r"(?:生成|渲染|制作)(?:完成|好|结束)?(?:后|之后)[^。！？!?\n]{0,30}"
        r"(?:交付|发给你|发你|核验|返回|提供|发送)|"
        r"(?:完成后|稍后|随后|稍等|待会)[^。！？!?\n]{0,24}(?:交付|发给你|发你|核验|提供|发送)|"
        r"(?:成品|文件|视频|图片|媒体|结果)[^。！？!?\n]{0,8}(?:保存|存放|存储|附上|附后|见附件|见下方)|"
        r"(?:保存|存放|存储)(?:在|至|到)[^。！？!?\n]{0,20}|"
        r"\b(?:file|video|image|result|output|clip)\b[^.\n]{0,30}"
        r"\b(?:saved|stored|attached)\b|"
        r"\b(?:generating|creating|rendering)\b[^.\n]{0,40}\b(?:video|image|clip|picture)\b|"
        r"\b(?:video|image|clip) (?:generation |rendering )?(?:has started|is underway|is in progress|is being rendered|has been saved)\b|"
        r"\b(?:start(?:ed|ing)?|began|beginning|currently)\b[^.\n]{0,40}"
        r"\b(?:generat(?:e|ing|ion)|render(?:ing|ed)?|creat(?:e|ing|ion))\b|"
        r"\b(?:generation|render|creation)\b[^.\n]{0,30}"
        r"\b(?:started|begun|underway|in\s+progress|running|queued)\b|"
        r"\b(?:will|i['’]?ll|we['’]?ll)\b[^.\n]{0,40}"
        r"\b(?:deliver|send|share|verify|provide)\b[^.\n]{0,60}\b(?:once|when|after)\b|"
        r"\b(?:once|when|after)\b[^.\n]{0,40}\b(?:done|complete|completed|finished|ready)\b"
        r"[^.\n]{0,40}\b(?:deliver|send|share|verify|provide)\b",
        re.I,
    )
    _MEDIA_PROGRESS_BLOCK_RE = re.compile(
        r"配额|额度|限额|积分|上限|不支持|不允许|未获授权|拒绝|抱歉|违规|政策|安全|地区|国家|"
        r"无法|不能|未能|提示词|脚本|清单|计划|定时任务|自动重试|"
        r"quota|credits?\b|limit\s+reached|not\s+allowed|not\s+supported|\bpolicy\b|refus\w*|"
        r"scheduled\s+task|this message couldn['’]t be displayed|message formatting couldn['’]t load|"
        r"\bregion\b|\bcountry\b|\bsorry\b|\bunable\b|\bcannot\b|\bfailed\b|[？?]",
        re.I,
    )

    _MEDIA_SEGMENT_WORK_RE = re.compile(
        r"(?:分段|分\s*[23两三]\s*段)[^。！？!?\n]{0,32}(?:生成|渲染|制作|拼接|合并|合成)|"
        r"第\s*[1一2二3三]\s*段[^。！？!?\n]{0,28}(?:生成|渲染|已完成|已生成)[^。！？!?\n]{0,28}(?:正在|继续|接下来|第\s*[2二3三]\s*段|下一?段|拼接|合并)|"
        r"(?:正在|继续|准备)[^。！？!?\n]{0,24}(?:用\s*ffmpeg\s*)?(?:无缝)?(?:拼接|合并|合成)(?:视频|分段|片段)",
        re.I,
    )

    @classmethod
    def _media_progress_pending(cls, text: str) -> bool:
        clean = cls._clean_model_text(text, limit=2000)
        if not clean:
            return False
        # Allow "按分镜脚本分段生成..." without triggering bare "脚本/计划" prompt-only block
        probe = re.sub(r"按(?:照)?(?:上述|你的|分镜|分段)?(?:脚本|计划)", "按要求", clean)
        if cls._MEDIA_PROGRESS_BLOCK_RE.search(probe):
            return False
        return bool(cls._MEDIA_PROGRESS_RE.search(probe) or cls._MEDIA_SEGMENT_WORK_RE.search(probe))

    _COMPLETION_CLAIM_GRACE_SEC = 30.0
    _MEDIA_NEGATED_RE = re.compile(
        r"[?？]\s*$|(?:生成|撰写|制作)(?:了)?(?:视频|图片|图像)?(?:提示词|文案|脚本|清单|计划|标题)|"
        r"\b(?:generating|creating)\s+(?:(?:a|the|your|video|image)\s+){0,3}(?:prompt|script|plan|outline)\b|"
        r"(?:scheduled\s+task|定时任务|自动重试|this message couldn['’]t be displayed|message formatting couldn['’]t load)|"
        r"(?:不支持|不允许|未获授权|违规|not allowed|not supported|refused)|"
        r"(?:未|没(?:有)?|无法|不能|未能)[^。！？!?\n]{0,16}(?:生成|制作|提供|完成|交付)|"
        r"(?:生成|制作|渲染|处理)[^。！？!?\n]{0,12}(?:失败|未成功)|"
        r"\b(?:not|never|hasn['’]t|wasn['’]t|isn['’]t)\s+(?:(?:be|been|successfully)\s+){0,3}"
        r"(?:generated|created|completed|ready)|"
        r"\b(?:no|without)\s+(?:video|clip|image|picture|animation)\b"
        r"[^.\n]{0,60}\b(?:generated|created|ready)|"
        r"\b(?:failed|cannot|can['’]t|could not|couldn['’]t|unable to)\b"
        r"[^.\n]{0,60}\b(?:generat(?:e|ed|ing)|creat(?:e|ed|ing)|render|provide|video|image)\b|"
        r"\b(?:video|image|render|upload)\b[^.\n]{0,32}\bfailed\b",
        re.I,
    )
    _MEDIA_FUTURE_TENSE_RE = re.compile(
        r"\b(?:when|once|after|until)\s+(?:it(?:'s|’s|\s+is)?\s+)?"
        r"(?:done|complete|completed|finished|ready)\b|"
        r"(?:生成|渲染|制作)(?:完成|好|结束)(?:后|之后)",
        re.I,
    )
    _MEDIA_COMPLETION_CLAIM_RE = re.compile(
        r"\.(?:webp|png|jpe?g|mp4|webm)|imagine_media|deliverable|"
        r"generated\s+.*image|verified\s+generated|artifact|"
        r"(?:^|[。.!！\n])\s*我?已经?按照?[^，,。.!！？?；;\n]{1,48}(?:作为|用作)"
        r"(?:第一帧|首帧)(?:参考图)?生成了?(?:视频)?(?=\s*(?:[，,。.!！；;]|$))|"
        r"(?:^|[。.!！\n\s])(?:成品好了|成片好了|成品已出|成片已出|"
        r"成品已(?:经)?(?:生成|完成|就绪)|成片已(?:经)?(?:生成|完成|就绪)|"
        r"已(?:经)?(?:成功)?生成|生成好了|生成完毕|已完成|做好了)(?:[：:，,。！!\s]|$)|"
        r"(?:视频|影片|短片|图片|图像)[^。！？!?\n]{0,40}"
        r"(?:已(?:经)?(?:成功)?生成|生成(?:成功|好了|完毕|完成(?!后|之后))|已(?:经)?完成(?!后|之后)|做好了)|"
        r"(?:已(?:经)?(?:成功)?生成|生成好了|生成完毕|已完成(?!后|之后)|做好了)"
        r"[^。！？!?\n]{0,32}(?:视频|影片|短片|图片|图像)|"
        r"\b(?:video|clip|image|picture|animation)\b[^.\n]{0,60}"
        r"\b(?:generated|created|rendered|completed|ready)\b|"
        r"\b(?:generated|created|rendered|completed)\b[^.\n]{0,32}"
        r"\b(?:video|clip|image|picture|animation)\b",
        re.I,
    )

    @classmethod
    def _media_completion_claim(cls, text: str) -> bool:
        """True when the reply claims the deliverable is already finished (not just in progress)."""
        if not text or cls._media_quota_exhausted(text) or cls._media_service_busy(text):
            return False
        if cls._MEDIA_NEGATED_RE.search(text):
            return False
        # Mid-pipeline multi-segment status ("第1段已生成，正在继续生成第2段并拼接") is NOT final completion
        if cls._MEDIA_SEGMENT_WORK_RE.search(text) and re.search(
                r"(?:正在|继续|接下来|准备|待|完成后|拼接后)", text):
            return False
        stripped = cls._MEDIA_FUTURE_TENSE_RE.sub("", text)
        return bool(cls._MEDIA_COMPLETION_CLAIM_RE.search(stripped))

    @classmethod
    def _media_status_pending(cls, text: str) -> bool:
        """A success claim or start-status note can precede an attachment; neither is delivery proof."""
        if not text or cls._media_quota_exhausted(text) or cls._media_service_busy(text):
            return False
        if cls._MEDIA_NEGATED_RE.search(text):
            return False
        return cls._media_progress_pending(text) or cls._media_completion_claim(text)

    # Muse's agent reports its own media-backend outages in prose, e.g.
    # "视频服务那边暂时过载了（503）" / "视频生成服务暂时不可用" / "video service is overloaded".
    _SERVICE_BUSY_RE = re.compile(
        r"(?:\b50[234]\b|过载|超载|繁忙|拥挤|"
        r"(?:服务|接口|后端|那边)[^。！？!?\n]{0,16}(?:暂时)?(?:不可用|无法使用|无法确认结果|出错|返回(?:了)?(?:服务器)?(?:错误|不可用))|"
        r"暂时不可用|暂不可用|(?:在)?服务端失败|返回(?:了)?服务器错误|"
        r"\boverload(?:ed)?\b|\btemporarily unavailable\b|\bservice unavailable\b|"
        r"\b(?:service|server|backend)\b[^.\n]{0,40}\b(?:unavailable|down|busy|error|failed)\b)",
        re.I)
    # Content/policy/region problems are not transient even if the reply also says "try again".
    _SERVICE_BUSY_EXCLUDE_RE = re.compile(
        r"国家|地区|country|region|违规|政策|policy|安全|safety|不允许|not allowed|"
        r"额度|积分|credits?\b|quota|上限|limit reached",
        re.I)

    @classmethod
    def _media_service_busy(cls, text: str) -> bool:
        """True only when the reply blames a temporary outage of Muse's media service."""
        clean = cls._clean_model_text(text, limit=2000)
        if not clean or cls._SERVICE_BUSY_EXCLUDE_RE.search(clean):
            return False
        return bool(cls._SERVICE_BUSY_RE.search(clean))

    @classmethod
    def _media_refusal_text(cls, text: str, expect: str) -> str:
        """Return only an explicit media refusal line, never an arbitrary page tail."""
        if not text:
            return ""
        patterns = [
            r"^(?:没生成成|视频没生成成功|视频未生成成功|视频生成失败)[^\n]{0,240}"
            r"(?:国家|地区|country|region)[^\n]{0,160}(?:不支持|不可用|无法|not available|unavailable|not supported)",
            r"^(?:could not|couldn't|cannot|can't|unable to)[^\n]{0,120}video[^\n]{0,160}"
            r"(?:country|region|not available|unavailable|not supported)",
        ] if expect == "video" else [
            r"^(?:图片没生成成功|图片未生成成功|图片生成失败|无法生成图片)",
            r"^(?:could not|couldn't|cannot|can't|unable to)[^\n]{0,120}image",
        ]
        for line in reversed((text or "").splitlines()):
            clean = cls._clean_model_text(line)
            if clean and any(re.search(pattern, clean, re.I) for pattern in patterns):
                return clean
        return ""

    # ---------------- 取字节 ----------------
    _EXTRACT_JS = r"""
    (async function(src, expect){
      try{
        var u = src;
        if(!u) return JSON.stringify({ok:false,err:'no-media-src'});
        var r = await fetch(u);
        if(!r.ok) return JSON.stringify({ok:false,err:'media-http-'+r.status});
        var b = await r.blob();
        var ab = await b.arrayBuffer();
        var bytes = new Uint8Array(ab);
        var s = '';
        for(var i=0; i<bytes.length; i+=65536){
          s += String.fromCharCode.apply(null, bytes.subarray(i, i+65536));
        }
        return JSON.stringify({ok:true, mime:b.type||'', size:b.size, url:u, b64:btoa(s)});
      }catch(e){
        return JSON.stringify({ok:false, err:String(e)});
      }
    })(%s, %s)
    """

    # ---------------- 文本 / 代码对话 ----------------
    _AGENT_TEXT_JS = (
        "(function(){"
        "var bs=[].slice.call(document.querySelectorAll("
        "'div[class*=\"hatch-chat-groupable-bubble\"]'));"
        "for(var i=bs.length-1;i>=0;i--){"
        "var cs=bs[i].className||'';"
        "if(/hatch-agent-bubble-bg/.test(cs))return bs[i].innerText||'';}"
        "return '';})()"
    )
    _USER_COUNT_JS = (
        "(function(){"
        "var bs=[].slice.call(document.querySelectorAll("
        "'div[class*=\"hatch-chat-groupable-bubble\"]'));"
        "var n=0;for(var i=0;i<bs.length;i++){"
        "if(/chat-user-bubble/.test(bs[i].className||''))n++;}"
        "return String(n);})()"
    )
    _AGENT_COUNT_JS = (
        "(function(){"
        "var bs=[].slice.call(document.querySelectorAll("
        "'div[class*=\"hatch-chat-groupable-bubble\"]'));"
        "var n=0;for(var i=0;i<bs.length;i++){"
        "if(/hatch-agent-bubble-bg/.test(bs[i].className||''))n++;}"
        "return String(n);})()"
    )
    _POLL_CHAT_JS = (
        "(function(){"
        "var els=[...document.querySelectorAll('*')].filter(function(e){"
        "var s=getComputedStyle(e);"
        "return (s.overflowY==='auto'||s.overflowY==='scroll')&&e.scrollHeight>e.clientHeight+100;});"
        "els.sort(function(a,b){return b.scrollHeight-a.scrollHeight;});"
        "if(els[0])els[0].scrollTop=els[0].scrollHeight;"
        "var scope=document.querySelector('main,[class*=\"chat-scroll\"],[class*=\"hatch-chat-scroll\"]')||document.body;"
        "var bs=[].slice.call(scope.querySelectorAll('div[class*=\"hatch-chat-groupable-bubble\"]'))"
        ".filter(function(b){return /hatch-agent-bubble-bg/.test(b.className||'');});"
        "var nonEmpty=bs.filter(function(b){return ((b.innerText||'').trim().length)>0;});"
        "var txt=nonEmpty.length?(nonEmpty[nonEmpty.length-1].innerText||'').trim():'';"
        "var stop=!!(document.querySelector('[data-testid=\"hatch-composer-stop-button\"]')"
        "||document.querySelector('button[aria-label*=\"Stop\" i]')"
        "||document.querySelector('button[aria-label*=\"停止\"]'));"
        "return JSON.stringify({cnt:nonEmpty.length,total:bs.length,txt:txt,stop:stop});})()"
    )

    def _agent_text(self) -> str:
        """最后一个助手气泡的文本（取不到就返回空串）。"""
        try:
            return (self.page.js(self._AGENT_TEXT_JS) or "").strip()
        except Exception:  # noqa: BLE001
            return ""

    def _agent_count(self) -> int:
        try:
            return int(self.page.js(self._AGENT_COUNT_JS) or 0)
        except Exception:  # noqa: BLE001
            return 0

    def _user_count(self) -> int:
        try:
            return int(self.page.js(self._USER_COUNT_JS) or 0)
        except Exception:  # noqa: BLE001
            return 0

    def _poll_chat(self) -> tuple[int, str, bool]:
        try:
            raw = self.page.js(self._POLL_CHAT_JS)
            if raw:
                d = json.loads(raw)
                return int(d.get("cnt") or 0), (d.get("txt") or "").strip(), bool(d.get("stop"))
        except Exception:
            pass
        return 0, "", False

    def chat_stream(self, cookies: dict, prompt: str, expires: dict | None = None,
                    timeout: int | None = None, account_id: str | None = None,
                    stop_event=None, reference_images: list[str] | None = None):
        """发一条消息，流式 yield 增量文本。

        reference_images 非空时先把图片附件传进输入框（复用生图的参考素材管线），
        回复结束/中断后清理临时文件；纯文本调用保持原路径、零额外开销。
        """
        timeout = int(timeout or getattr(self.cfg, "chat_timeout", 300))
        self.ensure_page(cookies, expires, account_id=account_id)
        self.reset_thread(for_chat=True)
        refs = list(reference_images or [])
        upload = self._attach_images(refs) if refs else None
        try:
            yield from self._chat_stream_turn(prompt, timeout, stop_event)
        finally:
            if upload:
                shutil.rmtree(upload["dir"], ignore_errors=True)

    def _chat_stream_turn(self, prompt: str, timeout: int, stop_event):
        base_agent, base_text, _ = self._poll_chat()
        self._send(prompt)

        t_sent = time.time()
        deadline = t_sent + timeout
        first_token_deadline = min(deadline, t_sent + 40.0)
        sent, last, stable = "", None, 0
        got_first = False

        # 1. 等待助手生成并开始吐字（高频 60ms 采样，捕获到首批增量文字瞬间 yield 出去）
        while time.time() < first_token_deadline:
            if stop_event is not None and stop_event.is_set():
                return
            time.sleep(0.06)
            cnt, cur, has_stop = self._poll_chat()
            if not cur or (cnt <= base_agent and cur == base_text):
                if time.time() - t_sent > 14.0:
                    try:
                        tail = self.page.js("document.body.innerText.slice(-500)") or ""
                    except Exception:
                        tail = ""
                    if "Still sending" in tail or "Connecting..." in tail:
                        raise MuseDeliveryError("云端 VM 连接超时 (Still sending)")
                continue

            delta = cur[len(sent):] if cur.startswith(sent) else cur
            if delta:
                sent = cur
                yield delta
                last = cur
                got_first = True
                break

        if not got_first:
            raise MuseGenerationError("等待助手首字响应超时")

        # 2. 持续捕获增量文本
        while time.time() < deadline:
            if stop_event is not None and stop_event.is_set():
                return
            time.sleep(0.06)
            cnt, cur, has_stop = self._poll_chat()
            if not cur:
                continue

            if cur != last:
                delta = cur[len(sent):] if cur.startswith(sent) else cur
                if delta:
                    sent = cur
                    yield delta
                last, stable = cur, 0
            else:
                stable += 1
                # Stop 按钮消失说明前端生成结束；放宽至连续 10 次（约 0.6s）消抖，避免多气泡切换瞬间误断流 (#85)
                if not has_stop and stable >= 10:
                    return
                # Stop 按钮仍在时助手可能处于后台检索/多阶段思考，允许等待至 stable >= 1500（约 90s，总时长仍受 deadline 约束）(#85)
                if has_stop and stable >= 1500:
                    return

        raise MuseGenerationError("等待助手回复超时")

    def chat(self, cookies: dict, prompt: str, expires: dict | None = None,
             timeout: int | None = None, account_id: str | None = None) -> str:
        """发一条消息，返回完整回复文本（非流式）。"""
        out = ""
        for chunk in self.chat_stream(cookies, prompt, expires, timeout, account_id=account_id):
            out += chunk
        return out

    def extract_bytes(self, src: str, expect: str = "image", retries: int = 4):
        last = "未知"
        for _ in range(retries):
            raw = self.page.js(self._EXTRACT_JS % (json.dumps(src), json.dumps(expect)),
                               await_promise=True, timeout=600)
            try:
                info = json.loads(raw) if isinstance(raw, str) else raw
            except Exception:  # noqa: BLE001
                info = {"ok": False, "err": f"解析失败 {str(raw)[:150]}"}
            if info.get("ok"):
                return base64.b64decode(info["b64"]), info.get("mime", ""), info.get("url", "")
            last = info.get("err", "未知")
            time.sleep(2)
        raise MuseGenerationError(f"未能取回生成结果: {last}")

    # ---------------- 原图（#62）----------------
    # muse.ai 2026-11-19 起聊天气泡里只画一张约 498px 宽的缩略图（blob:，usage=thumbnail），
    # 原图要等用户点开图片查看器时才经网关取回。图片任务在这里点开查看器、取更大的那张，再关掉。
    # 只对看起来是缩略图的结果做（长边 < 1000）；查看器打不开或没有更大的图就退回缩略图并记日志。
    _OPEN_VIEWER_JS = r"""(function(src){
      var img=[...document.querySelectorAll('img')].find(function(m){return (m.currentSrc||m.src||'')===src;});
      if(!img) return 'no-thumbnail';
      var box=img.closest('[data-testid^="hatch-chat-attachment-presentation-"]');
      var b=img.closest('button,[role=button]');
      if(!b||!box||!box.contains(b)) return 'no-button';
      if(b.disabled||b.getAttribute('aria-disabled')==='true') return 'disabled';
      b.click(); return 'clicked';
    })(%s)"""
    _PRE_VIEWER_IMGS_JS = (
        "JSON.stringify([].slice.call(document.querySelectorAll('img')).map(function(m){"
        "return m.currentSrc||m.src||'';}).filter(Boolean))"
    )
    _VIEWER_IMG_JS = r"""(function(src, minW, stale){
      var best=null;
      document.querySelectorAll('img').forEach(function(m){
        var s=m.currentSrc||m.src||'';
        if(!s||s===src||stale.indexOf(s)!==-1||!m.complete||!(m.naturalWidth>minW)) return;
        // 只认查看器弹窗内新挂载的原图，排除用户多参考图气泡、聊天缩略图及侧栏预览（#100）
        if(!m.closest('[role=dialog],[aria-modal=true],[data-hatch-media-lightbox]')) return;
        if(m.closest('form,[class*=chat-user-bubble],[class*="group/msg"],[data-testid^="hatch-chat-attachment-presentation-"]')) return;
        var area=m.naturalWidth*m.naturalHeight;
        if(!best||area>best.area) best={src:s,w:m.naturalWidth,h:m.naturalHeight,area:area,dialog:true};
      });
      return JSON.stringify(best);
    })(%s, %s, %s)"""
    _CLOSE_VIEWER_JS = (
        "(function(){var t=document.activeElement||document.body;"
        "['keydown','keyup'].forEach(function(k){t.dispatchEvent(new KeyboardEvent(k,"
        "{key:'Escape',code:'Escape',keyCode:27,which:27,bubbles:true,cancelable:true}));});return 1;})()"
    )

    def _full_image_src(self, att: dict, timeout: float = 20.0) -> dict | None:
        """{src, w, h} of the full-size picture behind a chat thumbnail, or None (keep the thumbnail)."""
        src = att.get("src") or ""
        w, h = int(att.get("w") or 0), int(att.get("h") or 0)
        if not src or not w or max(w, h) >= 1000:
            return None
        try:
            stale_raw = self.page.js(self._PRE_VIEWER_IMGS_JS)
            stale = json.loads(stale_raw) if stale_raw else []
        except Exception:  # noqa: BLE001
            stale = []
        try:
            opened = self.page.js(self._OPEN_VIEWER_JS % json.dumps(src))
        except Exception as exc:  # noqa: BLE001
            opened = "error: %s" % type(exc).__name__
        if opened != "clicked":
            log.warning("图片只有 %sx%s 缩略图，没能打开查看器取原图（%s），先返回缩略图", w, h, opened)
            return None
        best, stable = None, 0
        deadline = time.time() + timeout
        while time.time() < deadline:
            time.sleep(0.5)
            try:
                raw = self.page.js(self._VIEWER_IMG_JS % (json.dumps(src), w, json.dumps(stale)))
                cur = json.loads(raw) if raw else None
            except Exception:  # noqa: BLE001
                cur = None
            if not cur:
                continue
            if best and cur["src"] == best["src"]:
                stable += 1
            else:
                best, stable = cur, 0
            if stable >= 2:     # the same larger picture for about a second: fully loaded
                break
        if not best:
            log.warning("查看器里没有出现比 %sx%s 更大的图片，先返回缩略图", w, h)
        return best

    _CLOSE_VIEWER_BTN_JS = (
        "(function(){var d=document.querySelector('[role=dialog],[aria-modal=true]');"
        "if(!d)return 'none';"
        "var b=d.querySelector('button[aria-label=\"Close\" i],button[aria-label*=\"close\" i],"
        "button[aria-label*=\"关闭\"]');"
        "if(!b)return 'no-button';b.click();return 'clicked';})()"
    )
    _DIALOG_OPEN_JS = "!!document.querySelector('[role=dialog],[aria-modal=true]')"

    def _close_viewer(self):
        """关掉媒体查看器。

        视频查看器（data-hatch-media-lightbox）只认真实按键：JS 合成的 Escape 对它无效，
        所以先点对话框里的 Close，没关掉再补一次真实 Escape 键，最后才退回旧的合成事件。
        """
        if not self.page:
            return
        try:
            state = self.page.js(self._CLOSE_VIEWER_BTN_JS)
        except Exception:  # noqa: BLE001
            state = "error"
        if state == "none":
            return
        for attempt in ("button", "key"):
            if attempt == "key":
                try:
                    for kind in ("keyDown", "keyUp"):
                        self.page.send("Input.dispatchKeyEvent",
                                       {"type": kind, "key": "Escape", "code": "Escape",
                                        "windowsVirtualKeyCode": 27, "nativeVirtualKeyCode": 27})
                except Exception:  # noqa: BLE001
                    pass
            deadline = time.time() + 2.0
            while time.time() < deadline:
                try:
                    if not self.page.js(self._DIALOG_OPEN_JS):
                        return
                except Exception:  # noqa: BLE001
                    return
                time.sleep(0.2)
        try:
            self.page.js(self._CLOSE_VIEWER_JS)
        except Exception:  # noqa: BLE001
            pass

    # ---------------- 下载兜底 ----------------
    def _download_fallback(self, src: str, timeout: int = 180) -> str | None:
        directory = self.download_dir
        before = set(os.listdir(directory))
        # ponytail: fail closed when the selected result has no local download;
        # never click an unrelated/global button that can return the upload.
        clicked = self.page.js("""(function(src){
            var media=[...document.querySelectorAll('img,video')]
                .find(m=>(m.currentSrc||m.src||'')===src);
            var node=media && media.closest('[data-testid^="hatch-chat-attachment-presentation-"]');
            if(!node) return 'none';
            node=node.closest('[class*="group/widget-presentation"]')||node;
            var b=[...node.querySelectorAll('button,[role=button]')]
                .find(x=>/下载|保存|download/i.test(x.getAttribute('aria-label')||''));
            if(!b) return 'none';
            b.click();return 'ok';
        })(%s)""" % json.dumps(src))
        if clicked == "none":
            return None
        deadline = time.time() + timeout
        while time.time() < deadline:
            time.sleep(1.5)
            new = [f for f in (set(os.listdir(directory)) - before)
                   if not f.endswith(".crdownload")]
            if new:
                p = os.path.join(directory, max(
                    new, key=lambda f: os.path.getmtime(os.path.join(directory, f))))
                if os.path.getsize(p) > 0:
                    return p
        return None

    def _normalize_image(self, img: str) -> tuple[str, str]:
        """Normalize one reference file (image/video/audio/document) and enforce
        source, MIME, size and video-duration policy."""
        if not img:
            return "", "image/png"
        img = str(img).strip()

        def checked(data: bytes, mime: str, fallback: str = "image/png",
                    name: str = "") -> tuple[str, str]:
            mime = (mime or "").split(";", 1)[0].strip().lower()
            mime = _MIME_ALIASES.get(mime, mime)
            if mime in _GENERIC_MIMES:
                mime = (_sniff_mime(data)
                        or _MIME_ALIASES.get(mimetypes.guess_type(name)[0] or "",
                                             mimetypes.guess_type(name)[0] or "")
                        or "")
            if mime not in REFERENCE_MIME_EXT:
                raise MuseGenerationError(
                    f"参考文件类型不受支持（{mime or 'unknown'}）；"
                    "支持图片、视频(mp4/mov/webm/3gp)、音频(mp3/wav/m4a/ogg/flac/aac/opus)与 PDF/Word")
            if len(data) > MAX_REFERENCE_IMAGE_BYTES:
                raise MuseGenerationError(
                    f"单个参考素材超过 {MAX_REFERENCE_IMAGE_BYTES // _MIB} MiB 限制")
            if mime.startswith("video/"):
                seconds = _webm_duration(data) if mime == "video/webm" else _mp4_duration(data)
                if seconds is None or not math.isfinite(seconds) or seconds <= 0:
                    raise MuseGenerationError("无法确认参考视频时长，请提供带有效时长信息的 MP4/MOV/WebM/3GP 文件")
                if seconds > MAX_REFERENCE_VIDEO_SECONDS:
                    raise MuseGenerationError(
                        f"参考视频时长 {seconds:.0f} 秒，超过 {MAX_REFERENCE_VIDEO_SECONDS} 秒限制")
            return base64.b64encode(data).decode("ascii"), mime

        if img.startswith("data:"):
            head, sep, payload = img.partition(",")
            if not sep:
                raise MuseGenerationError("参考图 Data URL 格式无效")
            mime = head[5:].split(";", 1)[0]
            try:
                data = (base64.b64decode(payload.strip(), validate=True)
                        if ";base64" in head.lower()
                        else urllib.parse.unquote_to_bytes(payload))
            except (binascii.Error, ValueError) as exc:
                raise MuseGenerationError("参考图 Data URL 编码无效") from exc
            return checked(data, mime)

        if img.startswith(("http://", "https://")):
            try:
                req = urllib.request.Request(img, headers={"User-Agent": "Mozilla/5.0"})
                response = (urllib.request.urlopen(req, timeout=20)
                            if self.cfg.ref_image_private_fetch
                            else _open_public_ref_image(img))
                with response as resp:
                    declared = resp.headers.get("Content-Type")
                    mime = resp.headers.get_content_type() if declared else ""
                    data = resp.read(MAX_REFERENCE_IMAGE_BYTES + 1)
                return checked(data, mime, name=urllib.parse.urlsplit(img).path)
            except (RefImageSafetyError, MuseGenerationError):
                raise
            except Exception as exc:
                raise MuseGenerationError(
                    f"下载远程参考图失败: {type(exc).__name__}") from exc

        # Raw Base64 contains no server-side path and remains safe in restricted mode.
        try:
            return checked(base64.b64decode(img, validate=True), "")
        except (binascii.Error, ValueError):
            pass

        if not self.cfg.ref_image_local_files:
            raise RefImageSafetyError(
                "参考图本地路径被拒绝；如确需读取服务器文件，请显式设置 "
                "MUSE2API_REF_IMAGE_LOCAL_FILES=1")
        if os.path.isfile(img):
            try:
                if os.path.getsize(img) > MAX_REFERENCE_IMAGE_BYTES:
                    raise MuseGenerationError(
                        f"单个参考素材超过 {MAX_REFERENCE_IMAGE_BYTES // _MIB} MiB 限制")
                with open(img, "rb") as f:
                    return checked(f.read(MAX_REFERENCE_IMAGE_BYTES + 1),
                                   mimetypes.guess_type(img)[0] or "", name=img)
            except MuseGenerationError:
                raise
            except Exception as exc:
                raise MuseGenerationError(
                    f"读取本地参考图失败: {type(exc).__name__}") from exc
        raise MuseGenerationError("参考图必须是 URL、Data URL、本地图片或有效 Base64")

    def _clear_attachments(self):
        """清除聊天输入框里遗留的附件缩略图（兼容中/英文 UI）。"""
        try:
            self.page.js(
                "(function(){"
                "var btns=Array.from(document.querySelectorAll('button[aria-label]')).filter(function(b){"
                "var al=b.getAttribute('aria-label')||'';"
                "return /remove\\s*attachment|移除附件|删除附件|移除|删除/i.test(al);"
                "});"
                "btns.forEach(function(b){b.click();});"
                "Array.from(document.querySelectorAll('input[type=\"file\"]')).forEach(function(inp){inp.value='';});"
                "return btns.length;"
                "})()")
            time.sleep(0.3)
        except Exception:
            pass

    # 新版 muse 页面已没有 hatch-composer-placeholder-overlay，也不包 <form>：
    # 输入框所在容器是 textarea 往上第二层，附件的「Remove attachment」按钮在那里。
    # 旧结构（overlay / form）优先，新结构从 textarea 逐级向上找最近的一层。
    _COMPOSER_ROOTS_JS = """
        function __composerRoots(){
            var ov = document.querySelector('[data-testid="hatch-composer-placeholder-overlay"]');
            var legacy = ov ? (ov.closest('form') || ov.parentElement.parentElement.parentElement) : null;
            if (legacy) return [legacy];
            var ta = document.querySelector('textarea');
            if (!ta) return [];
            var form = ta.closest('form');
            if (form) return [form];
            var out = [], el = ta.parentElement;
            for (var i = 0; i < 4 && el && el !== document.body; i++) { out.push(el); el = el.parentElement; }
            return out;
        }
    """

    _FILE_INPUT_JS = "(function(){" + _COMPOSER_ROOTS_JS + """
        var inputs = Array.from(document.querySelectorAll('input[type="file"]'));
        var roots = __composerRoots();
        for (var r of roots) {
            var hit = inputs.find(function(x){ return r.contains(x); });
            if (hit) return hit;
        }
        return null;
    })()"""

    _ATTACHED_COUNT_JS = "(function(){" + _COMPOSER_ROOTS_JS + """
        var rx = /remove\\s*attachment|移除附件|删除附件/i;
        var bubble = '[class*=chat-user-bubble], [class*="group/msg"], [class*=hatch-chat-groupable-bubble]';
        var roots = __composerRoots();
        for (var r of roots) {
            var n = Array.from(r.querySelectorAll('button[aria-label]')).filter(function(b){
                return rx.test(b.getAttribute('aria-label') || '') && !b.closest(bubble);
            }).length;
            if (n) return n;
        }
        return 0;
    })()"""

    _COMPOSER_ALERT_JS = "(function(){" + _COMPOSER_ROOTS_JS + """
        var rx = /too\\s+large\\s+to\\s+attach|too\\s+large\\s*\\(\\d+\\s*MP\\)|failed\\s+to\\s+attach|file\\s+size\\s+is\\s+limited|video\\s+size\\s+is\\s+limited|couldn['’]t\\s+(?:upload|attach)|unsupported\\s+file\\s+type|图片过大|文件过大|无法附加/i;
        var bubble = '[class*=chat-user-bubble], [class*="group/msg"], [class*=hatch-chat-groupable-bubble]';
        var roots = __composerRoots();
        var scopes = [];
        for (var r of roots) {
            scopes.push(r);
            if (r.parentElement && r.parentElement !== document.body) scopes.push(r.parentElement);
        }
        for (var sc of scopes) {
            var nodes = sc.querySelectorAll('[role="alert"], [role="status"], p, span, div');
            for (var el of nodes) {
                if (el.closest(bubble)) continue;
                if (el.children && el.children.length > 3) continue;
                var t = (el.innerText || el.textContent || '').trim();
                if (t && t.length <= 240 && rx.test(t)) return t;
            }
        }
        return '';
    })()"""

    def _read_composer_alert(self) -> str:
        try:
            val = self.page.js(self._COMPOSER_ALERT_JS)
        except Exception:
            return ""
        return val.strip() if isinstance(val, str) else ""

    def _fit_images_to_inline_budget(
        self, files: list[tuple[int, bytes, str]], upload_dir: str
    ) -> tuple[list[tuple[int, bytes, str]], set[str]]:
        """Pre-compress oversized image attachments so the batch fits Muse's 8 MiB inline cap."""
        img_positions = [i for i, (_, _, mime) in enumerate(files) if mime.startswith("image/")]
        extra_hashes: set[str] = set()
        if not img_positions:
            return files, extra_hashes
        non_img_inline = sum(
            len(data) for _, data, mime in files
            if not mime.startswith("image/") and len(data) < 4 * _MIB
        )
        total_budget = max(4 * _MIB, MUSE_IMAGE_INLINE_BUDGET_BYTES - min(2 * _MIB, non_img_inline))
        budgets = _allocate_inline_budgets([len(files[i][1]) for i in img_positions], total_budget)
        out = list(files)
        for img_idx, file_pos in enumerate(img_positions):
            index, data, mime = out[file_pos]
            limit = budgets[img_idx]
            if len(data) <= limit:
                continue
            extra_hashes.add(hashlib.sha256(data).hexdigest())
            compressed = _compress_image_to_budget(data, mime, limit, upload_dir, f"ref_{index}")
            if compressed is not None:
                new_data, new_mime = compressed
                log.info(
                    "参考图 #%d 超出 Muse 8 MiB 内联预算（%.2f MiB > %.2f MiB，%s），已预压缩为 JPEG（%.2f MiB）",
                    index, len(data) / _MIB, limit / _MIB, mime, len(new_data) / _MIB,
                )
                out[file_pos] = (index, new_data, new_mime)
        return out, extra_hashes

    def _set_input_files(self, paths: list[str]):
        """用 CDP 直接把磁盘文件交给上传控件（大视频不再经 base64 注入页面）。"""
        res = self.page.send("Runtime.evaluate", {
            "expression": self._FILE_INPUT_JS, "returnByValue": False})
        object_id = (res.get("result", {}).get("result", {}) or {}).get("objectId")
        if not object_id:
            raise MuseGenerationError("找不到上传控件，已停止生成")
        self.page.send("DOM.setFileInputFiles",
                       {"files": paths, "objectId": object_id}, timeout=60)

    def _attach_images(self, image_data: list[str]) -> dict | None:
        """逐个附加参考素材（图片/视频/音频/文档），并确认全部进入输入框。

        返回 {"dir": 临时目录, "hashes": 素材 sha256 集合}；调用方在生成结束后
        删除临时目录（Chromium 在发送时才读取文件内容），并用 hashes 防止把
        刚上传的素材当成生成结果交付。
        """
        if len(image_data) > MAX_REFERENCE_IMAGES:
            raise MuseGenerationError(f"参考素材最多 {MAX_REFERENCE_IMAGES} 个")
        files = []
        total_bytes = 0
        for index, value in enumerate(image_data):
            if not value:
                continue
            b64, mime = self._normalize_image(value)
            if not b64:
                raise MuseGenerationError(f"第 {index + 1} 个参考素材读取失败，已停止生成")
            try:
                data = base64.b64decode(b64, validate=True)
            except (binascii.Error, ValueError) as exc:
                raise MuseGenerationError(f"第 {index + 1} 个参考素材编码无效") from exc
            total_bytes += len(data)
            if total_bytes > MAX_REFERENCE_TOTAL_BYTES:
                raise MuseGenerationError(
                    f"参考素材总大小超过 {MAX_REFERENCE_TOTAL_BYTES // _MIB} MiB 限制")
            files.append((index + 1, data, mime))
        if not files:
            return None

        self._clear_attachments()
        # Snap Chromium cannot read the host's /tmp; profile_dir is shared with it.
        os.makedirs(self.cfg.profile_dir, exist_ok=True)
        upload_dir = tempfile.mkdtemp(prefix="muse2api-refs-", dir=self.cfg.profile_dir)
        hashes = set()
        file_paths = []
        try:
            files, pre_hashes = self._fit_images_to_inline_budget(files, upload_dir)
            hashes.update(pre_hashes)
            for index, data, mime in files:
                path = os.path.join(
                    upload_dir, f"reference_{index}{REFERENCE_MIME_EXT.get(mime, '.bin')}")
                with open(path, "wb") as f:
                    f.write(data)
                hashes.add(hashlib.sha256(data).hexdigest())
                file_paths.append(path)
        except Exception as e:
            shutil.rmtree(upload_dir, ignore_errors=True)
            raise MuseGenerationError("附加参考素材失败，已停止生成") from e

        try:
            # A remove button proves attachment presence, not upstream processing success.
            # Wait for each file to mount before feeding the next one so rapid consecutive
            # DOM.setFileInputFiles calls do not overwrite React's in-flight upload state.
            deadline = time.monotonic() + max(30.0, 15.0 * len(file_paths))
            attached_count = 0
            for expected, path in enumerate(file_paths, 1):
                try:
                    self._set_input_files([path])
                except MuseGenerationError:
                    raise
                except Exception as e:
                    raise MuseGenerationError("附加参考素材失败，已停止生成") from e
                retry_at = time.monotonic() + 8.0
                retried = False
                while time.monotonic() < deadline:
                    attached_count = int(self.page.js(self._ATTACHED_COUNT_JS) or 0)
                    if attached_count >= expected:
                        break
                    alert_text = self._read_composer_alert()
                    if alert_text:
                        time.sleep(0.5)
                        attached_count = int(self.page.js(self._ATTACHED_COUNT_JS) or 0)
                        if attached_count >= expected:
                            break
                        raise MuseAttachmentRejectedError(
                            f"参考素材被 Muse 拒绝（{attached_count}/{len(file_paths)}）: {alert_text}")
                    if not retried and time.monotonic() >= retry_at:
                        retried = True
                        try:
                            self._set_input_files([path])
                        except MuseGenerationError:
                            raise
                        except Exception as e:
                            raise MuseGenerationError("附加参考素材失败，已停止生成") from e
                    time.sleep(0.3)
                else:
                    raise MuseGenerationError(
                        f"参考素材上传未确认（{attached_count}/{len(file_paths)}），已停止生成")
                if expected < len(file_paths):
                    time.sleep(0.25)
            time.sleep(0.5)
            return {"dir": upload_dir, "hashes": hashes}
        except Exception:
            shutil.rmtree(upload_dir, ignore_errors=True)
            raise

    def _attach_image(self, image_data: str):
        """Backward-compatible single-reference wrapper."""
        self._attach_images([image_data])
    # ---------------- 主流程 ----------------
    def generate(self, cookies: dict, prompt: str, expect: str = "image",
                 timeout: int = 240, expires: dict | None = None, account_id: str | None = None,
                 on_progress=None, reference_image: str | None = None,
                 reference_images: list[str] | None = None,
                 stop_event=None) -> dict:
        deadline = time.monotonic() + timeout
        self.ensure_page(cookies, expires, account_id=account_id)
        self.reset_thread(for_chat=False)
        self._scroll_bottom()
        refs = list(reference_images or ([] if not reference_image else [reference_image]))
        upload = self._attach_images(refs) if refs else None
        if not refs:
            self._clear_attachments()
        try:
            return self._generate_attached(prompt, expect, deadline, on_progress,
                                           stop_event, (upload or {}).get("hashes") or set())
        finally:
            if upload:
                shutil.rmtree(upload["dir"], ignore_errors=True)

    def _generate_attached(self, prompt: str, expect: str, deadline: float,
                           on_progress, stop_event, upload_hashes: set) -> dict:
        atts_before = self.attachments()
        baseline_sources = {a.get(k) for a in atts_before for k in ("src", "vSrc", "iSrc") if a.get(k)}
        base = atts_before[-1] if atts_before else {}
        baseline_src = base.get("src") or ""
        base_agent_cnt = self._agent_count()
        if time.monotonic() >= deadline:
            raise MuseGenerationError("任务准备超时，已停止发送")
        if self._send(prompt) not in ("clicked", "enter-sent"):
            raise MuseGenerationError("提示词发送未确认，已停止生成")
        os.makedirs(self.cfg.media_dir, exist_ok=True)
        base_media_att_cnt = 0
        for a in atts_before:
            tid = (a.get("tid") or "").lower()
            has_video = bool(a.get("hasVideo"))
            src = a.get("src") or ""
            v_src = a.get("vSrc") or ""
            is_doc_file = ("presentation-file" in tid) or tid.endswith("-file")
            if expect == "video":
                is_card = (has_video or bool(v_src) or src.endswith((".mp4", ".webm", ".mov"))
                           or bool(a.get("videoWrapper")) or ("video" in tid))
            else:
                is_card = (not is_doc_file) and (
                    ("image" in tid) or (not has_video and not src.endswith((".mp4", ".webm", ".mov")))
                )
            if is_card:
                base_media_att_cnt += 1
        # 页面若把刚上传的素材渲染成"结果"，按哈希识别出来并继续等待真正的成品
        while time.monotonic() < deadline:
            if stop_event is not None and stop_event.is_set():
                raise MuseGenerationError("任务已取消")
            att = self._wait_attachment(
                baseline_src, max(0, deadline - time.monotonic()), expect, on_progress=on_progress,
                base_agent_cnt=base_agent_cnt, base_att_cnt=base_media_att_cnt,
                stop_event=stop_event, baseline_sources=baseline_sources
            )
            if not att:
                self._debug_dump("no-attachment")
                raise MuseGenerationError("等待生成超时，未出现新的生成结果")

            try:
                data = mime = url = None
                selected_src = (att.get("vSrc") if expect == "video" else None) or att.get("src") or ""
                out_w, out_h = att.get("w"), att.get("h")
                full = self._full_image_src(att) if expect == "image" else None
                if full:
                    try:
                        data, mime, url = self.extract_bytes(full["src"], expect=expect)
                        if data and hashlib.sha256(data).hexdigest() in upload_hashes:
                            log.warning("查看器原图命中参考素材哈希，丢弃查看器结果并回退读取成品卡片缩略图")
                            data = mime = url = None
                        else:
                            out_w, out_h = full["w"], full["h"]
                            log.info("取到原图 %sx%s（聊天里的缩略图 %sx%s）", full["w"], full["h"], att.get("w"), att.get("h"))
                    except Exception:  # noqa: BLE001
                        data = mime = url = None
                        log.warning("原图读取失败，改用缩略图")
                    self._close_viewer()
                try:
                    if not data:
                        data, mime, url = self.extract_bytes(selected_src, expect=expect)
                except Exception:  # noqa: BLE001
                    self._debug_dump("extract-fail")

                if data and hashlib.sha256(data).hexdigest() in upload_hashes:
                    log.warning("命中的附件是本次上传的参考素材，忽略并继续等待: %s", selected_src[:80])
                    baseline_sources |= {att.get(k) for k in ("src", "vSrc", "iSrc") if att.get(k)}
                    time.sleep(0.1)
                    continue

                if data:
                    ext = self._pick_ext(mime, url, expect)
                    name = f"{uuid.uuid4().hex}{ext}"
                    dst = os.path.join(self.cfg.media_dir, name)
                    with open(dst, "wb") as f:
                        f.write(data)
                    kind = "video" if ext in (".mp4", ".webm", ".mov") else "image"
                    if expect == "video" and kind != "video":
                        raise MuseGenerationError(f"期望生成视频，但提取成品类型为图片 ({ext})，拒绝以图片冒充视频交付")
                    return {"path": dst, "filename": name, "size": len(data), "ext": ext, "mime": mime,
                            "kind": kind,
                            "via": "blob", "attachment": att.get("tid"),
                            "w": out_w, "h": out_h}

                path = self._download_fallback(selected_src)
                if not path:
                    raise MuseGenerationError("已生成但未能取回文件")
                with open(path, "rb") as f:
                    digest = hashlib.sha256(f.read()).hexdigest()
                if digest in upload_hashes:
                    os.remove(path)
                    log.warning("下载到的文件是本次上传的参考素材，忽略并继续等待")
                    baseline_sources |= {att.get(k) for k in ("src", "vSrc", "iSrc") if att.get(k)}
                    time.sleep(0.1)
                    continue
                ext = os.path.splitext(path)[1].lower() or ".bin"
                name = f"{uuid.uuid4().hex}{ext}"
                dst = os.path.join(self.cfg.media_dir, name)
                shutil.move(path, dst)
                kind = "video" if ext in (".mp4", ".webm", ".mov") else "image"
                if expect == "video" and kind != "video":
                    raise MuseGenerationError(f"期望生成视频，但下载成品类型为图片 ({ext})，拒绝以图片冒充视频交付")
                return {"path": dst, "filename": name, "size": os.path.getsize(dst), "ext": ext, "mime": "",
                        "kind": kind,
                        "via": "download", "attachment": att.get("tid"),
                        "w": att.get("w"), "h": att.get("h")}
            finally:
                # 视频结果是从查看器里取的：无论成功失败都关掉查看器，
                # 免得残留对话框里的旧视频被下一个任务当成结果。
                if att.get("viewer"):
                    self._close_viewer()
        raise MuseGenerationError("页面只返回了本次上传的参考素材，未出现新的生成结果")

    @staticmethod
    def _pick_ext(mime: str, url: str, expect: str) -> str:
        m = (mime or "").lower()
        for key, ext in (("mp4", ".mp4"), ("webm", ".webm"), ("png", ".png"),
                         ("jpeg", ".jpg"), ("jpg", ".jpg"), ("webp", ".webp"),
                         ("gif", ".gif")):
            if key in m:
                return ext
        for e in (".mp4", ".webm", ".png", ".jpg", ".webp"):
            if e in (url or "").lower():
                return e
        return ".mp4" if expect == "video" else ".png"

    def _debug_dump(self, tag: str):
        try:
            info = self.page.js(
                "JSON.stringify({atts:[...document.querySelectorAll('" + ATT_SEL + "')]"
                ".map(function(a){var m=a.querySelector('img,video');return {"
                "tid:a.getAttribute('data-testid'),"
                "src:m?(m.currentSrc||m.src||'').slice(0,60):''};}),"
                "buttons:[...document.querySelectorAll('button,[role=button]')]"
                ".filter(b=>b.offsetParent!==null)"
                ".map(b=>b.getAttribute('aria-label')||b.innerText.trim().slice(0,20))"
                ".filter(Boolean).slice(-40),"
                "agentHtml:(()=>{var bs=[...document.querySelectorAll('div[class*=\"hatch-chat-groupable-bubble\"]')]"
                ".filter(b=>/hatch-agent-bubble-bg/.test(b.className||''));"
                "return bs.length?(bs[bs.length-1].outerHTML||'').slice(0,6000):'';})(),"
                "dialogs:[...document.querySelectorAll('[role=dialog],[aria-modal=true]')].length,"
                "tail:document.body.innerText.slice(-500)})")
            with open(os.path.join(self.cfg.data_dir, f"debug-{tag}.json"), "w",
                      encoding="utf-8") as f:
                f.write(str(info))
        except Exception:  # noqa: BLE001
            pass

    # ---------------- 邀请码：抓取与兑换 ----------------
    # muse.ai 实测（2026-12 前端 bundle + 已登录账号只读验证）：
    #   GET  /api/hatch/invite            → 当前账号的邀请信息
    #        {invite_state: ELIGIBLE|EXHAUSTED|NOT_ELIGIBLE, code, invite_link,
    #         max_uses, use_count, uses_remaining, has_redeemed_invite_code, ...}
    #        code 为 6~16 位大写字母数字（前端规范化 trim().toUpperCase()，^[A-Z0-9]{6,16}$）
    #   POST /api/hatch/invite-code/redeem {code, supportsRedemptionStatus: true}
    #        成功 {success: true, redemptionStatus: redeemed|pending}
    #        失败 {success: false, reason: invalid|used_up|revoked|already_redeemed|
    #              window_expired|rate_limited|unavailable}
    #   兑换入口：Settings → General →「Redeem invite code」，仅当本账号尚未兑换过
    #   （has_redeemed_invite_code=false）时显示；已兑换账号看不到该入口。
    _INVITE_CODE_RE = re.compile(r"^[A-Z0-9]{6,16}$")

    def _invite_fetch(self, path: str, method: str = "GET", body: dict | None = None,
                      timeout: float = 30.0) -> dict:
        """在该账号自己的页面上下文里同源 fetch（沿用该账号代理、指纹与 cookie）。"""
        opts = {"method": method, "cache": "no-store", "credentials": "same-origin"}
        if body is not None:
            opts["headers"] = {"Content-Type": "application/json"}
            opts["body"] = json.dumps(body)
        expr = ("(async()=>{try{const r=await fetch(%s,%s);const t=await r.text();"
                "return JSON.stringify({status:r.status,text:t.slice(0,20000)});}"
                "catch(e){return JSON.stringify({status:0,error:String(e&&e.name||e)});}})()"
                % (json.dumps(path), json.dumps(opts)))
        raw = self.page.js(expr, await_promise=True, timeout=timeout)
        try:
            res = json.loads(raw) if isinstance(raw, str) else {}
        except ValueError:
            res = {}
        payload = None
        text = res.get("text")
        if isinstance(text, str) and text.strip():
            try:
                payload = json.loads(text)
            except ValueError:
                payload = None
        return {"status": int(res.get("status") or 0), "json": payload,
                "error": res.get("error")}

    @staticmethod
    def _invite_int(value):
        return _invite_int(value)

    @staticmethod
    def _normalize_invite_code(value) -> str | None:
        if not isinstance(value, str):
            return None
        code = value.strip().upper()
        return code if MuseEngine._INVITE_CODE_RE.match(code) else None

    def _extract_invite_codes_from_page(self) -> list[str]:
        """DOM 兜底：从页面可见文本 / 输入框 / 链接中识别邀请码。"""
        import invites
        try:
            blob = self.page.js("""(() => {
                const parts = [document.body ? (document.body.innerText || '') : ''];
                for (const e of document.querySelectorAll('input,textarea')) {
                    const hint = ((e.getAttribute('aria-label') || '') + ' ' + (e.getAttribute('placeholder') || '') + ' ' + (e.name || ''));
                    if (e.value && /invitation code|invite code|邀请码|邀請碼/i.test(hint)) parts.push('Code: ' + e.value);
                }
                for (const a of document.querySelectorAll('a[href]')) parts.push(a.getAttribute('href') || '');
                return parts.join('\\n').slice(0, 20000);
            })()""") or ""
        except Exception:  # noqa: BLE001
            return []
        # 页面正文噪声较多：只接受带标签（Code:/邀请码）或链接形式的邀请码
        codes = []
        for m in invites._LABELED_RE.finditer(blob):
            c = self._normalize_invite_code(m.group(1))
            if c and c not in codes:
                codes.append(c)
        for m in invites._LINK_RE.finditer(blob):
            c = self._normalize_invite_code(m.group(1))
            if c and c not in codes:
                codes.append(c)
        return codes

    def scan_account_invites(self, account: dict) -> dict:
        """读取一个账号在 muse.ai 上的邀请码（只读 GET，不生成、不兑换）。"""
        aid = account.get("id")
        self._close_page()
        self._ensure_local().invite_busy = True
        try:
            self.ensure_page(account.get("cookies") or {}, account.get("cookies_exp"),
                             account_id=aid)
            res = self._invite_fetch("/api/hatch/invite", "GET")
            data = res.get("json") if isinstance(res.get("json"), dict) else None
            records: list[dict] = []
            info: dict = {"http_status": res.get("status"), "via": None}
            if res.get("status") == 200 and data is not None:
                info.update({
                    "invite_state": data.get("invite_state"),
                    "has_redeemed_invite_code": data.get("has_redeemed_invite_code"),
                    "max_uses": data.get("max_uses"),
                    "use_count": data.get("use_count"),
                    "uses_remaining": data.get("uses_remaining"),
                })
                code = self._normalize_invite_code(data.get("code"))
                if code:
                    state = str(data.get("invite_state") or "").upper()
                    remaining = _invite_int(data.get("uses_remaining"))
                    max_uses = _invite_int(data.get("max_uses"))
                    use_count = _invite_int(data.get("use_count"))
                    exhausted = state == "EXHAUSTED" or remaining == 0
                    note = f"muse_state={state or 'unknown'}"
                    if use_count is not None and max_uses is not None:
                        note += f"; uses={use_count}/{max_uses}"
                    records.append({"code": code, "status": "used" if exhausted else "unused",
                                    "source_account_id": aid, "muse_status": state or None,
                                    "note": note, "max_uses": max_uses,
                                    "uses_remaining": remaining, "use_count": use_count})
                    info["via"] = "api"
                    info["uses_remaining"] = remaining
            if not records and res.get("status") == 200:
                for code in self._extract_invite_codes_from_page():
                    records.append({"code": code, "status": "unused",
                                    "source_account_id": aid, "muse_status": None,
                                    "note": "dom"})
                if records:
                    info["via"] = "dom"
            if res.get("status") in (401, 403):
                info["error"] = "Muse 返回未授权，账号会话可能已失效"
            elif res.get("status") == 0:
                info["error"] = "邀请接口请求失败"
            elif res.get("status") != 200:
                info["error"] = f"邀请接口返回 HTTP {res.get('status')}"
            return {"account_id": aid, "invites": records, **info}
        finally:
            self._ensure_local().invite_busy = False
            self._close_page()

    @staticmethod
    def _classify_redeem_response(status: int, payload) -> dict:
        """把兑换接口响应归类为 outcome。"""
        data = payload if isinstance(payload, dict) else {}
        if status == 0:
            return {"outcome": "error", "reason": "network"}
        if data.get("success") is True and 200 <= status < 300:
            rs = data.get("redemptionStatus")
            return {"outcome": "success", "reason": rs if rs in ("redeemed", "pending") else "redeemed"}
        reason = data.get("reason") if isinstance(data.get("reason"), str) else None
        if status == 401:
            return {"outcome": "error", "reason": "unauthorized"}
        if reason in ("invalid", "used_up", "revoked"):
            return {"outcome": "invalid", "reason": reason}
        if reason == "already_redeemed":
            return {"outcome": "already_redeemed", "reason": reason}
        if reason == "window_expired":
            return {"outcome": "window_expired", "reason": reason}
        if reason == "rate_limited" or status == 429:
            return {"outcome": "retry", "reason": "rate_limited"}
        if reason == "unavailable" or status == 403 or status >= 500:
            return {"outcome": "retry", "reason": reason or f"http_{status}"}
        if status == 404:
            return {"outcome": "no_api", "reason": "http_404"}
        return {"outcome": "error", "reason": reason or f"http_{status}"}

    _INVITE_GATE_JS = r"""(() => {
        const vis = e => e.getClientRects().length > 0;
        const inputs = [...document.querySelectorAll('input,textarea')].filter(vis);
        const hit = inputs.find(e => /invitation code|invite code|邀请码|邀請碼/i.test(
            (e.getAttribute('aria-label') || '') + ' ' + (e.getAttribute('placeholder') || '') + ' ' + (e.name || '')));
        const t = document.body ? (document.body.innerText || '') : '';
        const text = /enter invitation code|redeem (an |a )?invite code|redeem a code|have an invite code|输入邀请码|輸入邀請碼/i.test(t);
        const chat = !!document.querySelector('textarea');
        const path = location.pathname || '';
        return JSON.stringify({gate: !!hit || (text && !chat), input: !!hit, path});
    })()"""

    def _redeem_invite_via_dom(self, code: str) -> dict:
        """API 不可用时的兜底：在页面上的邀请码输入框填入并提交，读取反馈文本。"""
        fill = """(() => {
            const vis = e => e.getClientRects().length > 0;
            const inputs = [...document.querySelectorAll('input,textarea')].filter(vis);
            const el = inputs.find(e => /invitation code|invite code|邀请码|邀請碼/i.test(
                (e.getAttribute('aria-label') || '') + ' ' + (e.getAttribute('placeholder') || '') + ' ' + (e.name || '')));
            if (!el) return false;
            el.focus();
            const proto = el instanceof HTMLTextAreaElement ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
            Object.getOwnPropertyDescriptor(proto, 'value').set.call(el, %s);
            el.dispatchEvent(new Event('input', {bubbles: true}));
            el.dispatchEvent(new Event('change', {bubbles: true}));
            return true;
        })()""" % json.dumps(code)
        try:
            if not self.page.js(fill):
                return {"outcome": "error", "reason": "no_input"}
            time.sleep(0.4)
            clicked = self.page.js("""(() => {
                const vis = e => e.getClientRects().length > 0;
                const b = [...document.querySelectorAll('button,[role=button]')].filter(vis)
                    .find(e => !e.disabled && /^(redeem|redeem code|submit|continue|兑换|兌換|提交|继续)$/i.test((e.innerText || e.getAttribute('aria-label') || '').trim()));
                if (!b) return false;
                b.click();
                return true;
            })()""")
            if not clicked:
                for typ in ("keyDown", "keyUp"):
                    self.page.send("Input.dispatchKeyEvent", {
                        "type": typ, "key": "Enter", "code": "Enter",
                        "windowsVirtualKeyCode": 13, "nativeVirtualKeyCode": 13,
                        **({"text": "\r"} if typ == "keyDown" else {})})
            deadline = time.monotonic() + 15.0
            while time.monotonic() < deadline:
                time.sleep(0.6)
                t = (self.page.js("document.body ? document.body.innerText : ''") or "")
                low = t.lower()
                if re.search(r"redemption was successful|successfully redeemed|congratulations", low):
                    return {"outcome": "success", "reason": "redeemed", "via": "dom"}
                if re.search(r"already redeemed", low):
                    return {"outcome": "already_redeemed", "reason": "already_redeemed", "via": "dom"}
                if re.search(r"used up", low):
                    return {"outcome": "invalid", "reason": "used_up", "via": "dom"}
                if re.search(r"turned off|revoked", low):
                    return {"outcome": "invalid", "reason": "revoked", "via": "dom"}
                if re.search(r"time to redeem .* has passed", low):
                    return {"outcome": "window_expired", "reason": "window_expired", "via": "dom"}
                if re.search(r"(?:invite(?:ation)? code|code).{0,48}(?:invalid|not valid|isn't valid|is not valid)|(?:invalid|not valid).{0,48}(?:invite(?:ation)? code)|couldn.t find (?:that |this )?(?:invite|code)|isn't a valid", low):
                    return {"outcome": "invalid", "reason": "invalid", "via": "dom"}
            return {"outcome": "error", "reason": "no_feedback", "via": "dom"}
        except Exception as e:  # noqa: BLE001
            return {"outcome": "error", "reason": type(e).__name__, "via": "dom"}

    def redeem_invite_code(self, account: dict, code: str) -> dict:
        """用该账号自己的代理与指纹，在 muse.ai 上兑换一个邀请码。不直接修改邀请码池。"""
        aid = account.get("id")
        norm = self._normalize_invite_code(code)
        if not norm:
            return {"account_id": aid, "code": None, "outcome": "invalid_format",
                    "reason": "邀请码格式无效（应为 6~16 位字母或数字）"}
        self._close_page()
        self._ensure_local().invite_busy = True
        try:
            self.ensure_page(account.get("cookies") or {}, account.get("cookies_exp"),
                             account_id=aid)
            before = self._invite_fetch("/api/hatch/invite", "GET")
            bdata = before.get("json") if isinstance(before.get("json"), dict) else {}
            if before.get("status") == 200 and bdata.get("has_redeemed_invite_code") is True:
                return {"account_id": aid, "code": norm, "outcome": "already_redeemed",
                        "reason": "该账号已经兑换过邀请码"}
            own = self._normalize_invite_code(bdata.get("code"))
            if own and own == norm:
                return {"account_id": aid, "code": norm, "outcome": "own_code",
                        "reason": "不能兑换账号自己的邀请码"}
            res = self._invite_fetch("/api/hatch/invite-code/redeem", "POST",
                                     {"code": norm, "supportsRedemptionStatus": True})
            result = self._classify_redeem_response(res.get("status"), res.get("json"))
            result["via"] = "api"
            result["http_status"] = res.get("status")
            if result["outcome"] == "no_api":
                result = self._redeem_invite_via_dom(norm)
            if result["outcome"] == "success":
                after = self._invite_fetch("/api/hatch/invite", "GET")
                adata = after.get("json") if isinstance(after.get("json"), dict) else {}
                if after.get("status") == 200:
                    result["has_redeemed_invite_code"] = adata.get("has_redeemed_invite_code")
            return {"account_id": aid, "code": norm, **result}
        finally:
            self._ensure_local().invite_busy = False
            self._close_page()

    @staticmethod
    def auto_redeem_enabled() -> bool:
        return (os.environ.get("MUSE2API_AUTO_REDEEM_INVITE", "0") or "").strip().lower() in (
            "1", "true", "yes", "on")

    def maybe_auto_redeem_invite(self, account_id: str | None) -> dict | None:
        """页面出现邀请码兑换入口/门槛且开启自动兑换时，从池中取一个 unused 邀请码尝试一次。

        每个账号进程内最多自动尝试一次；失败不影响原有页面流程。
        """
        if not account_id or not self.auto_redeem_enabled():
            return None
        local = self._ensure_local()
        if getattr(local, "invite_busy", False) or self.page is None:
            return None
        lock = getattr(self, "_auto_redeem_lock", None)
        if lock is None:
            lock = self._auto_redeem_lock = threading.Lock()
        tried = getattr(self, "_auto_redeem_tried", None)
        if tried is None:
            tried = self._auto_redeem_tried = set()
        with lock:
            if account_id in tried:
                return None
        try:
            gate = json.loads(self.page.js(self._INVITE_GATE_JS) or "{}")
        except Exception:  # noqa: BLE001
            return None
        if not gate.get("gate"):
            return None
        import invites
        pool = invites.default_store(self.cfg)
        claimed = None
        try:
            st = self._invite_fetch("/api/hatch/invite", "GET")
            sdata = st.get("json") if isinstance(st.get("json"), dict) else {}
            if st.get("status") == 200 and sdata.get("has_redeemed_invite_code") is True:
                with lock:
                    tried.add(account_id)
                return {"outcome": "already_redeemed"}
            own = self._normalize_invite_code(sdata.get("code"))
            claimed = pool.claim_unused(account_id)
            if not claimed:
                log.info("检测到邀请码兑换入口，但邀请码池没有可用邀请码")
                return {"outcome": "no_code"}
            code = claimed["code"]
            if own and own == code:
                pool.release_claim(code)
                claimed = None
                with lock:
                    tried.add(account_id)
                return {"outcome": "own_code", "code": code}
            with lock:
                tried.add(account_id)
            res = self._invite_fetch("/api/hatch/invite-code/redeem", "POST",
                                     {"code": code, "supportsRedemptionStatus": True})
            result = self._classify_redeem_response(res.get("status"), res.get("json"))
            if result["outcome"] == "no_api":
                result = self._redeem_invite_via_dom(code)
            if result["outcome"] == "success":
                pool.record_redemption(code, account_id)
            elif result["outcome"] == "invalid":
                pool.mark_invalid(code, result.get("reason"))
            else:
                pool.release_claim(code)
            claimed = None
            log.info("自动兑换邀请码结果：%s（%s）", result.get("outcome"), result.get("reason"))
            result["code"] = code
            return result
        except Exception as e:  # noqa: BLE001
            if claimed and claimed.get("code"):
                try:
                    pool.release_claim(claimed["code"])
                except Exception:  # noqa: BLE001
                    pass
            log.warning("自动兑换邀请码失败（%s）", type(e).__name__)
            return {"outcome": "error", "reason": type(e).__name__}
