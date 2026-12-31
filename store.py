"""账号池与任务存储（JSON 落盘，原子写）。"""
from __future__ import annotations

import datetime as _dt
import json
import os
import re
import tempfile
import threading
import time
import uuid

from proxy import public_proxy

_LOCK = threading.RLock()

# 登录会话存在性检查；可用性仍须经上游认证（与 engine 一致）
# hatch_vml 是可选工作区令牌，缺失不能据此拒绝会话导入
ESSENTIAL_COOKIES = ("hatch_sess",)
ONE_TAP_COOKIE = "__Host-hatch_one_tap"
DEVICE_COOKIE = "hatch_native_auth_device"

# 登录态瞬时握手 cookie（仅在 /api/auth/native/* 10 分钟窗口内使用，落盘保存会残留负有效期垃圾）
EPHEMERAL_AUTH_COOKIES = frozenset({
    "hatch_native_auth_csrf",
    "hatch_native_auth_state",
    "hatch_native_auth_temp",
    "hatch_native_auth_save_login",
    "hatch_native_auth_provider_sso",
    "hatch_native_auth_provider_disclosure",
    "hatch_native_auth_provider_completion",
    "oauth_csrf_token",
    "hatch_post_login_oauth_url",
})

# One-Tap 静默免密续签提前量：
#   - hatch_sess 寿命 30 天（/api/session 仅续签 48h hatch_vml，不延长 hatch_sess），剩 <15 天提前续签
#   - hatch_native_auth_device 寿命 30 天，剩 <15 天提前续签
#   - __Host-hatch_one_tap 寿命 90 天，剩 <30 天提前续签
SESS_RENEW_THRESHOLD = 15 * 86400
DEVICE_RENEW_THRESHOLD = 15 * 86400
ONETAP_RENEW_THRESHOLD = 30 * 86400


def _is_pos(v) -> bool:
    try:
        return int(v) > 0
    except (TypeError, ValueError):
        return False


def clean_auth_cookies(cookies: dict | None,
                       cookies_exp: dict | None = None) -> tuple[dict, dict]:
    """清理瞬时认证握手 cookie 与无效过期时间戳，保留有效业务及免密续签凭据。"""
    ck = {k: v for k, v in (cookies or {}).items()
          if v and k not in EPHEMERAL_AUTH_COOKIES}
    ce = {k: int(v) for k, v in (cookies_exp or {}).items()
          if _is_pos(v) and k not in EPHEMERAL_AUTH_COOKIES}
    return ck, ce


def needs_one_tap_renewal(cookies: dict | None,
                          cookies_exp: dict | None = None,
                          now: float | None = None) -> bool:
    """判断账号是否具备 __Host-hatch_one_tap 且已进入静默免密续签窗口。"""
    ck = cookies or {}
    if not ck.get(ONE_TAP_COOKIE):
        return False
    ce = cookies_exp or {}
    now_ts = int(time.time() if now is None else now)
    ot_exp = ce.get(ONE_TAP_COOKIE)
    if _is_pos(ot_exp) and int(ot_exp) <= now_ts:
        return False
    if not ck.get("hatch_sess"):
        return True
    sess_exp = ce.get("hatch_sess")
    if _is_pos(sess_exp) and (int(sess_exp) - now_ts) < SESS_RENEW_THRESHOLD:
        return True
    dev_exp = ce.get(DEVICE_COOKIE)
    if ck.get(DEVICE_COOKIE) and _is_pos(dev_exp) and (int(dev_exp) - now_ts) < DEVICE_RENEW_THRESHOLD:
        return True
    if _is_pos(ot_exp) and (int(ot_exp) - now_ts) < ONETAP_RENEW_THRESHOLD:
        return True
    return False


# hatch_vml 固定约 2 天（由 /api/session 续签），hatch_sess 固定 30 天（由 One-Tap 免密续签）。
# 账号实际可用截止时间取决于两者中较早到期的一条，避免 hatch_sess 临期时仍虚报「剩 48 小时」。
VML_TTL = 2 * 86400


def min_expiry(cookies_exp: dict | None) -> int | None:
    """核心 cookie 里最早过期的那个（通用兜底，不区分哪条决定寿命）。"""
    if not cookies_exp:
        return None
    vals = []
    for name in ESSENTIAL_COOKIES:
        v = cookies_exp.get(name)
        try:
            v = int(v)
        except (TypeError, ValueError):
            continue
        if v > 0:
            vals.append(v)
    if not vals:
        for v in cookies_exp.values():
            try:
                v = int(v)
            except (TypeError, ValueError):
                continue
            if v > 0:
                vals.append(v)
    return min(vals) if vals else None


