"""按账号持久化的浏览器指纹隔离。

设计要点：
- muse2api 只启动一个共享 Chromium 进程，各账号通过 ``Target.createBrowserContext``
  隔离。因此进程级启动参数无法做到“按账号不同”，按账号的差异全部通过该账号页面
  会话上的 CDP Emulation 覆盖 + ``Page.addScriptToEvaluateOnNewDocument`` 注入实现。
  启动参数只加入与账号无关、且不与现有参数冲突的反自动化开关。
- 每个账号的指纹由账号 ID 确定性派生，并持久化到 ``<data_dir>/fingerprints.json``；
  同一账号跨重启保持一致，不同账号互不相同。
- 本模块不读取、不记录任何 cookie、代理或密钥。
- 指纹注入失败必须是可降级的：任何异常都不得阻止账号页面打开，也不得影响 proxy 绑定。
"""
from __future__ import annotations

import copy
import hashlib
import json
import logging
import os
import re
import subprocess
import tempfile
import threading
import time

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None

log = logging.getLogger("muse2api")

PROFILE_VERSION = 1
STORE_FILENAME = "fingerprints.json"
DEFAULT_CHROME_VERSION = "157.0.8103.78"
FALLBACK_ACCOUNT_KEY = "__default__"
# 现有引擎以 --window-size=1440,2400 驱动 muse.ai；指纹不得把布局视口缩小到该尺寸以下。
AUTOMATION_MIN_WIDTH = 1440
AUTOMATION_MIN_HEIGHT = 2400
_CHROME_VERSION_RE = re.compile(r"^\d+\.\d+\.\d+\.\d+$")

_FALSE = {"0", "false", "off", "no", "disabled"}


def fingerprint_enabled(cfg=None) -> bool:
    """MUSE2API_FINGERPRINT=0/false/off/no 关闭；默认开启。cfg.fingerprint_enabled 可覆盖。"""
    if cfg is not None and hasattr(cfg, "fingerprint_enabled"):
        return bool(getattr(cfg, "fingerprint_enabled"))
    return os.environ.get("MUSE2API_FINGERPRINT", "1").strip().lower() not in _FALSE


# ---------------------------------------------------------------- Chrome 版本
_VERSION_CACHE: dict[str, str] = {}
_VERSION_LOCK = threading.Lock()


def parse_chrome_version(text: str) -> str | None:
    m = re.search(r"\b(\d+\.\d+\.\d+\.\d+)\b", text or "")
    return m.group(1) if m else None


def normalize_chrome_version(chrome_version: str | None) -> str:
    if isinstance(chrome_version, str) and _CHROME_VERSION_RE.match(chrome_version.strip()):
        return chrome_version.strip()
    parsed = parse_chrome_version(chrome_version or "")
    return parsed or DEFAULT_CHROME_VERSION


def detect_chrome_version(binary: str | None) -> str:
    """读取已安装 Chromium 的完整版本号（结果缓存），失败时回退默认值。"""
    if not binary:
        return DEFAULT_CHROME_VERSION
    with _VERSION_LOCK:
        if binary in _VERSION_CACHE:
            return _VERSION_CACHE[binary]
    version = None
    try:
        out = subprocess.run([binary, "--version"], capture_output=True, text=True, timeout=10)
        version = parse_chrome_version((out.stdout or "") + " " + (out.stderr or ""))
    except Exception:  # noqa: BLE001
        version = None
    version = version or DEFAULT_CHROME_VERSION
    with _VERSION_LOCK:
        _VERSION_CACHE[binary] = version
    return version


# ---------------------------------------------------------------- 候选集合
_OS_CHOICES = [("windows", 6), ("macos", 3), ("linux", 1)]

_OS_INFO = {
    "windows": {
        "navigator_platform": "Win32",
        "ch_platform": "Windows",
        "ua_os": "Windows NT 10.0; Win64; x64",
        "platform_versions": ["10.0.0", "15.0.0", "19.0.0"],
        "architecture": "x86",
        "dpr": [1, 1, 1.25, 1.5],
        "screens": [(1920, 1080), (1920, 1080), (1536, 864), (1366, 768), (2560, 1440), (1600, 900)],
        "webgl": [
            ("Google Inc. (NVIDIA)", "ANGLE (NVIDIA, NVIDIA GeForce GTX 1660 SUPER Direct3D11 vs_5_0 ps_5_0, D3D11)"),
            ("Google Inc. (NVIDIA)", "ANGLE (NVIDIA, NVIDIA GeForce RTX 3060 Direct3D11 vs_5_0 ps_5_0, D3D11)"),
            ("Google Inc. (Intel)", "ANGLE (Intel, Intel(R) UHD Graphics 630 Direct3D11 vs_5_0 ps_5_0, D3D11)"),
            ("Google Inc. (Intel)", "ANGLE (Intel, Intel(R) Iris(R) Xe Graphics Direct3D11 vs_5_0 ps_5_0, D3D11)"),
            ("Google Inc. (AMD)", "ANGLE (AMD, AMD Radeon RX 6600 Direct3D11 vs_5_0 ps_5_0, D3D11)"),
        ],
    },
    "macos": {
        "navigator_platform": "MacIntel",
        "ch_platform": "macOS",
        "ua_os": "Macintosh; Intel Mac OS X 10_15_7",
        "platform_versions": ["13.6.0", "14.5.0", "14.6.1", "15.1.0"],
        "architecture": "arm",
        "dpr": [2],
        "screens": [(1440, 900), (1512, 982), (1680, 1050), (1728, 1117), (2560, 1440)],
        "webgl": [
            ("Google Inc. (Apple)", "ANGLE (Apple, ANGLE Metal Renderer: Apple M1, Unspecified Version)"),
            ("Google Inc. (Apple)", "ANGLE (Apple, ANGLE Metal Renderer: Apple M2, Unspecified Version)"),
            ("Google Inc. (Apple)", "ANGLE (Apple, ANGLE Metal Renderer: Apple M3, Unspecified Version)"),
            ("Google Inc. (Intel)", "ANGLE (Intel, ANGLE Metal Renderer: Intel(R) Iris(TM) Plus Graphics, Unspecified Version)"),
        ],
    },
    "linux": {
        "navigator_platform": "Linux x86_64",
        "ch_platform": "Linux",
        "ua_os": "X11; Linux x86_64",
        "platform_versions": ["6.5.0", "6.8.0", ""],
        "architecture": "x86",
        "dpr": [1],
        "screens": [(1920, 1080), (1920, 1080), (2560, 1440), (1600, 900)],
        "webgl": [
            ("Google Inc. (Intel)", "ANGLE (Intel, Mesa Intel(R) UHD Graphics 620 (KBL GT2), OpenGL 4.6)"),
            ("Google Inc. (Intel)", "ANGLE (Intel, Mesa Intel(R) Graphics (ADL GT2), OpenGL 4.6)"),
            ("Google Inc. (AMD)", "ANGLE (AMD, AMD Radeon Graphics (radeonsi, renoir, LLVM 15.0.7, DRM 3.49, 6.5.0), OpenGL 4.6)"),
            ("Google Inc. (NVIDIA)", "ANGLE (NVIDIA Corporation, NVIDIA GeForce GTX 1650/PCIe/SSE2, OpenGL 4.6.0)"),
        ],
    },
}

