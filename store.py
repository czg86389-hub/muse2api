"""账号池与任务存储（JSON 落盘，原子写）。"""
from __future__ import annotations

import copy
import json
import os
import re
import tempfile
import threading
import time
import uuid

from proxy import public_proxy

_LOCK = threading.Lock()

# Limite de geração do período (janela deslizante de 24 h no serviço de origem).
# MEDIDO em 03/12/2026 — o serviço escreve a MESMA barreira de várias formas, com verbos diferentes:
#   "账号已达到过去 24 小时的视频生成上限"      (alcançou)
#   "账号还是卡在最近 24 小时的视频生成上限"    (está preso em)
#   "已达到过去 24 小时的视频生成上限… 此时重试也不会成功"
# Por isso o padrão exige só DUAS coisas: a marca temporal (24 小时 / 最近 24 / 过去 24) e a palavra
# "上限" (limite/teto). Verbo no meio é livre. Repetir não adianta: a conta sai do sorteio até liberar.
_LIMITE_DO_PERIODO = re.compile(
    r"(?:(?:过去|最近|近)\s*24\s*(?:个)?\s*(?:小时|时)|24\s*(?:hour|hours|h|hrs))[^\n]{0,40}上限|"
    r"上限[^\n]{0,40}(?:(?:过去|最近|近)\s*24\s*(?:个)?\s*(?:小时|时)|24\s*(?:hour|hours|h|hrs))|"
    r"视频生成上限|video generation limit",
    re.I)
_ESPERA_LIMITE_S = 6 * 3600   # primeira espera: 6 h (o limite é deslizante; reavalia depois)

# 登录会话存在性检查；可用性仍须经上游认证（与 engine 一致）
# hatch_vml 是可选工作区令牌，缺失不能据此拒绝会话导入
ESSENTIAL_COOKIES = ("hatch_sess",)


def _is_pos(v) -> bool:
    try:
        return int(v) > 0
    except (TypeError, ValueError):
        return False


# hatch_vml 固定约 2 天，且不因使用而延长 —— 它就是决定账号寿命的那条 cookie。
# 实测对照：生成前后 synced_at 变了、也捞到新 cookie，但 4 条核心 cookie 的
# expires 一动不动。所以拿不到 hatch_vml 的 expires 时，按「导入时间 + 2 天」估算，
# 而不是退回到 hatch_native_auth_device 的 30 天（那个不决定生死，会误导用户）。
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
    if _is_pos(vml):
        return int(vml)
    if base_ts:
        return int(base_ts) + VML_TTL
    return min_expiry(ce)


def _read(path: str, default):
    if not os.path.isfile(path):
        return default
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:  # noqa: BLE001
        return default


def _read_video_idempotency(path: str) -> dict:
    if not os.path.isfile(path):
        return {}
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError("video idempotency ledger is unreadable; refusing unsafe retries") from exc
    if not isinstance(data, dict):
        raise RuntimeError("video idempotency ledger has an invalid shape; refusing unsafe retries")
    return data


def _write(path: str, obj):
    d = os.path.dirname(path)
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=d)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False, indent=1)
        deadline = time.monotonic() + 5.0
        pause = 0.01
        while True:
            try:
                os.replace(tmp, path)
                break
            except PermissionError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(pause)
                pause = min(pause * 2, 0.25)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