def account_expiry(cookies_exp: dict | None,
                   base_ts: int | None = None) -> int | None:
    """账号实际失效时间。

    优先级：
      1) hatch_vml 的真实 expires（最准）；
      2) 拿不到就用 base_ts(导入/同步时刻) + VML_TTL 估算 —— 因为寿命就是 2 天；
      3) 都没有再退回核心 cookie 最早过期。
    """
    ce = cookies_exp or {}
    vml = ce.get("hatch_vml")
    sess = ce.get("hatch_sess")
    if _is_pos(vml):
        exp = int(vml)
    elif base_ts:
        exp = int(base_ts) + VML_TTL
    else:
        exp = min_expiry(ce)
    if _is_pos(sess):
        sess_ts = int(sess)
        exp = min(exp, sess_ts) if exp is not None else sess_ts
    return exp


def _read(path: str, default):
    if not os.path.isfile(path):
        return default
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:  # noqa: BLE001
        return default


def _write(path: str, obj):
    d = os.path.dirname(path)
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=d)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False, indent=1)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


class Store:
    def __init__(self, cfg):
        self.cfg = cfg
        self._last_task_disk_write = 0.0
        self.accounts: list[dict] = _read(cfg.accounts_file, [])
        for a in self.accounts:
            ck, ce = clean_auth_cookies(a.get("cookies"), a.get("cookies_exp"))
            a["cookies"] = ck
            a["cookies_exp"] = ce
            if _is_pos(ce.get("hatch_vml")) or _is_pos(ce.get("hatch_sess")):
                a["expires_at"] = account_expiry(
                    ce, a.get("expiry_anchor") or a.get("created_at"))
        self.tasks: dict[str, dict] = _read(cfg.tasks_file, {})
        self.seed_video_history_from_tasks()

    # ---------- 账号 ----------
    def add_account(self, cookies: dict, label: str = "",
                    cookies_exp: dict | None = None) -> dict:
        with _LOCK:
            aid = uuid.uuid4().hex[:12]
            ck, exp = clean_auth_cookies(cookies, cookies_exp)
            now = int(time.time())
            acc = {"id": aid, "label": label or aid, "cookies": ck,
                   "cookies_exp": exp, "expires_at": account_expiry(exp, now),
                   "expiry_anchor": None,
                   "enabled": True, "created_at": now,
                   "last_used": None, "last_keepalive": None, "use_count": 0,
                   "ok": None, "note": "", "synced_at": None}
            self.accounts.append(acc)
            _write(self.cfg.accounts_file, self.accounts)
            return acc

    @staticmethod
    def public_account(account: dict) -> dict:
        item = {k: v for k, v in account.items() if k not in ("cookies", "proxy")}
        item["proxy"] = public_proxy(account.get("proxy"))
        item["cookie_count"] = len(account.get("cookies", {}))
        return item

    def list_accounts(self) -> list[dict]:
        with _LOCK:
            now = int(time.time())
            out = []
            for a in self.accounts:
                item = self.public_account(a)
                ck = a.get("cookies") or {}
                ce = a.get("cookies_exp") or {}
                if _is_pos(ce.get("hatch_vml")) or _is_pos(ce.get("hatch_sess")):
                    item["expires_at"] = account_expiry(
                        ce, a.get("expiry_anchor") or a.get("created_at"))
                item["vml_expires_at"] = int(ce["hatch_vml"]) if _is_pos(ce.get("hatch_vml")) else None
                item["sess_expires_at"] = int(ce["hatch_sess"]) if _is_pos(ce.get("hatch_sess")) else None
                item["onetap_expires_at"] = int(ce[ONE_TAP_COOKIE]) if _is_pos(ce.get(ONE_TAP_COOKIE)) else None
                item["device_expires_at"] = int(ce[DEVICE_COOKIE]) if _is_pos(ce.get(DEVICE_COOKIE)) else None
                item["one_tap_ready"] = bool(ck.get(ONE_TAP_COOKIE)) and (
                    not _is_pos(ce.get(ONE_TAP_COOKIE)) or int(ce[ONE_TAP_COOKIE]) > now
                )
                item["one_tap_due"] = needs_one_tap_renewal(ck, ce, now)
                item["cookie_count"] = len(ck)
                item["essential_ok"] = all(ck.get(n) for n in ESSENTIAL_COOKIES)
                # 有效期是 hatch_vml 的实测 expires，还是按「2 天寿命」推算的
                item["expires_estimated"] = not _is_pos(ce.get("hatch_vml"))
                vts = self._prune_video_ts(a, now)
                v_until = int(a.get("video_cooldown_until") or 0)
                item["video_24h_count"] = len(vts)
                item["video_next_slot_at"] = (min(vts) + 86400) if vts else None
                item["video_cooldown_until"] = v_until if v_until > now else None
                item["video_cooldown_left"] = max(0, v_until - now)
                item["video_cooldown_reason"] = (a.get("video_cooldown_reason") or "") if v_until > now else ""
                out.append(item)
            return out

    def delete_account(self, aid: str) -> bool:
        with _LOCK:
            n = len(self.accounts)
            self.accounts = [a for a in self.accounts if a["id"] != aid]
            _write(self.cfg.accounts_file, self.accounts)
            return len(self.accounts) != n

    VIDEO_WINDOW_SEC = 86400
    VIDEO_HOURLY_COOLDOWN_SEC = 3600     # 命中最近 1 小时视频限额时冷却 1 小时
    VIDEO_WEEKLY_COOLDOWN_SEC = 7 * 86400  # 命中过去/最近 7 天视频额度上限时冷却 7 天
    VIDEO_REGION_COOLDOWN_SEC = 12 * 3600  # 命中账号/出口地区不支持视频生成时冷却 12 小时（改代理自动解除）
    VIDEO_QUOTA_MIN_COOLDOWN = 1800      # 至少冷却 30 分钟
    VIDEO_QUOTA_MAX_COOLDOWN = 6 * 3600  # 普通 24h 额度单次最长冷却 6 小时后自动复探
    VIDEO_QUOTA_BUFFER_SEC = 300         # 超过 24h 最旧记录再多留 5 分钟缓冲
    VIDEO_TIMEOUT_SHORT_COOLDOWN = 1200  # 新号偶发超时冷却 20 分钟
    VIDEO_TIMEOUT_HIGH_USAGE = 25        # 24h 已跑 >=25 条再超时视为大概率额度满

    _WEEKLY_QUOTA_RE = re.compile(
        r"(?:过去|最近|近|滚动)?\s*7\s*天|一周|本周|每周|"
        r"(?:past|last|rolling)\s*7\s*days?|\b7[\s-]*days?\b|\bweekly\b",
        re.I,
    )
    _HOURLY_QUOTA_RE = re.compile(
        r"(?:每小?时|(?:过去|最近|近|滚动)\s*(?<![0-9])[1一]\s*个?小时)|"
        r"\b(?:past|last|rolling)\s*(?:(?:1|one)\s*)?hours?\b|\bhourly\b",
        re.I,
    )
    _QUOTA_TEXT_RE = re.compile(
        r"额度已达|达(?:到)?[^。！？!?\n]{0,16}(?:上限|限额)|(?:额度|限额)[^。！？!?\n]{0,12}(?:耗尽|用完|用尽|上限|已达(?:到)?|已满|不足)|"
        r"限额|耗尽|用完|budget_exhausted|limit\s*(?:reached|已用完|用完)|quota\s*(?:exhausted|exceeded|reached)",
        re.I,
    )

    @classmethod
    def is_weekly_video_quota_reason(cls, reason: str) -> bool:
        return bool(reason and cls._WEEKLY_QUOTA_RE.search(reason))

    @classmethod
    def is_hourly_video_quota_reason(cls, reason: str) -> bool:
        return bool(reason and cls._HOURLY_QUOTA_RE.search(reason) and not cls._WEEKLY_QUOTA_RE.search(reason))

    _REGION_VIDEO_RE = re.compile(
        r"(?:国家|(?:所在|当前)[^。！？!?\n]{0,8}地区)[^。！？!?\n]{0,28}(?:不支持|不提供|不可用|暂不支持|未开放|无法使用)|"
        r"返回(?:了)?地区限制|地区(?:受限|限制)|"
        r"\b(?:country|region)\b[^.\n]{0,48}\b(?:not\s+(?:supported|available)|unavailable|unsupported|restricted)\b|"
        r"\b(?:not\s+(?:supported|available)|unavailable)\s+in\s+(?:your\s+|this\s+)?(?:country|region)\b",
        re.I,
    )

    @classmethod
    def is_region_video_reason(cls, reason: str) -> bool:
        return bool(reason and cls._REGION_VIDEO_RE.search(reason))

    @staticmethod
    def format_cooldown_wake(until: int, now: int | None = None) -> str:
        cur = int(now if now is not None else time.time())
        fmt = "%m-%d %H:%M" if (until - cur) >= 20 * 3600 else "%H:%M"
        return time.strftime(fmt, time.localtime(until))

    @classmethod
    def _prune_video_ts(cls, acc: dict, now: float | None = None) -> list[int]:
        cur = int(now if now is not None else time.time())
        cutoff = cur - cls.VIDEO_WINDOW_SEC
        raw = acc.get("video_timestamps") or []
        cleaned = sorted(int(x) for x in raw if isinstance(x, (int, float)) and int(x) > cutoff)
        return cleaned

    @staticmethod
    def _weekly_reset_ts(acc: dict) -> int:
        """Parse the account quota snapshot's weekly reset date to a timestamp."""
        quota = acc.get("quota") or {}
        text = str(quota.get("weekly_reset") or "").strip()
        if not text:
            return 0
        text = text.rstrip(".")
        now_dt = _dt.datetime.now()
        fmts = ("%b %d, %Y", "%B %d, %Y", "%b %d", "%B %d",
                "%Y-%m-%d", "%Y/%m/%d", "%m-%d", "%m/%d")
        for fmt in fmts:
            try:
                parsed = _dt.datetime.strptime(text, fmt)
            except ValueError:
                continue
            if "%Y" not in fmt:
                parsed = parsed.replace(year=now_dt.year)
                if (now_dt - parsed).days > 1:
                    parsed = parsed.replace(year=now_dt.year + 1)
            return int(parsed.timestamp())
        return 0

    def is_video_cooling(self, acc: dict, now: float | None = None) -> bool:
        cur = now if now is not None else time.time()
        return (acc.get("video_cooldown_until") or 0) > cur

    def earliest_video_cooldown(self, exclude_ids: set[str] | None = None) -> int | None:
        with _LOCK:
            now = int(time.time())
            excl = set(exclude_ids or [])
            live = [a for a in self.accounts
                    if a.get("enabled", True) and a.get("cookies")
                    and a.get("ok") is not False and a["id"] not in excl]
            if not live:
                return None
            if any((a.get("video_cooldown_until") or 0) <= now for a in live):
                return 0
            return min(int(a.get("video_cooldown_until") or 0) for a in live)

    def has_non_cooling_video_account(self, exclude_ids: set[str] | None = None) -> bool:
        with _LOCK:
            now = time.time()
            excl = set(exclude_ids or [])
            return any(
                a.get("enabled", True) and a.get("cookies")
                and a.get("ok") is not False
                and a["id"] not in excl
                and (a.get("video_cooldown_until") or 0) <= now
                for a in self.accounts
            )

    def record_video_success(self, aid: str) -> int:
        with _LOCK:
            now = int(time.time())
            for a in self.accounts:
                if a["id"] == aid:
                    vts = self._prune_video_ts(a, now)
                    vts.append(now)
                    a["video_timestamps"] = vts
                    a["video_cooldown_until"] = 0
                    a["video_cooldown_reason"] = ""
                    a["video_quota_streak"] = 0
                    a["video_timeout_streak"] = 0
                    break
            _write(self.cfg.accounts_file, self.accounts)
            return now

    def mark_video_cooldown(self, aid: str, reason: str, mode: str = "quota") -> int:
        with _LOCK:
            now = int(time.time())
            until = now + self.VIDEO_QUOTA_MIN_COOLDOWN
            for a in self.accounts:
                if a["id"] != aid:
                    continue
                vts = self._prune_video_ts(a, now)
                a["video_timestamps"] = vts
                rolling_wake = (min(vts) + self.VIDEO_WINDOW_SEC + self.VIDEO_QUOTA_BUFFER_SEC) if vts else 0

                is_weekly = (mode == "weekly") or (mode == "quota" and self.is_weekly_video_quota_reason(reason))
                is_hourly = (not is_weekly) and (
                    mode == "hourly" or (mode == "quota" and self.is_hourly_video_quota_reason(reason))
                )
                if mode == "region":
                    until = now + self.VIDEO_REGION_COOLDOWN_SEC
                elif is_weekly:
                    streak = int(a.get("video_quota_streak") or 0) + 1
                    a["video_quota_streak"] = streak
                    reset_ts = self._weekly_reset_ts(a)
                    if reset_ts and reset_ts > now:
                        until = max(now + self.VIDEO_QUOTA_MIN_COOLDOWN,
                                    min(reset_ts, now + self.VIDEO_WEEKLY_COOLDOWN_SEC))
                    else:
                        until = now + self.VIDEO_WEEKLY_COOLDOWN_SEC
                elif is_hourly:
                    streak = int(a.get("video_quota_streak") or 0) + 1
                    a["video_quota_streak"] = streak
                    until = now + self.VIDEO_HOURLY_COOLDOWN_SEC
                elif mode == "quota":
                    streak = int(a.get("video_quota_streak") or 0) + 1
                    a["video_quota_streak"] = streak
                    esc = (3600, 7200, 14400, 21600)[min(streak - 1, 3)]
                    if streak == 1 and rolling_wake > now:
                        until = max(now + self.VIDEO_QUOTA_MIN_COOLDOWN,
                                    min(rolling_wake, now + self.VIDEO_QUOTA_MAX_COOLDOWN))
                    else:
                        cand = max(now + esc, rolling_wake) if rolling_wake > now else (now + esc)
                        until = min(cand, now + self.VIDEO_QUOTA_MAX_COOLDOWN)
                else:
                    t_streak = int(a.get("video_timeout_streak") or 0) + 1
                    a["video_timeout_streak"] = t_streak
                    if len(vts) >= self.VIDEO_TIMEOUT_HIGH_USAGE or t_streak >= 2:
                        if rolling_wake > now:
                            until = max(now + 3600, min(rolling_wake, now + self.VIDEO_QUOTA_MAX_COOLDOWN))
                        else:
                            until = now + (3600 if t_streak == 1 else 7200)
                    else:
                        until = now + self.VIDEO_TIMEOUT_SHORT_COOLDOWN

                a["video_cooldown_until"] = int(until)
                a["video_cooldown_reason"] = (reason or "")[:200]
                wake_str = self.format_cooldown_wake(int(until), now)
                if mode == "region":
                    tag = "地区受限冷却"
                elif is_weekly:
                    tag = "7天额度冷却"
                elif is_hourly:
                    tag = "小时额度冷却"
                elif mode == "quota":
                    tag = "额度冷却"
                else:
                    tag = "超时冷却"
                a["ok"] = True
                a["note"] = f"⏳ 视频{tag}至 {wake_str}（24h已出 {len(vts)} 条）: {(reason or '')[:140]}"
                a["checked_at"] = now
                break
            _write(self.cfg.accounts_file, self.accounts)
            return int(until)

    def clear_video_cooldown(self, aid: str) -> bool:
        with _LOCK:
            now = int(time.time())
            changed = False
            for a in self.accounts:
                if a["id"] == aid:
                    a["video_cooldown_until"] = 0
                    a["video_cooldown_reason"] = ""
                    a["video_quota_streak"] = 0
                    a["video_timeout_streak"] = 0
                    a["video_cooldown_cleared_at"] = now
                    if (a.get("note") or "").startswith("⏳ 视频"):
                        a["note"] = "已手动解除视频冷却"
                    changed = True
                    break
            if changed:
                _write(self.cfg.accounts_file, self.accounts)
            return changed

    def seed_video_history_from_tasks(self):
        """启动时从历史 tasks.json 自动回填各账号滚动 24h 视频次数与冷却状态。"""
        with _LOCK:
            now = int(time.time())
            cutoff = now - self.VIDEO_WINDOW_SEC
            by_acc_ok: dict[str, list[tuple[int, int]]] = {}
            by_acc_latest: dict[str, dict] = {}
            tasks_iter = self.tasks.values() if isinstance(self.tasks, dict) else (self.tasks or [])
            for t in tasks_iter:
                if not isinstance(t, dict) or t.get("kind") != "video":
                    continue
                aid = t.get("account")
                if not aid:
                    continue
                created = int(t.get("created_at") or 0)
                ts = int(t.get("video_completed_at") or t.get("updated_at") or created)
                st = t.get("status")
                if st == "completed" and ts > cutoff:
                    by_acc_ok.setdefault(aid, []).append((ts, created))
                if st not in ("completed", "failed"):
                    continue
                err_s = str(t.get("error") or "")
                if st == "failed" and any(ign in err_s for ign in ("服务重启中断", "已取消", "另一路并行生成已先出片")):
                    continue
                prev = by_acc_latest.get(aid)
                if prev is None or ts > int(prev.get("video_completed_at") or prev.get("updated_at") or prev.get("created_at") or 0):
                    by_acc_latest[aid] = t

            changed = False
            for a in self.accounts:
                aid = a["id"]
                existing = self._prune_video_ts(a, now)
                # Match each success once. Older versions also seeded created_at.
                # Preserve unrelated events and distinct jobs finishing the same second.
                successes = sorted(by_acc_ok.get(aid, []))
                merged = [end for end, _ in successes]
                unmatched = list(existing)
                for end in merged:
                    if end in unmatched:
                        unmatched.remove(end)
                    else:
                        # Pre-1.6.18 completion was recorded just before updated_at.
                        near = next((v for v in reversed(unmatched) if end - 5 <= v < end), None)
                        if near is not None:
                            unmatched.remove(near)
                for end, start in successes:
                    if start < end - 5 and start in unmatched and start not in merged:
                        unmatched.remove(start)
                merged = sorted(merged + unmatched)
                if merged != (a.get("video_timestamps") or []):
                    a["video_timestamps"] = merged
                    changed = True

                cleared_at = int(a.get("video_cooldown_cleared_at") or 0)
                cur_until = int(a.get("video_cooldown_until") or 0)

                latest = by_acc_latest.get(aid)
                if latest and latest.get("status") == "failed":
                    fts = int(latest.get("updated_at") or latest.get("created_at") or 0)
                    err_txt = str(latest.get("error") or "")
                    weekly = err_txt.startswith("视频周额度已耗尽")
                    is_quota = weekly or (bool(self._QUOTA_TEXT_RE.search(err_txt)) and "已恢复" not in err_txt)
                    is_weekly = weekly or (is_quota and self.is_weekly_video_quota_reason(err_txt))
                    is_hi_timeout = ("等待生成超时" in err_txt and len(merged) >= self.VIDEO_TIMEOUT_HIGH_USAGE)
                    if is_weekly and now - fts <= self.VIDEO_WEEKLY_COOLDOWN_SEC and fts > cleared_at:
                        until = fts + self.VIDEO_WEEKLY_COOLDOWN_SEC
                        if until > now and cur_until < until - 60:
                            a["video_cooldown_until"] = int(until)
                            a["video_cooldown_reason"] = err_txt[:200]
                            a["video_quota_streak"] = max(1, int(a.get("video_quota_streak") or 0))
                            wake_str = self.format_cooldown_wake(int(until), now)
                            a["note"] = f"⏳ 视频7天额度冷却至 {wake_str}（24h已出 {len(merged)} 条）: {err_txt[:130]}"
                            cur_until = int(until)
                            changed = True
                    elif now - fts <= 6 * 3600 and fts > cleared_at and cur_until <= now:
                        is_hourly = is_quota and not is_weekly and self.is_hourly_video_quota_reason(err_txt)
                        if is_hourly:
                            until = fts + self.VIDEO_HOURLY_COOLDOWN_SEC
                            if until > now:
                                a["video_cooldown_until"] = int(until)
                                a["video_cooldown_reason"] = err_txt[:200]
                                a["video_quota_streak"] = max(1, int(a.get("video_quota_streak") or 0))
                                wake_str = self.format_cooldown_wake(int(until), now)
                                a["note"] = f"⏳ 视频小时额度冷却至 {wake_str}（24h已出 {len(merged)} 条）: {err_txt[:130]}"
                                cur_until = int(until)
                                changed = True
                        elif is_quota or is_hi_timeout:
                            rolling_wake = (min(merged) + self.VIDEO_WINDOW_SEC + self.VIDEO_QUOTA_BUFFER_SEC) if merged else 0
                            until = max(now + self.VIDEO_QUOTA_MIN_COOLDOWN,
                                        min(rolling_wake, now + self.VIDEO_QUOTA_MAX_COOLDOWN)) if rolling_wake > now else (fts + 2 * 3600)
                            if until > now:
                                a["video_cooldown_until"] = int(until)
                                a["video_cooldown_reason"] = err_txt[:200]
                                a["video_quota_streak"] = max(1, int(a.get("video_quota_streak") or 0))
                                wake_str = self.format_cooldown_wake(int(until), now)
                                a["note"] = f"⏳ 视频额度冷却至 {wake_str}（24h已出 {len(merged)} 条）: {err_txt[:130]}"
                                cur_until = int(until)
                                changed = True

                # 若账号自身已记录 7 天限额冷却原因（例如任务内换号成功未落入 tasks.json 失败项），
                # 且旧版本只给了 <=6h 冷却，则升级补足至 7 天。
                saved_reason = str(a.get("video_cooldown_reason") or "")
                checked_at = int(a.get("checked_at") or 0)
                if (saved_reason and self.is_weekly_video_quota_reason(saved_reason)
                        and self._QUOTA_TEXT_RE.search(saved_reason)
                        and checked_at > cleared_at and now - checked_at <= self.VIDEO_WEEKLY_COOLDOWN_SEC):
                    # 若在 checked_at 之后有成功视频，说明额度已恢复，不重复冷却
                    newest_ok = max(merged) if merged else 0
                    if newest_ok <= checked_at:
                        until = checked_at + self.VIDEO_WEEKLY_COOLDOWN_SEC
                        if until > now and cur_until < until - 60:
                            a["video_cooldown_until"] = int(until)
                            a["video_quota_streak"] = max(1, int(a.get("video_quota_streak") or 0))
                            wake_str = self.format_cooldown_wake(int(until), now)
                            a["note"] = f"⏳ 视频7天额度冷却至 {wake_str}（24h已出 {len(merged)} 条）: {saved_reason[:130]}"
                            changed = True
            if changed:
                _write(self.cfg.accounts_file, self.accounts)

    @staticmethod
    def _account_proxy_key(acc: dict) -> str:
        pr = acc.get("proxy")
        if isinstance(pr, dict):
            srv = str(pr.get("server") or pr.get("url") or "").strip().lower()
            return srv or "__direct__"
        if isinstance(pr, str) and pr.strip():
            return pr.strip().lower()
        return "__direct__"

    def pick_account(self, preferred_id: str | None = None, rotate: bool = True,
                     force_rotate: bool = False, exclude_id: str | None = None,
                     exclude_ids: set[str] | list[str] | None = None,
                     avoid_proxies: set[str] | list[str] | None = None,
                     record_use: bool = True, kind: str | None = None) -> dict | None:
        """选择可用账号：视频任务自动跳过处于 24h 额度冷却的账号，并优先按 24h 已出片数最少均摊负载。
        exclude_ids: 需要排除的账号 ID 集合（例如正在被其他并发线程占用或本次已尝试失败的账号）。"""
        with _LOCK:
            now = time.time()
            live = [a for a in self.accounts if a.get("enabled", True) and a.get("cookies")]
            if not live:
                return None
            blocked = set(exclude_ids or [])
            if exclude_id:
                blocked.add(exclude_id)
            if blocked:
                available = [a for a in live if a["id"] not in blocked]
                if available:
                    live = available
                elif exclude_ids is not None:
                    return None
                elif len(live) > 1:
                    live = [a for a in live if a["id"] != exclude_id] or live

            is_video = (kind == "video")
            if is_video:
                ready = [a for a in live if a.get("ok") is not False and (a.get("video_cooldown_until") or 0) <= now]
                if not ready:
                    return None
                candidates = ready
            else:
                if preferred_id and not rotate and not force_rotate:
                    for a in live:
                        if a["id"] == preferred_id and a.get("ok") is not False:
                            self._sticky_id = preferred_id
                            self._sticky_count = 1
                            if record_use:
                                a["last_used"] = now
                                a["use_count"] = a.get("use_count", 0) + 1
                                _write(self.cfg.accounts_file, self.accounts)
                            return a
                healthy = [a for a in live if a.get("ok") is not False]
                candidates = healthy if healthy else live

            avoid_p = set(avoid_proxies or ())
            if is_video:
                candidates.sort(key=lambda a: (
                    1 if (avoid_p and self._account_proxy_key(a) in avoid_p) else 0,
                    a.get("last_used") or 0.0,
                    len(self._prune_video_ts(a, now)),
                    a.get("use_count") or 0,
                ))
            else:
                candidates.sort(key=lambda a: (
                    1 if (avoid_p and self._account_proxy_key(a) in avoid_p) else 0,
                    a.get("last_used") or 0.0,
                    a.get("use_count") or 0,
                ))

            acc = candidates[0]
            self._sticky_id = acc["id"]
            self._sticky_count = 1
            if record_use:
                acc["last_used"] = now
                acc["use_count"] = acc.get("use_count", 0) + 1
                _write(self.cfg.accounts_file, self.accounts)
            return acc

    def touch_keepalive(self, aid: str, ok: bool | None = True, note: str = ""):
        """ok=None 仅记录未确认的检测；保留上次账号状态、成功保活时间和有效期。"""
        with _LOCK:
            now_ts = int(time.time())
            for a in self.accounts:
                if a["id"] == aid:
                    if ok is not None:
                        a["ok"] = ok
                    if ok is True:
                        a["last_keepalive"] = now_ts
                        # ponytail: 只信实际 Cookie 到期时间或原导入锚点，不凭检测成功虚推 48h。
                        a["expires_at"] = account_expiry(
                            a.get("cookies_exp"), a.get("expiry_anchor") or a.get("created_at"))
                    if note:
                        a["note"] = note[:300]
                    a["checked_at"] = now_ts
            _write(self.cfg.accounts_file, self.accounts)

    def mark(self, aid: str, ok: bool, note: str = ""):
        with _LOCK:
            for a in self.accounts:
                if a["id"] == aid:
                    a["ok"] = ok
                    a["note"] = note[:300]
                    a["checked_at"] = int(time.time())
            _write(self.cfg.accounts_file, self.accounts)

    def get_account(self, aid: str) -> dict | None:
        with _LOCK:
            for a in self.accounts:
                if a["id"] == aid:
                    return a
            return None

    def update_account(self, aid: str, **kw) -> dict | None:
        """更新标签 / 启用状态 / cookies / 有效期等；值为 None 的字段跳过。

        传了 cookies_exp 会自动重算 expires_at，不用调用方自己算。
        估算锚点 expiry_anchor 的维护规则（避免有效期被反复虚推）：
          - 读到了 hatch_vml 的真实 expires  -> 清空锚点，直接用真值；
          - 读不到且锚点为空                -> 把锚点钉在当下（只钉一次）；
          - 补入全新会话 cookie（重登）      -> 调用方显式传 expiry_anchor=now 重置。
        """
        with _LOCK:
            for a in self.accounts:
                if a["id"] == aid:
                    if "cookies" in kw and kw["cookies"] is not None:
                        kw["cookies"], _ = clean_auth_cookies(kw["cookies"], None)
                    if "cookies_exp" in kw and kw["cookies_exp"] is not None:
                        _, kw["cookies_exp"] = clean_auth_cookies(None, kw["cookies_exp"])
                    for k, v in kw.items():
                        if v is not None or k == "ok":
                            a[k] = v
                    if "cookies_exp" in kw and kw["cookies_exp"] is not None:
                        ce = a["cookies_exp"]
                        if _is_pos(ce.get("hatch_vml")):
                            a["expiry_anchor"] = None
                        elif not a.get("expiry_anchor"):
                            a["expiry_anchor"] = int(time.time())
                        a["expires_at"] = account_expiry(
                            ce, a.get("expiry_anchor") or a.get("created_at"))
                    _write(self.cfg.accounts_file, self.accounts)
                    return a
        return None

    def stats(self) -> dict:
        with _LOCK:
            now = int(time.time())
            total = len(self.accounts)
            enabled = sum(1 for a in self.accounts if a.get("enabled", True))
            bad = sum(1 for a in self.accounts
                      if a.get("enabled", True) and a.get("ok") is False)
            healthy = sum(1 for a in self.accounts
                          if a.get("enabled", True) and a.get("ok") is True)
            expiring = sum(1 for a in self.accounts
                           if a.get("enabled", True)
                           and a.get("expires_at")
                           and a["expires_at"] - now < 3 * 86400)
            expired = sum(1 for a in self.accounts
                          if a.get("enabled", True)
                          and a.get("expires_at") and a["expires_at"] <= now)
            return {"total": total, "enabled": enabled, "disabled": total - enabled,
                    "healthy": healthy, "error": bad,
                    "expiring": expiring, "expired": expired}

    # ---------- 任务 ----------
    def create_task(self, kind: str, prompt: str) -> dict:
        with _LOCK:
            tid = "task_" + uuid.uuid4().hex[:20]
            t = {"id": tid, "object": "task", "kind": kind, "prompt": prompt,
                 "status": "queued", "created_at": int(time.time()),
                 "updated_at": int(time.time()), "result": None, "error": None}
            self.tasks[tid] = t
            _write(self.cfg.tasks_file, self.tasks)
            self._last_task_disk_write = time.monotonic()
            return t

    def update_task(self, tid: str, **kw):
        with _LOCK:
            t = self.tasks.get(tid)
            if not t:
                return None
            old_progress = t.get("progress") or 0
            t.update(kw)
            t["updated_at"] = int(time.time())
            progress_only = bool(kw) and set(kw.keys()) <= {"progress", "queue_elapsed"}
            now_mono = time.monotonic()
            new_progress = t.get("progress") or 0
            should_flush = (
                not progress_only
                or abs(float(new_progress) - float(old_progress)) >= 10
                or (now_mono - self._last_task_disk_write) >= 3.0
            )
            if should_flush:
                _write(self.cfg.tasks_file, self.tasks)
                self._last_task_disk_write = now_mono
            return t

    def get_task(self, tid: str) -> dict | None:
        with _LOCK:
            return self.tasks.get(tid)

    def list_tasks(self, limit: int = 50) -> list[dict]:
        with _LOCK:
            items = sorted(self.tasks.values(),
                           key=lambda t: t.get("created_at") or 0, reverse=True)
            return items[:limit]

    def delete_task(self, tid: str) -> bool:
        with _LOCK:
            if tid in self.tasks:
                del self.tasks[tid]
                _write(self.cfg.tasks_file, self.tasks)
                return True
            return False

    def clear_tasks(self, keep: int = 0) -> int:
        with _LOCK:
            items = sorted(self.tasks.values(),
                           key=lambda t: t.get("created_at") or 0, reverse=True)
            keep_ids = {t["id"] for t in items[:keep]}
            removed = len(self.tasks) - len(keep_ids)
            self.tasks = {k: v for k, v in self.tasks.items() if k in keep_ids}
            _write(self.cfg.tasks_file, self.tasks)
            return max(0, removed)