# (locale, languages, timezone)：语言与时区成对，保证内部一致
_LOCALE_CHOICES = [
    ("en-US", ["en-US", "en"], "America/New_York"),
    ("en-US", ["en-US", "en"], "America/Chicago"),
    ("en-US", ["en-US", "en"], "America/Los_Angeles"),
    ("en-GB", ["en-GB", "en"], "Europe/London"),
    ("en-US", ["en-US", "en"], "Asia/Riyadh"),
    ("de-DE", ["de-DE", "de", "en-US", "en"], "Europe/Berlin"),
    ("fr-FR", ["fr-FR", "fr", "en-US", "en"], "Europe/Paris"),
    ("ja-JP", ["ja-JP", "ja", "en-US", "en"], "Asia/Tokyo"),
    ("zh-CN", ["zh-CN", "zh", "en-US", "en"], "Asia/Shanghai"),
]

_HARDWARE = [(4, 4), (4, 8), (8, 8), (8, 8), (12, 8), (16, 8), (6, 8), (2, 4)]

_REQUIRED_KEYS = (
    "account_id", "os", "platform", "chrome_version", "user_agent", "user_agent_metadata",
    "accept_language", "languages", "locale", "timezone", "screen", "viewport",
    "device_scale_factor", "hardware_concurrency", "device_memory", "max_touch_points",
    "webgl_vendor", "webgl_renderer", "noise_seed",
)


class _Rng:
    """由账号 ID 派生的确定性随机源（SHA-256 计数器流），跨 Python 版本稳定。"""

    def __init__(self, key: str):
        self.key = key.encode("utf-8")
        self.counter = 0
        self.buf = b""

    def _next(self) -> int:
        if len(self.buf) < 4:
            self.buf += hashlib.sha256(self.key + b":" + str(self.counter).encode()).digest()
            self.counter += 1
        chunk, self.buf = self.buf[:4], self.buf[4:]
        return int.from_bytes(chunk, "big")

    def choice(self, seq):
        if not seq:
            raise ValueError("empty choice sequence")
        return seq[self._next() % len(seq)]

    def weighted(self, pairs):
        total = sum(w for _, w in pairs)
        if total <= 0:
            raise ValueError("invalid weighted choices")
        n = self._next() % total
        for value, w in pairs:
            if n < w:
                return value
            n -= w
        return pairs[-1][0]


def accept_language_header(languages: list[str]) -> str:
    parts = []
    for i, lang in enumerate(languages):
        parts.append(lang if i == 0 else f"{lang};q={max(0.1, 1 - 0.1 * i):.1f}")
    return ",".join(parts)


def _grease_brand(major: int) -> dict:
    chars = [" ", "(", ":", "-", ".", "/", ")", ";", "=", "?", "_"]
    versions = ["8", "99", "24"]
    return {"brand": f"Not{chars[major % 11]}A{chars[(major + 1) % 11]}Brand",
            "version": versions[major % 3]}


def _architecture_for(os_key: str, renderer: str | None = None) -> str:
    if os_key == "macos" and renderer and "Intel" in renderer:
        return "x86"
    return _OS_INFO[os_key]["architecture"]


def build_user_agent_metadata(os_key: str, platform_version: str, chrome_version: str,
                              architecture: str | None = None) -> dict:
    info = _OS_INFO[os_key]
    chrome_version = normalize_chrome_version(chrome_version)
    major = int(chrome_version.split(".")[0])
    grease = _grease_brand(major)
    brands = [grease, {"brand": "Chromium", "version": str(major)},
              {"brand": "Google Chrome", "version": str(major)}]
    full = [{"brand": grease["brand"], "version": grease["version"] + ".0.0.0"},
            {"brand": "Chromium", "version": chrome_version},
            {"brand": "Google Chrome", "version": chrome_version}]
    return {
        "brands": brands,
        "fullVersionList": full,
        "fullVersion": chrome_version,
        "platform": info["ch_platform"],
        "platformVersion": platform_version,
        "architecture": architecture or info["architecture"],
        "model": "",
        "mobile": False,
        "bitness": "64",
        "wow64": False,
    }


def build_user_agent(os_key: str, chrome_version: str) -> str:
    chrome_version = normalize_chrome_version(chrome_version)
    major = chrome_version.split(".")[0]
    return (f"Mozilla/5.0 ({_OS_INFO[os_key]['ua_os']}) AppleWebKit/537.36 (KHTML, like Gecko) "
            f"Chrome/{major}.0.0.0 Safari/537.36")


def generate_profile(account_id: str, chrome_version: str | None = None, salt: int = 0) -> dict:
    """按账号 ID 确定性生成内部一致的指纹档案。"""
    account_id = str(account_id)
    chrome_version = normalize_chrome_version(chrome_version)
    rng = _Rng(f"muse2api-fingerprint:v{PROFILE_VERSION}:{account_id}:{salt}")
    os_key = rng.weighted(_OS_CHOICES)
    info = _OS_INFO[os_key]
    platform_version = rng.choice(info["platform_versions"])
    locale, languages, timezone = rng.choice(_LOCALE_CHOICES)
    sw, sh = rng.choice(info["screens"])
    dpr = rng.choice(info["dpr"])
    cores, memory = rng.choice(_HARDWARE)
    vendor, renderer = rng.choice(info["webgl"])
    seed = int.from_bytes(hashlib.sha256(f"noise:{account_id}:{salt}".encode()).digest()[:4], "big") or 1
    # 视口高度 = 屏幕高度 - 任务栏/菜单栏 - 浏览器工具栏，且不低于 720
    chrome_ui = 87 if os_key == "macos" else 85
    taskbar = 40 if os_key == "windows" else (25 if os_key == "macos" else 27)
    viewport_h = max(720, sh - taskbar - chrome_ui)
    architecture = _architecture_for(os_key, renderer)
    return {
        "version": PROFILE_VERSION,
        "account_id": account_id,
        "os": os_key,
        "platform": info["navigator_platform"],
        "platform_version": platform_version,
        "chrome_version": chrome_version,
        "user_agent": build_user_agent(os_key, chrome_version),
        "user_agent_metadata": build_user_agent_metadata(
            os_key, platform_version, chrome_version, architecture),
        "locale": locale,
        "languages": list(languages),
        "accept_language": accept_language_header(languages),
        "timezone": timezone,
        "screen": {"width": sw, "height": sh, "avail_width": sw, "avail_height": sh - taskbar,
                   "color_depth": 24, "pixel_depth": 24},
        "viewport": {"width": sw, "height": viewport_h},
        "device_scale_factor": dpr,
        "hardware_concurrency": cores,
        "device_memory": memory,
        "max_touch_points": 0,
        "webgl_vendor": vendor,
        "webgl_renderer": renderer,
        "noise_seed": seed,
        "salt": salt,
        "created_at": int(time.time()),
    }


