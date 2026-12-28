"""邀请码池：持久化、去重、文本识别与状态管理。

数据文件：<data_dir>/invites.json（权限 0600）。
写入方式与 fingerprint.py 一致：fcntl 进程锁 + 临时文件 fsync + 原子 os.replace；
损坏的 JSON 会被隔离为 invites.json.corrupt.<ts>，不会导致服务崩溃。

每条记录字段：
  code, status(unused|used|invalid), source_account_id, source(scan|manual),
  used_by_account_id, discovered_at, used_at, note,
  max_uses, uses_remaining, use_count, claimed_by, claimed_at
"""
from __future__ import annotations

import json
import logging
import os
import re
import tempfile
import threading
import time
from contextlib import contextmanager

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None

log = logging.getLogger("muse2api")

STORE_FILENAME = "invites.json"
STORE_VERSION = 1
STATUSES = ("unused", "used", "invalid")
SOURCES = ("scan", "manual")
CLAIM_TTL = 180  # 兑换占用超时（秒）；进程崩溃后自动释放，避免邀请码永久卡住
MAX_EXTRACT_CHARS = 100_000
MAX_IMPORT_CODES = 500

# muse.ai 前端对邀请码的规范化：trim 后转大写，且必须匹配 ^[A-Z0-9]{6,16}$
CODE_RE = re.compile(r"^[A-Z0-9]{6,16}$")
# 自由文本中的候选：两侧不能紧贴字母数字（避免从长串/哈希里截取）
_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9])([A-Za-z0-9]{6,16})(?![A-Za-z0-9])")
# 带标签的邀请码，例如 "Code: W3AGUE"、"邀请码：ABC123"、"invite code ABC123"
_LABELED_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:invitation\s*code|invite\s*code|referral\s*code|code|邀请码|邀請碼|推荐码|推薦碼)"
    r"\s*(?:is)?\s*[:：=]?\s*([A-Za-z0-9]{6,16})(?![A-Za-z0-9])",
    re.IGNORECASE)
# 链接形式：/invite/CODE、#muse_invite_code=CODE、?invite=CODE
_LINK_RE = re.compile(
    r"(?:/invite/|muse_invite_code=|[?&]invite=)([A-Za-z0-9]{6,16})(?![A-Za-z0-9])",
    re.IGNORECASE)


def normalize_code(value) -> str | None:
    if not isinstance(value, str):
        return None
    code = value.strip().upper()
    return code if CODE_RE.match(code) else None


def _looks_like_code(token: str, strict: bool) -> bool:
    """strict=True 时要求同时含字母和数字，避免把普通英文单词当成邀请码。"""
    if not CODE_RE.match(token.upper()):
        return False
    if not strict:
        return True
    return any(c.isdigit() for c in token) and any(c.isalpha() for c in token)


def _as_int(value):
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


def _as_account_id(value) -> str | None:
    if value is None or value is False:
        return None
    text = str(value).strip()
    return text[:120] if text else None


def extract_codes(text) -> list[str]:
    """从自由文本 / 列表中识别邀请码，返回去重后的规范化邀请码（保持出现顺序）。"""
    if text is None:
        return []
    if isinstance(text, (list, tuple, set)):
        out: list[str] = []
        for item in text:
            for code in extract_codes(item):
                if code not in out:
                    out.append(code)
                    if len(out) >= MAX_IMPORT_CODES:
                        return out
        return out
    if not isinstance(text, str):
        text = str(text)
    if len(text) > MAX_EXTRACT_CHARS:
        text = text[:MAX_EXTRACT_CHARS]
    found: list[tuple[int, str]] = []
    taken: list[tuple[int, int]] = []

    def add(start: int, end: int, token: str):
        code = token.upper()
        if CODE_RE.match(code):
            found.append((start, code))
            taken.append((start, end))

    for m in _LABELED_RE.finditer(text):
        add(m.start(1), m.end(1), m.group(1))
    for m in _LINK_RE.finditer(text):
        add(m.start(1), m.end(1), m.group(1))
    for line in _iter_lines(text):
        stripped = line[1].strip()
        # 整行只有一个候选（可带少量标点）时，允许纯字母邀请码
        bare = stripped.strip(" \t\"'.,;:，。；：、[]()（）<>")
        if bare and _TOKEN_RE.fullmatch(bare):
            add(line[0], line[0] + len(line[1]), bare)
    for m in _TOKEN_RE.finditer(text):
        if any(s <= m.start(1) < e for s, e in taken):
            continue
        if _looks_like_code(m.group(1), strict=True):
            add(m.start(1), m.end(1), m.group(1))
    found.sort(key=lambda x: x[0])
    out = []
    for _, code in found:
        if code not in out:
            out.append(code)
            if len(out) >= MAX_IMPORT_CODES:
                break
    return out