class Store:
    def __init__(self, cfg):
        self.cfg = cfg
        self.accounts: list[dict] = _read(cfg.accounts_file, [])
        for a in self.accounts:
            ce = a.get("cookies_exp") or {}
            if _is_pos(ce.get("hatch_vml")):
                a["expires_at"] = int(ce["hatch_vml"])
        self.tasks: dict[str, dict] = _read(cfg.tasks_file, {})
        self.video_idempotency: dict[str, dict] = _read_video_idempotency(cfg.video_idempotency_file)
        ledger_changed = False
        for task in self.tasks.values():
            ledger_changed = self._remember_video_idempotency(task, persist=False) or ledger_changed
        if ledger_changed:
            _write(cfg.video_idempotency_file, self.video_idempotency)
        self._reconciliar_uso_video_gerenciado()

    def _remember_video_idempotency(self, task: dict, persist: bool = True) -> bool:
        key = task.get("video_request_key")
        if not (task.get("system_managed") and key and task.get("video_request_hash")):
            return False
        fields = ("id", "status", "progress", "created_at", "updated_at", "error",
                  "account", "attempts", "url", "video", "result",
                  "video_request_key", "video_request_hash", "kind", "system_managed")
        record = {name: copy.deepcopy(task[name]) for name in fields if name in task}
        changed = self.video_idempotency.get(key) != record
        if changed:
            self.video_idempotency[key] = record
            if persist:
                _write(self.cfg.video_idempotency_file, self.video_idempotency)
        return changed

    @staticmethod
    def _e_tarefa_de_video_gerenciada(task: dict) -> bool:
        return task.get("kind") == "video" and task.get("system_managed") is True

    def _conta_da_tarefa(self, task: dict) -> dict | None:
        aid = str(task.get("account") or task.get("account_id_requested") or "")
        return next((account for account in self.accounts if str(account.get("id")) == aid), None)

    def _registrar_resultado_video_gerenciado(self, tid: str, task: dict) -> bool:
        """Persist observed usage and confirmed-limit lower bounds on the account record."""
        if not self._e_tarefa_de_video_gerenciada(task):
            return False
        account = self._conta_da_tarefa(task)
        if not account:
            return False
        changed = False
        if task.get("status") in {"completed", "succeeded", "success", "done"}:
            at = int(task.get("completed_at") or task.get("updated_at") or time.time())
            events = account.setdefault("managed_video_successes", [])
            if not any(event.get("task_id") == tid for event in events if isinstance(event, dict)):
                events.append({"task_id": tid, "at": at})
                changed = True
            cutoff = int(time.time()) - 30 * 86400
            kept = [event for event in events if isinstance(event, dict)
                    and int(event.get("at") or 0) >= cutoff]
            if len(kept) != len(events):
                account["managed_video_successes"] = kept
                changed = True
        if (task.get("status") == "failed"
                and _LIMITE_DO_PERIODO.search(str(task.get("error") or ""))):
            at = int(task.get("updated_at") or time.time())
            events = account.get("managed_video_successes") or []
            lower_bound = sum(
                1 for event in events if isinstance(event, dict)
                and at - 24 * 3600 <= int(event.get("at") or 0) <= at
            )
            current = account.get("managed_video_limit_observation") or {}
            if at >= int(current.get("observed_at") or 0):
                observation = {"lower_bound": lower_bound, "observed_at": at}
                if observation != current:
                    account["managed_video_limit_observation"] = observation
                    changed = True
        return changed

    def _reconciliar_uso_video_gerenciado(self) -> None:
        """Recover counters from retained tasks if shutdown interrupted the account-file write."""
        changed = False
        with _LOCK:
            ordered = sorted(self.tasks.items(), key=lambda item: float(item[1].get("completed_at")
                              or item[1].get("updated_at") or item[1].get("created_at") or 0))
            for tid, task in ordered:
                changed = self._registrar_resultado_video_gerenciado(tid, task) or changed
            if changed:
                _write(self.cfg.accounts_file, self.accounts)

    # ---------- 账号 ----------
    def add_account(self, cookies: dict, label: str = "",
                    cookies_exp: dict | None = None) -> dict:
        with _LOCK:
            aid = uuid.uuid4().hex[:12]
            exp = {k: int(v) for k, v in (cookies_exp or {}).items()
                   if _is_pos(v)}
            now = int(time.time())
            acc = {"id": aid, "label": label or aid, "cookies": cookies,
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
        out = []
        for a in self.accounts:
            item = self.public_account(a)
            ce = a.get("cookies_exp") or {}
            if _is_pos(ce.get("hatch_vml")):
                item["expires_at"] = int(ce["hatch_vml"])
            item["cookie_count"] = len(a.get("cookies", {}))
            item["essential_ok"] = all(
                a.get("cookies", {}).get(n) for n in ESSENTIAL_COOKIES)
            # 有效期是 hatch_vml 的实测 expires，还是按「2 天寿命」推算的
            item["expires_estimated"] = not _is_pos(ce.get("hatch_vml"))
            out.append(item)
        return out

    def delete_account(self, aid: str) -> bool:
        with _LOCK:
            n = len(self.accounts)
            self.accounts = [a for a in self.accounts if a["id"] != aid]
            _write(self.cfg.accounts_file, self.accounts)
            return len(self.accounts) != n

    def pick_account(self, preferred_id: str | None = None, rotate: bool = True,
                     force_rotate: bool = False, exclude_id: str | None = None,
                     exclude_ids: set[str] | list[str] | None = None,
                     record_use: bool = True) -> dict | None:
        """选择可用账号：优先复用当前已预热的健康账号（减少切号重连耗时），每满 15 次或遇错自动轮转。
        exclude_ids: 需要排除的账号 ID 集合（例如正在被其他并发线程占用的账号）。"""
        with _LOCK:
            live = [a for a in self.accounts if a.get("enabled", True) and a.get("cookies")]
            # Conta que o serviço de origem barrou por limite do período sai do sorteio até liberar
            # (03/12/2026: sem isto, o sorteio devolvia a conta barrada e toda tarefa falhava em série).
            _agora = time.time()
            live = [a for a in live if int(a.get("espera_ate") or 0) <= _agora]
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
                    # 并发模式下要求避开所有繁忙账号，但当前无剩余空闲账号
                    return None
                elif len(live) > 1:
                    live = [a for a in live if a["id"] != exclude_id] or live
            if preferred_id and not rotate and not force_rotate:
                for a in live:
                    if a["id"] == preferred_id and a.get("ok") is not False:
                        self._sticky_id = preferred_id
                        self._sticky_count = 1
                        if record_use:
                            a["last_used"] = time.time()
                            a["use_count"] = a.get("use_count", 0) + 1
                            _write(self.cfg.accounts_file, self.accounts)
                        return a
            healthy = [a for a in live if a.get("ok") is not False]
            candidates = healthy if healthy else live
            candidates.sort(key=lambda a: (a.get("last_used") or 0.0, a.get("use_count") or 0))
            acc = candidates[0]
            self._sticky_id = acc["id"]
            self._sticky_count = 1
            if record_use:
                acc["last_used"] = time.time()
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

    def esperar(self, aid: str, segundos: int, motivo: str = "") -> None:
        """Põe a conta em espera até <agora + segundos>. Usado quando o serviço de origem responde
        que o limite de geração do período foi atingido: repetir não adianta, e a conta tem de sair
        do sorteio até o limite liberar. Não é falha de sessão — por isso não mexe em `ok`."""
        if not aid or segundos <= 0:
            return
        with _LOCK:
            for a in self.accounts:
                if a["id"] == aid:
                    a["espera_ate"] = int(time.time()) + int(segundos)
                    a["espera_motivo"] = (motivo or "limite do período atingido")[:200]
            _write(self.cfg.accounts_file, self.accounts)

    def em_espera(self, aid: str) -> bool:
        """True enquanto a conta está em espera. Limpa a marca quando o prazo passou."""
        with _LOCK:
            for a in self.accounts:
                if a["id"] == aid:
                    if int(a.get("espera_ate") or 0) > time.time():
                        return True
                    if "espera_ate" in a or "espera_motivo" in a:
                        a.pop("espera_ate", None)
                        a.pop("espera_motivo", None)
                        _write(self.cfg.accounts_file, self.accounts)
                    return False
        return False

    def get_account(self, aid: str) -> dict | None:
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
            return t

    def update_task(self, tid: str, **kw):
        # Tarefa que falha por LIMITE DO PERÍODO: a conta sai do sorteio até o limite liberar.
        # 03/12/2026: o serviço de origem devolve "你已达到过去 24 小时的视频生成上限" e a conta
        # continuava marcada como boa — o sorteio a escolhia de novo e tudo falhava em série.
        if str(kw.get("status") or "") == "failed":
            erro = str(kw.get("error") or "")
            if _LIMITE_DO_PERIODO.search(erro):
                alvo = kw.get("account") or (self.tasks.get(tid) or {}).get("account")
                if alvo:
                    self.esperar(alvo, _ESPERA_LIMITE_S, erro[:200])
                    kw["error"] = f"{erro} :: conta {alvo} em espera por {_ESPERA_LIMITE_S // 3600} h"
        with _LOCK:
            t = self.tasks.get(tid)
            if not t:
                return None
            if (str(kw.get("status") or "") in {"completed", "succeeded", "success", "done"}
                    and t.get("status") not in {"completed", "succeeded", "success", "done"}):
                kw.setdefault("completed_at", int(time.time()))
            t.update(kw)
            t["updated_at"] = int(time.time())
            _write(self.cfg.tasks_file, self.tasks)
            self._remember_video_idempotency(t)
            if self._registrar_resultado_video_gerenciado(tid, t):
                _write(self.cfg.accounts_file, self.accounts)
            return t

    def get_task(self, tid: str) -> dict | None:
        return self.tasks.get(tid)

    def find_video_by_request_key(self, key_hash: str) -> dict | None:
        """Return a stable snapshot for an idempotent video request lookup."""
        with _LOCK:
            task = next((item for item in self.tasks.values()
                         if item.get("video_request_key") == key_hash), None)
            task = task or self.video_idempotency.get(key_hash)
            return copy.deepcopy(task) if task else None

    def find_video_by_task_id(self, task_id: str) -> dict | None:
        with _LOCK:
            task = self.tasks.get(task_id)
            if task:
                return copy.deepcopy(task)
            task = next((item for item in self.video_idempotency.values()
                         if item.get("id") == task_id), None)
            return copy.deepcopy(task) if task else None

    def managed_video_usage_24h(self, account_id: str, now: float | None = None) -> int:
        """Count retained, completed factory-managed videos for one account in the last 24 h.

        This is observed use, not the upstream account's quota. The latter is unknown until
        Muse reports a limit or renewal timestamp.
        """
        cutoff = (time.time() if now is None else float(now)) - 24 * 60 * 60
        with _LOCK:
            account = next((item for item in self.accounts if str(item.get("id")) == str(account_id)), None)
            return sum(1 for event in (account or {}).get("managed_video_successes", [])
                       if isinstance(event, dict) and float(event.get("at") or 0) >= cutoff)

    def managed_video_limit_observation(self, account_id: str) -> dict:
        """Return only a lower bound observed before a confirmed managed 24 h limit error."""
        with _LOCK:
            account = next((item for item in self.accounts if str(item.get("id")) == str(account_id)), None)
            observation = (account or {}).get("managed_video_limit_observation") or {}
            return {"lower_bound": observation.get("lower_bound"),
                    "observed_at": observation.get("observed_at")}

    def list_tasks(self, limit: int = 50) -> list[dict]:
        items = sorted(self.tasks.values(),
                       key=lambda t: t.get("created_at") or 0, reverse=True)
        return items[:limit]

    def delete_task(self, tid: str) -> bool:
        with _LOCK:
            task = self.tasks.get(tid)
            if task and task.get("system_managed") and task.get("video_request_key"):
                if task.get("status") in {"queued", "processing"}:
                    return False
                self._remember_video_idempotency(task)
            if task:
                del self.tasks[tid]
                _write(self.cfg.tasks_file, self.tasks)
                return True
            return False

    def clear_tasks(self, keep: int = 0) -> int:
        with _LOCK:
            items = sorted(self.tasks.values(),
                           key=lambda t: t.get("created_at") or 0, reverse=True)
            keep_ids = {t["id"] for t in items[:keep]}
            for task in self.tasks.values():
                if (task.get("system_managed") and task.get("video_request_key")
                        and task.get("status") in {"queued", "processing"}):
                    keep_ids.add(task["id"])
                else:
                    self._remember_video_idempotency(task)
            removed = len(self.tasks) - len(keep_ids)
            self.tasks = {k: v for k, v in self.tasks.items() if k in keep_ids}
            _write(self.cfg.tasks_file, self.tasks)
            return max(0, removed)