def profile_signature(profile: dict) -> tuple:
    """判断两个账号指纹是否可区分的可见特征组合。"""
    return (profile["user_agent"], profile["screen"]["width"], profile["screen"]["height"],
            profile["locale"], profile["timezone"], profile["hardware_concurrency"],
            profile["webgl_renderer"], profile["noise_seed"])


def _positive_number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0


def _valid(profile) -> bool:
    if not isinstance(profile, dict) or not all(k in profile for k in _REQUIRED_KEYS):
        return False
    try:
        if profile.get("os") not in _OS_INFO:
            return False
        if not isinstance(profile.get("languages"), list) or not profile["languages"]:
            return False
        if not all(isinstance(x, str) and x for x in profile["languages"]):
            return False
        screen, viewport = profile.get("screen"), profile.get("viewport")
        if not isinstance(screen, dict) or not isinstance(viewport, dict):
            return False
        for key in ("width", "height"):
            if not _positive_number(screen.get(key)) or not _positive_number(viewport.get(key)):
                return False
        if not isinstance(profile.get("user_agent_metadata"), dict):
            return False
        if not isinstance(profile.get("user_agent"), str) or not profile["user_agent"]:
            return False
        if not isinstance(profile.get("timezone"), str) or not profile["timezone"]:
            return False
        if not isinstance(profile.get("locale"), str) or not profile["locale"]:
            return False
        seed = profile.get("noise_seed")
        if not isinstance(seed, int) or isinstance(seed, bool) or seed <= 0:
            return False
        if not _positive_number(profile.get("device_scale_factor")):
            return False
        if not isinstance(profile.get("webgl_vendor"), str) or not isinstance(profile.get("webgl_renderer"), str):
            return False
    except (TypeError, ValueError, KeyError):
        return False
    return True


def _refresh_chrome_version(profile: dict, chrome_version: str | None) -> bool:
    chrome_version = normalize_chrome_version(chrome_version) if chrome_version else None
    if not chrome_version or profile.get("chrome_version") == chrome_version:
        return False
    if profile.get("os") not in _OS_INFO:
        return False
    architecture = None
    metadata = profile.get("user_agent_metadata")
    if isinstance(metadata, dict):
        architecture = metadata.get("architecture")
    if not architecture:
        architecture = _architecture_for(profile["os"], profile.get("webgl_renderer"))
    profile["chrome_version"] = chrome_version
    profile["user_agent"] = build_user_agent(profile["os"], chrome_version)
    profile["user_agent_metadata"] = build_user_agent_metadata(
        profile["os"], profile.get("platform_version", ""), chrome_version, architecture)
    return True


def automation_metrics(profile: dict) -> dict:
    """CDP 布局尺寸：不低于引擎既有 1440x2400，并保证 screen >= viewport。"""
    viewport = profile.get("viewport") if isinstance(profile.get("viewport"), dict) else {}
    screen = profile.get("screen") if isinstance(profile.get("screen"), dict) else {}
    width = max(int(viewport.get("width") or 0), AUTOMATION_MIN_WIDTH)
    height = max(int(viewport.get("height") or 0), AUTOMATION_MIN_HEIGHT)
    screen_w = max(int(screen.get("width") or 0), width)
    screen_h = max(int(screen.get("height") or 0), height)
    dpr = profile.get("device_scale_factor") or 1
    try:
        dpr = float(dpr)
    except (TypeError, ValueError):
        dpr = 1.0
    if dpr <= 0:
        dpr = 1.0
    return {
        "width": width,
        "height": height,
        "screenWidth": screen_w,
        "screenHeight": screen_h,
        "deviceScaleFactor": dpr,
        "availWidth": screen_w,
        "availHeight": max(int(screen.get("avail_height") or 0), height),
    }


def applied_screen(profile: dict) -> dict:
    """注入脚本实际暴露的 screen，与 CDP 布局视口保持 inner <= screen。"""
    metrics = automation_metrics(profile)
    screen = dict(profile.get("screen") or {})
    screen["width"] = metrics["screenWidth"]
    screen["height"] = metrics["screenHeight"]
    screen["avail_width"] = metrics["availWidth"]
    screen["avail_height"] = metrics["availHeight"]
    screen.setdefault("color_depth", 24)
    screen.setdefault("pixel_depth", 24)
    return screen


# ---------------------------------------------------------------- 代理出口时区对齐
# 指纹档案的时区原本只由账号 ID 从候选集合中确定性抽取，与代理出口 IP 所在地无关，
# 因此可能出现“出口在东京、浏览器时区却是 Asia/Riyadh”的不一致。
# 这里通过账号自己的代理查询极小的 GeoIP JSON（约几百字节），把档案时区对齐到出口 IP，
# 结果按代理哈希缓存在档案里（默认 24 小时），不会保存任何代理地址、用户名或密码。
GEO_TIMEOUT = 3.0
GEO_CONNECT_TIMEOUT = 2.0
GEO_MAX_BYTES = 4096
GEO_NEGATIVE_TTL = 600  # 查询失败后的内存退避，避免每次开页都重复消耗代理流量与等待
GEO_FAIL_CACHE_MAX = 1024
_GEO_ENDPOINTS = (
    ("https://ipwho.is/?fields=success,ip,country_code,timezone", "ipwho"),
    ("https://ipapi.co/json/", "ipapi"),
)
_GEO_FAIL_CACHE: dict[str, float] = {}
_GEO_FAIL_LOCK = threading.Lock()
_GEO_INFLIGHT: dict[str, threading.Event] = {}
_GEO_INFLIGHT_LOCK = threading.Lock()
_TZ_RE = re.compile(r"^(?:UTC|GMT|[A-Za-z]+(?:/[A-Za-z0-9_+\-]+){1,2})$")


def geo_timezone_enabled() -> bool:
    """MUSE2API_FINGERPRINT_GEO_TZ=0/false/off/no 关闭按代理出口对齐时区；默认开启。"""
    return os.environ.get("MUSE2API_FINGERPRINT_GEO_TZ", "1").strip().lower() not in _FALSE


def geo_timezone_ttl() -> float:
    try:
        return max(0.0, float(os.environ.get("MUSE2API_FINGERPRINT_GEO_TTL", "86400")))
    except (TypeError, ValueError):
        return 86400.0