def _iter_lines(text: str):
    pos = 0
    for line in text.splitlines(keepends=True):
        yield pos, line
        pos += len(line)


def store_path_for(cfg) -> str | None:
    data_dir = getattr(cfg, "data_dir", None)
    return os.path.join(data_dir, STORE_FILENAME) if data_dir else None


class InviteStore:
    _locks_guard = threading.Lock()
    _locks: dict[str, threading.RLock] = {}

    def __init__(self, path: str | None):
        self.path = path
        key = os.path.realpath(path) if path else f"memory:{id(self)}"
        with self._locks_guard:
            self._lock = self._locks.setdefault(key, threading.RLock())
        self._memory = self._empty()

    # ---------------- 锁与文件 ----------------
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
        try:
            os.chmod(self._lock_path(), 0o600)
        except OSError:
            pass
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

    @contextmanager
    def _locked(self):
        with self._lock:
            fd = self._acquire_file_lock()
            try:
                yield
            finally:
                self._release_file_lock(fd)

    def _quarantine(self, reason: str) -> None:
        if not self.path or not os.path.lexists(self.path):
            return
        dest = f"{self.path}.corrupt.{int(time.time())}"
        n = 0
        while os.path.lexists(dest):
            n += 1
            dest = f"{self.path}.corrupt.{int(time.time())}.{n}"
        try:
            os.replace(self.path, dest)
            try:
                os.chmod(dest, 0o600)
            except OSError:
                pass
            log.warning("邀请码池文件%s，已隔离为 %s", reason, os.path.basename(dest))
        except OSError as e:
            log.warning("隔离损坏的邀请码池文件失败（%s）", type(e).__name__)

    @staticmethod
    def _empty() -> dict:
        return {"version": STORE_VERSION, "invites": {}}

    def _read(self) -> dict:
        if not self.path:
            return getattr(self, "_memory", None) or self._empty()
        if os.path.isdir(self.path):
            log.warning("邀请码池路径是目录：%s", os.path.basename(self.path))
            return self._empty()
        try:
            with open(self.path, encoding="utf-8") as f:
                raw = f.read()
        except FileNotFoundError:
            return self._empty()
        except OSError as e:
            log.warning("读取邀请码池失败（%s）", type(e).__name__)
            raise
        if not raw.strip():
            self._quarantine("为空")
            return self._empty()
        try:
            data = json.loads(raw)
        except ValueError:
            self._quarantine("无法解析")
            return self._empty()
        if not isinstance(data, dict) or not isinstance(data.get("invites"), dict):
            self._quarantine("格式无效")
            return self._empty()
        clean: dict[str, dict] = {}
        for key, rec in data["invites"].items():
            code = normalize_code(key)
            if not code or not isinstance(rec, dict):
                continue
            clean[code] = _clean_record(code, rec)
        data["invites"] = clean
        return data

    def _write(self, data: dict) -> None:
        if not self.path:
            self._memory = {"version": data.get("version", STORE_VERSION),
                            "invites": dict(data.get("invites") or {})}
            return
        if os.path.isdir(self.path):
            raise OSError("invite store path is a directory")
        directory = os.path.dirname(self.path) or "."
        os.makedirs(directory, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".invites-", suffix=".tmp", dir=directory)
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
            os.chmod(tmp, 0o600)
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

    def _expire_claims(self, data: dict, now: int | None = None) -> bool:
        now = int(time.time()) if now is None else now
        changed = False
        for rec in data["invites"].values():
            claimed_at = rec.get("claimed_at")
            if rec.get("claimed_by") and (not isinstance(claimed_at, int) or now - claimed_at >= CLAIM_TTL):
                rec["claimed_by"] = None
                rec["claimed_at"] = None
                changed = True
        return changed

    def _claim_active(self, rec: dict, now: int | None = None) -> bool:
        if not rec.get("claimed_by"):
            return False
        claimed_at = rec.get("claimed_at")
        now = int(time.time()) if now is None else now
        return isinstance(claimed_at, int) and now - claimed_at < CLAIM_TTL

    def _available_for(self, rec: dict, for_account_id: str | None, now: int | None = None) -> bool:
        if rec.get("status") != "unused":
            return False
        remaining = rec.get("uses_remaining")
        if isinstance(remaining, int) and remaining <= 0:
            return False
        if self._claim_active(rec, now):
            return False
        aid = _as_account_id(for_account_id)
        source = _as_account_id(rec.get("source_account_id"))
        if aid and source and aid == source:
            return False
        return True

    def _apply_usage(self, rec: dict, usage: dict | None, now: int) -> None:
        if not isinstance(usage, dict):
            return
        for key in ("max_uses", "uses_remaining", "use_count"):
            value = _as_int(usage.get(key))
            if value is not None and value >= 0:
                rec[key] = value
        remaining = rec.get("uses_remaining")
        if remaining == 0 and rec.get("status") != "invalid":
            rec["status"] = "used"
            if not rec.get("used_at"):
                rec["used_at"] = now
        elif isinstance(remaining, int) and remaining > 0 and rec.get("status") == "used":
            rec["status"] = "unused"
            rec["claimed_by"] = None
            rec["claimed_at"] = None

    # ---------------- 业务操作 ----------------
    def list_invites(self, status: str | None = None) -> list[dict]:
        if status is not None and status not in STATUSES:
            raise ValueError(f"未知状态: {status}")
        with self._locked():
            data = self._read()
            if self._expire_claims(data):
                self._write(data)
        items = [dict(r) for r in data["invites"].values()]
        if status:
            items = [r for r in items if r["status"] == status]
        items.sort(key=lambda r: (r.get("discovered_at") or 0, r["code"]))
        return items

    def import_codes(self, codes, source: str = "manual",
                     source_account_id: str | None = None,
                     statuses: dict[str, str] | None = None,
                     notes: dict[str, str] | None = None,
                     usage: dict[str, dict] | None = None) -> dict:
        """导入邀请码。codes 可为列表或自由文本；返回 added / duplicates / recognized。"""
        if source not in SOURCES:
            source = "manual"
        recognized = extract_codes(codes)
        statuses = {normalize_code(k) or k: v for k, v in (statuses or {}).items()}
        notes = {normalize_code(k) or k: v for k, v in (notes or {}).items()}
        usage_map = {normalize_code(k) or k: v for k, v in (usage or {}).items()}
        source_account_id = _as_account_id(source_account_id)
        added: list[str] = []
        duplicates: list[str] = []
        now = int(time.time())
        with self._locked():
            data = self._read()
            self._expire_claims(data, now)
            pool = data["invites"]
            dirty = False
            for code in recognized:
                if code in pool:
                    duplicates.append(code)
                    rec = pool[code]
                    # 扫描补充来源账号信息（不覆盖已有）
                    if source_account_id and not rec.get("source_account_id"):
                        rec["source_account_id"] = source_account_id
                        dirty = True
                    new_status = statuses.get(code)
                    if new_status in STATUSES and rec["status"] == "unused" and new_status != "unused":
                        rec["status"] = new_status
                        if new_status == "used" and not rec.get("used_at"):
                            rec["used_at"] = now
                        dirty = True
                    if notes.get(code) and not rec.get("note"):
                        rec["note"] = str(notes[code])[:200]
                        dirty = True
                    if code in usage_map:
                        self._apply_usage(rec, usage_map.get(code), now)
                        dirty = True
                    continue
                status = statuses.get(code) if statuses.get(code) in STATUSES else "unused"
                rec = {
                    "code": code,
                    "status": status,
                    "source_account_id": source_account_id,
                    "source": source,
                    "used_by_account_id": None,
                    "discovered_at": now,
                    "used_at": now if status == "used" else None,
                    "note": str(notes.get(code) or "")[:200],
                    "max_uses": None,
                    "uses_remaining": None,
                    "use_count": None,
                    "claimed_by": None,
                    "claimed_at": None,
                }
                self._apply_usage(rec, usage_map.get(code), now)
                pool[code] = rec
                added.append(code)
                dirty = True
            if dirty:
                self._write(data)
        return {"added": added, "duplicates": duplicates, "recognized": recognized,
                "added_count": len(added), "duplicate_count": len(duplicates)}

    def pick_unused(self, for_account_id: str | None = None) -> dict | None:
        """返回最早入池且当前可兑的 unused 邀请码（不改变状态）。"""
        now = int(time.time())
        with self._locked():
            data = self._read()
            if self._expire_claims(data, now):
                self._write(data)
            items = [dict(r) for r in data["invites"].values() if self._available_for(r, for_account_id, now)]
        items.sort(key=lambda r: (r.get("discovered_at") or 0, r["code"]))
        return items[0] if items else None

    def claim_unused(self, for_account_id: str | None = None) -> dict | None:
        """原子占用最早可用邀请码，避免并发兑换拿到同一枚。"""
        now = int(time.time())
        with self._locked():
            data = self._read()
            self._expire_claims(data, now)
            items = [r for r in data["invites"].values() if self._available_for(r, for_account_id, now)]
            items.sort(key=lambda r: (r.get("discovered_at") or 0, r["code"]))
            if not items:
                return None
            rec = items[0]
            rec["claimed_by"] = _as_account_id(for_account_id) or "_"
            rec["claimed_at"] = now
            self._write(data)
            return dict(rec)

    def claim_code(self, code: str, account_id: str | None = None) -> dict | None:
        """占用指定邀请码。已被其他兑换占用且未过期时返回 None。"""
        norm = normalize_code(code)
        if not norm:
            return None
        now = int(time.time())
        aid = _as_account_id(account_id) or "_"
        with self._locked():
            data = self._read()
            self._expire_claims(data, now)
            rec = data["invites"].get(norm)
            if not rec:
                return None
            if self._claim_active(rec, now) and rec.get("claimed_by") not in (aid, None):
                return None
            rec["claimed_by"] = aid
            rec["claimed_at"] = now
            self._write(data)
            return dict(rec)

    def release_claim(self, code: str) -> dict | None:
        norm = normalize_code(code)
        if not norm:
            return None
        with self._locked():
            data = self._read()
            rec = data["invites"].get(norm)
            if not rec:
                return None
            if rec.get("claimed_by") or rec.get("claimed_at"):
                rec["claimed_by"] = None
                rec["claimed_at"] = None
                self._write(data)
            return dict(rec)

    def record_redemption(self, code: str, account_id: str | None, note: str | None = None) -> dict | None:
        """记录一次成功兑换：多用途邀请码在剩余次数 > 0 时保持 unused。"""
        norm = normalize_code(code)
        if not norm:
            return None
        now = int(time.time())
        with self._locked():
            data = self._read()
            rec = data["invites"].get(norm)
            if not rec:
                return None
            remaining = rec.get("uses_remaining")
            if isinstance(remaining, int):
                remaining = max(0, remaining - 1)
                rec["uses_remaining"] = remaining
                use_count = rec.get("use_count")
                rec["use_count"] = (use_count + 1) if isinstance(use_count, int) else 1
                rec["status"] = "unused" if remaining > 0 else "used"
            else:
                rec["status"] = "used"
            rec["used_by_account_id"] = _as_account_id(account_id)
            rec["used_at"] = now
            rec["claimed_by"] = None
            rec["claimed_at"] = None
            if note is not None:
                rec["note"] = str(note)[:200]
            self._write(data)
            return dict(rec)

    def get(self, code: str) -> dict | None:
        norm = normalize_code(code)
        if not norm:
            return None
        with self._locked():
            data = self._read()
            if self._expire_claims(data):
                self._write(data)
            rec = data["invites"].get(norm)
        return dict(rec) if rec else None

    def mark_used(self, code: str, account_id: str | None, note: str | None = None) -> dict | None:
        return self.record_redemption(code, account_id, note=note)

    def mark_invalid(self, code: str, reason: str | None = None) -> dict | None:
        return self._update(code, status="invalid", note=reason)

    def _update(self, code: str, status: str, used_by_account_id: str | None = None,
                note: str | None = None) -> dict | None:
        norm = normalize_code(code)
        if not norm:
            return None
        with self._locked():
            data = self._read()
            rec = data["invites"].get(norm)
            if not rec:
                return None
            rec["status"] = status
            rec["claimed_by"] = None
            rec["claimed_at"] = None
            if status == "used":
                rec["used_by_account_id"] = _as_account_id(used_by_account_id)
                rec["used_at"] = int(time.time())
                if rec.get("uses_remaining") is None:
                    rec["uses_remaining"] = 0
            if note is not None:
                rec["note"] = str(note)[:200]
            self._write(data)
            return dict(rec)

    def delete_code(self, code: str) -> bool:
        norm = normalize_code(code)
        if not norm:
            return False
        with self._locked():
            data = self._read()
            if norm not in data["invites"]:
                return False
            del data["invites"][norm]
            self._write(data)
            return True

    def stats(self) -> dict:
        items = self.list_invites()
        out = {"total": len(items), "unused": 0, "used": 0, "invalid": 0}
        for r in items:
            out[r["status"]] = out.get(r["status"], 0) + 1
        return out


def _clean_record(code: str, rec: dict) -> dict:
    status = rec.get("status") if rec.get("status") in STATUSES else "unused"
    source = rec.get("source") if rec.get("source") in SOURCES else "manual"
    remaining = _as_int(rec.get("uses_remaining"))
    if remaining is not None and remaining < 0:
        remaining = 0
    if remaining == 0 and status == "unused":
        status = "used"
    claimed_at = rec.get("claimed_at") if isinstance(rec.get("claimed_at"), int) else None
    claimed_by = _as_account_id(rec.get("claimed_by"))
    if not claimed_by:
        claimed_at = None
    return {
        "code": code,
        "status": status,
        "source_account_id": _as_account_id(rec.get("source_account_id")),
        "source": source,
        "used_by_account_id": _as_account_id(rec.get("used_by_account_id")),
        "discovered_at": rec.get("discovered_at") if isinstance(rec.get("discovered_at"), int) else None,
        "used_at": rec.get("used_at") if isinstance(rec.get("used_at"), int) else None,
        "note": str(rec.get("note") or "")[:200],
        "max_uses": _as_int(rec.get("max_uses")),
        "uses_remaining": remaining,
        "use_count": _as_int(rec.get("use_count")),
        "claimed_by": claimed_by,
        "claimed_at": claimed_at,
    }