def valid_iana_timezone(value) -> str | None:
    """返回合法的 IANA 时区名（如 Asia/Tokyo），否则 None。ipwho.is 的 timezone 可能是对象。"""
    if isinstance(value, dict):
        value = value.get("id")
    if not isinstance(value, str):
        return None
    value = value.strip()
    if not value or len(value) > 64 or not _TZ_RE.match(value):
        return None
    try:
        from zoneinfo import ZoneInfo
        ZoneInfo(value)
    except ImportError:  # pragma: no cover
        pass
    except Exception:  # noqa: BLE001 - ZoneInfoNotFoundError / ValueError
        return None
    return value


def proxy_geo_hash(proxy) -> str | None:
    """sha256(规范化代理 server + 用户名)。只保存哈希，绝不保存代理地址或凭据。"""
    try:
        if isinstance(proxy, str):
            proxy = {"server": proxy}
        if not isinstance(proxy, dict) or not isinstance(proxy.get("server"), str) or not proxy["server"].strip():
            return None
        from proxy import normalize_server, split_proxy_url
        norm = split_proxy_url({"server": proxy["server"], "username": proxy.get("username", "")})
        server = normalize_server(norm["server"])
        user = norm.get("username") or proxy.get("username") or ""
        return hashlib.sha256(f"{server}\n{user}".encode("utf-8")).hexdigest()
    except Exception:  # noqa: BLE001
        return None


def _geo_fetch_json(url: str, proxy, timeout: float):
    import requests
    from proxy import request_proxy_context
    read_timeout = max(0.5, float(timeout))
    with request_proxy_context(proxy) as kw:
        with requests.get(url, timeout=(GEO_CONNECT_TIMEOUT, read_timeout), stream=True,
                          allow_redirects=False,
                          headers={"Accept": "application/json", "User-Agent": "muse2api-geo/1"},
                          **kw) as resp:
            if resp.status_code != 200:
                return None
            buf = bytearray()
            for chunk in resp.iter_content(1024):
                if not chunk:
                    continue
                buf.extend(chunk)
                if len(buf) > GEO_MAX_BYTES:
                    return None
    if not buf:
        return None
    data = json.loads(bytes(buf).decode("utf-8", "replace"))
    return data if isinstance(data, dict) else None


def resolve_proxy_timezone(proxy, timeout: float = GEO_TIMEOUT) -> tuple[str, str | None] | None:
    """经账号代理查询出口 IP 的时区，返回 (timezone, country_code)；任何失败返回 None，不抛异常。"""
    if not proxy:
        return None
    for url, kind in _GEO_ENDPOINTS:
        try:
            data = _geo_fetch_json(url, proxy, timeout)
        except Exception as e:  # noqa: BLE001
            log.debug("代理出口时区查询失败（%s）", type(e).__name__)
            continue
        if not data:
            continue
        if kind == "ipwho":
            if data.get("success") is False:
                continue
            tz = valid_iana_timezone(data.get("timezone"))
            country = data.get("country_code")
        else:
            if data.get("error") is True or data.get("status") == "fail":
                continue
            tz = valid_iana_timezone(data.get("timezone"))
            country = data.get("country_code") or data.get("countryCode") or data.get("country")
        if tz:
            country = country.strip().upper()[:2] if isinstance(country, str) and country.strip() else None
            return tz, country
    return None


def _cached_geo(profile: dict, proxy_hash: str, now: float) -> str | None:
    if profile.get("geo_proxy_hash") != proxy_hash:
        return None
    tz = valid_iana_timezone(profile.get("geo_timezone"))
    checked = profile.get("geo_checked_at")
    if not tz or not isinstance(checked, (int, float)) or isinstance(checked, bool):
        return None
    if now - checked >= geo_timezone_ttl() or checked > now + 300:
        return None
    return tz


def align_profile_timezone(cfg, account_id: str | None, profile: dict, proxy) -> dict:
    """若账号配置了代理，则把档案时区对齐到代理出口 IP 的时区；失败时保持原时区。"""
    try:
        if not proxy or not geo_timezone_enabled() or not _valid(profile):
            return profile
        proxy_hash = proxy_geo_hash(proxy)
        if not proxy_hash:
            return profile
        now = time.time()
        tz = _cached_geo(profile, proxy_hash, now)
        if tz is None:
            with _GEO_FAIL_LOCK:
                failed_at = _GEO_FAIL_CACHE.get(proxy_hash)
            if failed_at is not None and now - failed_at < GEO_NEGATIVE_TTL:
                return profile
            resolved = _resolve_proxy_timezone_once(proxy_hash, proxy)
            if not resolved:
                with _GEO_FAIL_LOCK:
                    if len(_GEO_FAIL_CACHE) >= GEO_FAIL_CACHE_MAX:
                        oldest = min(_GEO_FAIL_CACHE, key=_GEO_FAIL_CACHE.get)
                        _GEO_FAIL_CACHE.pop(oldest, None)
                    _GEO_FAIL_CACHE[proxy_hash] = now
                log.info("账号 %s 代理出口时区查询失败，沿用档案时区 %s",
                         account_id or FALLBACK_ACCOUNT_KEY, profile.get("timezone"))
                return profile
            tz, country = resolved
            tz = valid_iana_timezone(tz)
            if not tz:
                return profile
            with _GEO_FAIL_LOCK:
                _GEO_FAIL_CACHE.pop(proxy_hash, None)
            fields = {"geo_proxy_hash": proxy_hash, "geo_timezone": tz,
                      "geo_country": country, "geo_checked_at": int(now)}
            try:
                stored = FingerprintStore(store_path_for(cfg)).update_geo(account_id, proxy_hash, fields, tz)
                if stored is not None:
                    return stored
            except Exception as e:  # noqa: BLE001
                log.warning("保存代理出口时区失败（%s），本次仅在内存中对齐", type(e).__name__)
            profile = dict(profile)
            profile.update(fields)
        if profile.get("timezone") != tz:
            profile = dict(profile)
            profile["timezone"] = tz
        return profile
    except Exception as e:  # noqa: BLE001
        log.warning("按代理出口对齐时区失败（%s），沿用档案时区", type(e).__name__)
        return profile


def _resolve_proxy_timezone_once(proxy_hash: str, proxy) -> tuple[str, str | None] | None:
    """同一代理哈希的并发查询合并为一次，避免重复消耗按流量计费的代理带宽。"""
    waiter = None
    owner = False
    with _GEO_INFLIGHT_LOCK:
        existing = _GEO_INFLIGHT.get(proxy_hash)
        if existing is None:
            existing = threading.Event()
            existing.result = None  # type: ignore[attr-defined]
            _GEO_INFLIGHT[proxy_hash] = existing
            owner = True
        else:
            waiter = existing
    if not owner:
        waiter.wait(timeout=GEO_TIMEOUT * 2 + GEO_CONNECT_TIMEOUT + 1.0)
        return getattr(waiter, "result", None)
    result = None
    try:
        result = resolve_proxy_timezone(proxy)
        return result
    finally:
        existing.result = result  # type: ignore[attr-defined]
        with _GEO_INFLIGHT_LOCK:
            _GEO_INFLIGHT.pop(proxy_hash, None)
        existing.set()


# ---------------------------------------------------------------- 持久化
class FingerprintStore:
    """``<data_dir>/fingerprints.json``：{"version": 1, "profiles": {account_id: profile}}。"""

    _locks_guard = threading.Lock()
    _locks: dict[str, threading.RLock] = {}

    def __init__(self, path: str | None):
        self.path = path
        key = os.path.realpath(path) if path else f"memory:{id(self)}"
        with self._locks_guard:
            self._lock = self._locks.setdefault(key, threading.RLock())
        self._memory: dict[str, dict] = {}

    def _lock_path(self) -> str | None:
        return (self.path + ".lock") if self.path else None

    def _acquire_file_lock(self):
        if not self.path or fcntl is None:
            return None
        directory = os.path.dirname(self.path) or "."
        os.makedirs(directory, exist_ok=True)
        fd = os.open(self._lock_path(), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
        except Exception:
            os.close(fd)
            raise
        return fd

    def _release_file_lock(self, fd) -> None:
        if fd is None:
            return
        try:
            if fcntl is not None:
                fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        try:
            os.close(fd)
        except OSError:
            pass

    def _quarantine(self, reason: str) -> None:
        if not self.path or not os.path.lexists(self.path):
            return
        dest = f"{self.path}.corrupt.{int(time.time())}"
        try:
            os.replace(self.path, dest)
            log.warning("指纹文件%s，已隔离为 %s", reason, os.path.basename(dest))
        except OSError as e:
            log.warning("隔离损坏的指纹文件失败（%s）", type(e).__name__)

    def _read(self) -> dict:
        empty = {"version": PROFILE_VERSION, "profiles": {}}
        if not self.path:
            return {"version": PROFILE_VERSION, "profiles": dict(self._memory)}
        if os.path.isdir(self.path):
            log.warning("指纹路径是目录，将使用内存中的确定性指纹: %s", os.path.basename(self.path))
            return empty
        try:
            with open(self.path, encoding="utf-8") as f:
                raw = f.read()
            if not raw.strip():
                self._quarantine("为空")
                return empty
            data = json.loads(raw)
            if isinstance(data, dict) and isinstance(data.get("profiles"), dict):
                return data
            self._quarantine("格式无效")
        except FileNotFoundError:
            pass
        except (OSError, ValueError) as e:
            log.warning("读取指纹文件失败（%s），将重新生成", type(e).__name__)
            self._quarantine("无法解析")
        return empty

    def _write(self, data: dict) -> None:
        if not self.path:
            self._memory = dict(data["profiles"])
            return
        if os.path.isdir(self.path):
            raise OSError("fingerprint store path is a directory")
        directory = os.path.dirname(self.path) or "."
        os.makedirs(directory, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".fingerprints-", suffix=".tmp", dir=directory)
        try:
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump(data, f, ensure_ascii=False, indent=2, sort_keys=True)
                    f.flush()
                    os.fsync(f.fileno())
            except Exception:
                try:
                    os.close(fd)
                except OSError:
                    pass
                raise
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
            os.replace(tmp, self.path)
            try:
                os.chmod(self.path, 0o600)
            except OSError:
                pass
            try:
                dir_fd = os.open(directory, os.O_RDONLY)
                try:
                    os.fsync(dir_fd)
                finally:
                    os.close(dir_fd)
            except OSError:
                pass
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def get_or_create(self, account_id: str | None, chrome_version: str | None = None) -> dict:
        key = str(account_id) if account_id else FALLBACK_ACCOUNT_KEY
        chrome_version = normalize_chrome_version(chrome_version) if chrome_version else None
        with self._lock:
            fd = None
            try:
                fd = self._acquire_file_lock()
                data = self._read()
                profiles = data["profiles"]
                existing = profiles.get(key)
                if _valid(existing):
                    if _refresh_chrome_version(existing, chrome_version):
                        try:
                            self._write(data)
                        except OSError:
                            pass
                    return copy.deepcopy(existing)
                taken = set()
                for other_key, other in profiles.items():
                    if other_key == key or not _valid(other):
                        continue
                    try:
                        taken.add(profile_signature(other))
                    except Exception:  # noqa: BLE001
                        continue
                salt = 0
                profile = generate_profile(key, chrome_version, salt)
                while profile_signature(profile) in taken and salt < 1000:
                    salt += 1
                    profile = generate_profile(key, chrome_version, salt)
                profiles[key] = profile
                data["version"] = PROFILE_VERSION
                data["profiles"] = profiles
                try:
                    self._write(data)
                except OSError as e:
                    log.warning("保存指纹文件失败（%s），本次使用内存中的确定性指纹", type(e).__name__)
                return copy.deepcopy(profile)
            finally:
                self._release_file_lock(fd)

    def update_geo(self, account_id: str | None, proxy_hash: str, fields: dict, tz: str) -> dict | None:
        """在文件锁内写入代理出口时区缓存并把档案时区改为 tz；返回更新后的档案。"""
        key = str(account_id) if account_id else FALLBACK_ACCOUNT_KEY
        with self._lock:
            fd = None
            try:
                fd = self._acquire_file_lock()
                data = self._read()
                existing = data["profiles"].get(key)
                if not _valid(existing):
                    return None
                existing.update({k: fields.get(k) for k in
                                 ("geo_proxy_hash", "geo_timezone", "geo_country", "geo_checked_at")})
                existing["geo_proxy_hash"] = proxy_hash
                safe_tz = valid_iana_timezone(tz)
                if not safe_tz:
                    return copy.deepcopy(existing)
                existing["timezone"] = safe_tz
                existing["geo_timezone"] = safe_tz
                try:
                    self._write(data)
                except OSError as e:
                    log.warning("保存指纹文件失败（%s），本次仅在内存中对齐时区", type(e).__name__)
                return copy.deepcopy(existing)
            finally:
                self._release_file_lock(fd)

    def remove(self, account_id: str) -> bool:
        with self._lock:
            fd = None
            try:
                fd = self._acquire_file_lock()
                data = self._read()
                if str(account_id) in data["profiles"]:
                    del data["profiles"][str(account_id)]
                    self._write(data)
                    return True
                return False
            finally:
                self._release_file_lock(fd)


def store_path_for(cfg) -> str | None:
    data_dir = getattr(cfg, "data_dir", None)
    return os.path.join(data_dir, STORE_FILENAME) if data_dir else None


def get_profile(cfg, account_id: str | None, proxy=None) -> dict:
    chrome_version = detect_chrome_version(getattr(cfg, "chromium", None))
    profile = FingerprintStore(store_path_for(cfg)).get_or_create(account_id, chrome_version)
    if proxy:
        profile = align_profile_timezone(cfg, account_id, profile, proxy)
    return profile


# ---------------------------------------------------------------- 启动参数
STEALTH_LAUNCH_ARGS = ("--disable-blink-features=AutomationControlled",)


def merge_launch_args(args: list[str]) -> list[str]:
    """合入与账号无关的反自动化启动开关，不覆盖、不重复已有参数。

    共享 Chromium 进程不能设置按账号的 --user-agent/--lang/--window-size，
    这些维度由 CDP 在各账号页面会话上分别覆盖。
    """
    out = list(args)
    for flag in STEALTH_LAUNCH_ARGS:
        name, _, value = flag.partition("=")
        idx = next((i for i, a in enumerate(out) if isinstance(a, str) and (a == name or a.startswith(name + "="))), None)
        if idx is None:
            insert_at = len(out) - 1 if out and isinstance(out[-1], str) and not out[-1].startswith("-") else len(out)
            out.insert(insert_at, flag)
            continue
        values = [v for v in out[idx].partition("=")[2].split(",") if v]
        if value not in values:
            values.append(value)
            out[idx] = f"{name}={','.join(values)}"
    return out


def profile_launch_args(profile: dict) -> list[str]:
    """单账号独立浏览器进程时可用的按账号启动参数（当前共享进程架构不使用）。"""
    metrics = automation_metrics(profile)
    return [
        f"--user-agent={profile['user_agent']}",
        f"--lang={profile['locale']}",
        f"--window-size={metrics['width']},{metrics['height']}",
        *STEALTH_LAUNCH_ARGS,
    ]


# ---------------------------------------------------------------- CDP 覆盖
def cdp_commands(profile: dict) -> list[tuple[str, dict]]:
    if not _valid(profile):
        raise ValueError("invalid fingerprint profile")
    metrics = automation_metrics(profile)
    languages = list(profile["languages"])
    accept_language = profile.get("accept_language") or accept_language_header(languages)
    return [
        ("Emulation.setUserAgentOverride", {
            "userAgent": profile["user_agent"],
            "acceptLanguage": accept_language,
            "platform": profile["platform"],
            "userAgentMetadata": copy.deepcopy(profile["user_agent_metadata"]),
        }),
        ("Emulation.setDeviceMetricsOverride", {
            "width": metrics["width"],
            "height": metrics["height"],
            "deviceScaleFactor": metrics["deviceScaleFactor"],
            "mobile": False,
            "screenWidth": metrics["screenWidth"],
            "screenHeight": metrics["screenHeight"],
        }),
        ("Emulation.setTimezoneOverride", {"timezoneId": profile["timezone"]}),
        ("Emulation.setLocaleOverride", {"locale": profile["locale"]}),
        ("Page.addScriptToEvaluateOnNewDocument", {"source": build_stealth_script(profile)}),
    ]


def _cdp_fallbacks(method: str, params: dict) -> list[dict]:
    """旧版 Chrome 可能拒绝新增字段；按兼容性从完整参数降到最小可用集。"""
    variants = [params]
    if method == "Emulation.setUserAgentOverride":
        no_md = {k: v for k, v in params.items() if k != "userAgentMetadata"}
        variants.append(no_md)
        variants.append({"userAgent": params.get("userAgent", ""),
                         "acceptLanguage": params.get("acceptLanguage", "")})
        variants.append({"userAgent": params.get("userAgent", "")})
    elif method == "Emulation.setDeviceMetricsOverride":
        slim = {k: params[k] for k in ("width", "height", "deviceScaleFactor", "mobile") if k in params}
        variants.append(slim)
        variants.append({"width": params.get("width", AUTOMATION_MIN_WIDTH),
                         "height": params.get("height", AUTOMATION_MIN_HEIGHT),
                         "deviceScaleFactor": params.get("deviceScaleFactor", 1),
                         "mobile": False})
    elif method == "Page.addScriptToEvaluateOnNewDocument":
        variants.append({"source": params.get("source", ""), "runImmediately": False})
    # 去重，保持顺序
    unique = []
    seen = set()
    for item in variants:
        key = json.dumps(item, sort_keys=True, default=str)
        if key not in seen:
            seen.add(key)
            unique.append(item)
    return unique


def apply_to_page(page, profile: dict) -> list[str]:
    """在页面导航前应用指纹覆盖；单项失败只记录并继续，不影响账号会话创建。"""
    failed = []
    try:
        commands = cdp_commands(profile)
    except Exception as e:  # noqa: BLE001
        log.warning("构造指纹 CDP 命令失败（%s），跳过本次覆盖", type(e).__name__)
        return ["cdp_commands"]
    for method, params in commands:
        applied = False
        last_error = None
        for variant in _cdp_fallbacks(method, params):
            try:
                page.send(method, variant)
                applied = True
                break
            except Exception as e:  # noqa: BLE001
                last_error = e
        if not applied:
            failed.append(method)
            log.warning("应用指纹覆盖 %s 失败（%s），继续加载页面",
                        method, type(last_error).__name__ if last_error else "Error")
    if "Emulation.setTimezoneOverride" not in failed:
        _verify_timezone(page, profile, failed)
    return failed


def _verify_timezone(page, profile: dict, failed: list[str]) -> None:
    """回读页面实际时区，确认覆盖生效；不一致时重试一次。页面不支持回读时静默跳过。"""
    js = getattr(page, "js", None)
    if not callable(js):
        return
    expr = "Intl.DateTimeFormat().resolvedOptions().timeZone"
    try:
        actual = js(expr)
    except Exception:  # noqa: BLE001
        return
    if not isinstance(actual, str) or actual == profile["timezone"]:
        return
    try:
        page.send("Emulation.setTimezoneOverride", {"timezoneId": profile["timezone"]})
        actual = js(expr)
    except Exception:  # noqa: BLE001
        actual = None
    if actual != profile["timezone"]:
        failed.append("Emulation.setTimezoneOverride.verify")
        log.warning("页面时区覆盖未生效：期望 %s，实际 %s", profile["timezone"], actual)


# ---------------------------------------------------------------- 注入脚本
_STEALTH_TEMPLATE = r"""
(function () {
  'use strict';
  try {
    if (window.__muse2apiFp) return;
    Object.defineProperty(window, '__muse2apiFp', { value: 1, configurable: false, enumerable: false });
  } catch (e) {}
  var FP = __FP_JSON__;
  var seed = FP.noise_seed >>> 0;

  function hash3(a, b, c) {
    var h = seed ^ Math.imul(a | 0, 374761393) ^ Math.imul(b | 0, 668265263) ^ Math.imul(c | 0, 1274126177);
    h = Math.imul(h ^ (h >>> 13), 1274126177);
    h ^= h >>> 16;
    return h >>> 0;
  }

  // 让被替换的函数在 Function.prototype.toString 下仍显示为原生代码
  var nativeFns = new WeakMap();
  var origToString = Function.prototype.toString;
  function markNative(fn, name) { try { nativeFns.set(fn, 'function ' + name + '() { [native code] }'); } catch (e) {} return fn; }
  try {
    var patchedToString = function toString() {
      try {
        if (nativeFns.has(this)) return nativeFns.get(this);
      } catch (e) {}
      return origToString.call(this);
    };
    markNative(patchedToString, 'toString');
    Object.defineProperty(Function.prototype, 'toString', { value: patchedToString, writable: true, configurable: true });
  } catch (e) {}

  function defineGetter(obj, prop, getter) {
    try {
      markNative(getter, 'get ' + prop);
      Object.defineProperty(obj, prop, { get: getter, configurable: true, enumerable: true });
      return true;
    } catch (e) { return false; }
  }
  function defineGetterSafe(target, prop, getter) {
    // 优先定义在原型上；若实例自有属性遮蔽，则同时覆盖实例
    var proto = Object.getPrototypeOf(target);
    if (proto) defineGetter(proto, prop, getter);
    try {
      if (Object.prototype.hasOwnProperty.call(target, prop)) defineGetter(target, prop, getter);
    } catch (e) {}
  }
  function replaceMethod(obj, prop, factory) {
    try {
      var orig = obj[prop];
      if (typeof orig !== 'function') return null;
      var fn = factory(orig);
      try { Object.defineProperty(fn, 'name', { value: prop, configurable: true }); } catch (e) {}
      try { Object.defineProperty(fn, 'length', { value: orig.length, configurable: true }); } catch (e) {}
      markNative(fn, prop);
      Object.defineProperty(obj, prop, { value: fn, writable: true, configurable: true, enumerable: false });
      return orig;
    } catch (e) { return null; }
  }

  // ---------- 自动化特征 ----------
  try {
    // 真实 Chrome 在非自动化环境下返回 false；undefined 本身就是探测信号
    defineGetterSafe(navigator, 'webdriver', function () { return false; });
  } catch (e) {}
  try {
    var names = Object.getOwnPropertyNames(window);
    for (var i = 0; i < names.length; i++) {
      if (/^(cdc_|\$cdc_|\$chrome_asyncScriptInfo|__webdriver|__driver_|__selenium|__fxdriver|__nightmare|_phantom|callPhantom)/.test(names[i])) {
        try { delete window[names[i]]; } catch (e) {}
      }
    }
    names = Object.getOwnPropertyNames(document);
    for (i = 0; i < names.length; i++) {
      if (/^(\$cdc_|cdc_)/.test(names[i])) { try { delete document[names[i]]; } catch (e) {} }
    }
  } catch (e) {}
  try {
    if (!window.chrome) {
      Object.defineProperty(window, 'chrome', { value: {}, writable: true, configurable: true, enumerable: true });
    }
    var chr = window.chrome;
    if (chr && !chr.runtime) {
      chr.runtime = {
        OnInstalledReason: {}, OnRestartRequiredReason: {}, PlatformArch: {}, PlatformNaclArch: {},
        PlatformOs: {}, RequestUpdateCheckStatus: {},
        connect: function connect() {}, sendMessage: function sendMessage() {}
      };
    }
    if (chr && !chr.app) {
      chr.app = { isInstalled: false,
                  InstallState: { DISABLED: 'disabled', INSTALLED: 'installed', NOT_INSTALLED: 'not_installed' },
                  RunningState: { CANNOT_RUN: 'cannot_run', READY_TO_RUN: 'ready_to_run', RUNNING: 'running' } };
    }
  } catch (e) {}
  try {
    if (navigator.plugins && navigator.plugins.length === 0 && typeof PluginArray !== 'undefined' && typeof Plugin !== 'undefined') {
      var pdfNames = ['PDF Viewer', 'Chrome PDF Viewer', 'Chromium PDF Viewer', 'Microsoft Edge PDF Viewer', 'WebKit built-in PDF'];
      var plugins = pdfNames.map(function (n) {
        var p = Object.create(Plugin.prototype);
        Object.defineProperties(p, {
          name: { value: n, enumerable: true }, description: { value: 'Portable Document Format', enumerable: true },
          filename: { value: 'internal-pdf-viewer', enumerable: true }, length: { value: 2, enumerable: true }
        });
        return p;
      });
      var pluginArray = Object.create(PluginArray.prototype);
      plugins.forEach(function (p, idx) {
        Object.defineProperty(pluginArray, idx, { value: p, enumerable: true });
        Object.defineProperty(pluginArray, p.name, { value: p });
      });
      Object.defineProperty(pluginArray, 'length', { value: plugins.length });
      pluginArray.item = markNative(function item(idx) { return plugins[idx] || null; }, 'item');
      pluginArray.namedItem = markNative(function namedItem(n) {
        for (var k = 0; k < plugins.length; k++) if (plugins[k].name === n) return plugins[k];
        return null;
      }, 'namedItem');
      pluginArray.refresh = markNative(function refresh() {}, 'refresh');
      defineGetterSafe(navigator, 'plugins', function () { return pluginArray; });
      if (typeof MimeTypeArray !== 'undefined' && typeof MimeType !== 'undefined') {
        var mimeArray = Object.create(MimeTypeArray.prototype);
        var mime = Object.create(MimeType.prototype);
        Object.defineProperties(mime, {
          type: { value: 'application/pdf', enumerable: true },
          suffixes: { value: 'pdf', enumerable: true },
          description: { value: 'Portable Document Format', enumerable: true },
          enabledPlugin: { value: plugins[0], enumerable: true }
        });
        Object.defineProperty(mimeArray, 0, { value: mime, enumerable: true });
        Object.defineProperty(mimeArray, 'application/pdf', { value: mime });
        Object.defineProperty(mimeArray, 'length', { value: 1 });
        mimeArray.item = markNative(function item(idx) { return idx === 0 ? mime : null; }, 'item');
        mimeArray.namedItem = markNative(function namedItem(n) { return n === 'application/pdf' ? mime : null; }, 'namedItem');
        defineGetterSafe(navigator, 'mimeTypes', function () { return mimeArray; });
      }
    }
  } catch (e) {}
  try {
    if (window.Permissions && Permissions.prototype.query) {
      replaceMethod(Permissions.prototype, 'query', function (orig) {
        return function query(desc) {
          try {
            if (desc && desc.name === 'notifications' && typeof Notification !== 'undefined'
                && Notification.permission === 'denied') {
              var st = { state: 'prompt', onchange: null };
              if (typeof PermissionStatus !== 'undefined') Object.setPrototypeOf(st, PermissionStatus.prototype);
              return Promise.resolve(st);
            }
          } catch (e) {}
          return orig.apply(this, arguments);
        };
      });
    }
  } catch (e) {}

  // ---------- navigator / screen 一致性 ----------
  try {
    defineGetterSafe(navigator, 'hardwareConcurrency', function () { return FP.hardware_concurrency; });
    defineGetterSafe(navigator, 'deviceMemory', function () { return FP.device_memory; });
    defineGetterSafe(navigator, 'platform', function () { return FP.platform; });
    defineGetterSafe(navigator, 'maxTouchPoints', function () { return FP.max_touch_points; });
    defineGetterSafe(navigator, 'language', function () { return FP.languages[0]; });
    var langs = Object.freeze(FP.languages.slice());
    defineGetterSafe(navigator, 'languages', function () { return langs; });
    defineGetterSafe(navigator, 'vendor', function () { return 'Google Inc.'; });
  } catch (e) {}
  try {
    var S = FP.screen;
    defineGetterSafe(screen, 'width', function () { return S.width; });
    defineGetterSafe(screen, 'height', function () { return S.height; });
    defineGetterSafe(screen, 'availWidth', function () { return S.avail_width; });
    defineGetterSafe(screen, 'availHeight', function () { return S.avail_height; });
    defineGetterSafe(screen, 'colorDepth', function () { return S.color_depth; });
    defineGetterSafe(screen, 'pixelDepth', function () { return S.pixel_depth; });
    defineGetter(window, 'outerWidth', function () { return window.innerWidth; });
    defineGetter(window, 'outerHeight', function () {
      return Math.min(S.avail_height, window.innerHeight + (FP.os === 'macos' ? 87 : 85));
    });
  } catch (e) {}

  // ---------- Canvas 一致性噪声 ----------
  // 只改 toDataURL/toBlob 的副本，不改页面正在使用的 getImageData / 像素缓冲，
  // 避免破坏 Muse 预览、压缩、上传。空 canvas、0 尺寸、跨域污染时回退原结果。
  var origGetImageData = CanvasRenderingContext2D.prototype.getImageData;
  var origPutImageData = CanvasRenderingContext2D.prototype.putImageData;
  function perturbAt(d, idx, x, y) {
    var hv = hash3(x, y, 1);
    if ((hv & 63) !== 0 || d[idx + 3] === 0) return;
    var c = (hv >>> 8) % 3;
    var v = d[idx + c];
    d[idx + c] = ((hv >>> 12) & 1) ? (v < 255 ? v + 1 : v - 1) : (v > 0 ? v - 1 : v + 1);
  }
  function perturbRegion(d, w, h, ox, oy) {
    if (!d || !w || !h) return;
    for (var y = 0; y < h; y++) {
      for (var x = 0; x < w; x++) perturbAt(d, (y * w + x) * 4, x + ox, y + oy);
    }
  }
  function regionHasOpaque(img) {
    try {
      var d = img && img.data;
      if (!d || !d.length) return false;
      var step = Math.max(4, (((d.length / 64) | 0) * 4) || 4);
      for (var i = 3; i < d.length; i += step) if (d[i]) return true;
      return d[3] !== 0;
    } catch (e) { return false; }
  }
  function noisifyCanvasCopy(canvas) {
    var w = canvas.width | 0, h = canvas.height | 0;
    if (!w || !h || w * h > 16777216) return null;
    var copy;
    if (typeof OffscreenCanvas !== 'undefined' && canvas instanceof OffscreenCanvas) copy = new OffscreenCanvas(w, h);
    else if (typeof document !== 'undefined') copy = document.createElement('canvas');
    else return null;
    copy.width = w;
    copy.height = h;
    var ctx = copy.getContext('2d');
    if (!ctx) return null;
    ctx.drawImage(canvas, 0, 0);
    var img = origGetImageData.call(ctx, 0, 0, w, h);
    if (!regionHasOpaque(img)) {
      try {
        var probe = origGetImageData.call(canvas.getContext('2d') || ctx, 0, 0, Math.min(w, 1), Math.min(h, 1));
        if (regionHasOpaque(probe)) return null;
      } catch (e) {}
    }
    // 副本全透明时回退原导出，避免 WebGL/污染画布被 drawImage 成空白图
    if (!regionHasOpaque(img)) return null;
    perturbRegion(img.data, w, h, 0, 0);
    origPutImageData.call(ctx, img, 0, 0);
    return copy;
  }
  function patchExport(proto) {
    if (!proto) return;
    replaceMethod(proto, 'toDataURL', function (orig) {
      return function toDataURL() {
        try {
          var copy = noisifyCanvasCopy(this);
          if (copy && copy.constructor === this.constructor) {
            return orig.apply(copy, arguments);
          }
        } catch (e) {}
        return orig.apply(this, arguments);
      };
    });
    replaceMethod(proto, 'toBlob', function (orig) {
      return function toBlob() {
        try {
          var copy = noisifyCanvasCopy(this);
          if (copy && copy.constructor === this.constructor && typeof orig === 'function') {
            return orig.apply(copy, arguments);
          }
        } catch (e) {}
        return orig.apply(this, arguments);
      };
    });
  }
  try { if (typeof HTMLCanvasElement !== 'undefined') patchExport(HTMLCanvasElement.prototype); } catch (e) {}
  try { if (typeof OffscreenCanvas !== 'undefined') patchExport(OffscreenCanvas.prototype); } catch (e) {}

  // ---------- WebGL ----------
  // 只伪装 UNMASKED_VENDOR/RENDERER，不改像素读取，避免破坏预览与导出。
  function patchGL(proto) {
    if (!proto) return;
    replaceMethod(proto, 'getParameter', function (orig) {
      return function getParameter(p) {
        if (p === 0x9245) return FP.webgl_vendor;
        if (p === 0x9246) return FP.webgl_renderer;
        return orig.apply(this, arguments);
      };
    });
  }
  try { if (typeof WebGLRenderingContext !== 'undefined') patchGL(WebGLRenderingContext.prototype); } catch (e) {}
  try { if (typeof WebGL2RenderingContext !== 'undefined') patchGL(WebGL2RenderingContext.prototype); } catch (e) {}
})();
"""


def build_stealth_script(profile: dict) -> str:
    if not _valid(profile):
        raise ValueError("invalid fingerprint profile")
    payload = {k: profile[k] for k in (
        "os", "platform", "languages", "hardware_concurrency", "device_memory",
        "max_touch_points", "webgl_vendor", "webgl_renderer", "noise_seed")}
    payload["screen"] = applied_screen(profile)
    blob = json.dumps(payload, ensure_ascii=True, sort_keys=True).replace("<", "\\u003c")
    return _STEALTH_TEMPLATE.replace("__FP_JSON__", blob).strip()