# ---------------- 默认实例（按配置 data_dir） ----------------
_default_lock = threading.Lock()
_default: InviteStore | None = None
_default_path: str | None = None


def default_store(cfg=None) -> InviteStore:
    global _default, _default_path
    if cfg is None:
        from config import CFG as cfg  # noqa: N811
    path = store_path_for(cfg)
    with _default_lock:
        if _default is None or _default_path != path:
            _default = InviteStore(path)
            _default_path = path
        return _default


def list_invites(status: str | None = None) -> list[dict]:
    return default_store().list_invites(status)


def import_codes(codes, source: str = "manual", source_account_id: str | None = None,
                 statuses: dict[str, str] | None = None,
                 notes: dict[str, str] | None = None) -> dict:
    return default_store().import_codes(codes, source=source, source_account_id=source_account_id,
                                        statuses=statuses, notes=notes)


def pick_unused(for_account_id: str | None = None) -> dict | None:
    return default_store().pick_unused(for_account_id)


def claim_unused(for_account_id: str | None = None) -> dict | None:
    return default_store().claim_unused(for_account_id)


def record_redemption(code: str, account_id: str | None) -> dict | None:
    return default_store().record_redemption(code, account_id)


def mark_used(code: str, account_id: str | None) -> dict | None:
    return default_store().mark_used(code, account_id)


def mark_invalid(code: str, reason: str | None = None) -> dict | None:
    return default_store().mark_invalid(code, reason)


def delete_code(code: str) -> bool:
    return default_store().delete_code(code)


def stats() -> dict:
    return default_store().stats()
