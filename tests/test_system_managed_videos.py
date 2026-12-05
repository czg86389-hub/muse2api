"""Factory integration contract: pinned account + idempotent async task admission."""
import asyncio
import hashlib
import os
import tempfile
from unittest.mock import patch

import pytest

# Import the service with a disposable default home if this is the first test
# module to import it. Restore both variables immediately to avoid affecting
# configuration created by other tests.
_env_before_import = {
    key: (key in os.environ, os.environ.get(key))
    for key in ("MUSE2API_HOME", "MUSE2API_KEY")
}
_IMPORT_HOME = tempfile.TemporaryDirectory(prefix="muse-system-video-")
try:
    os.environ["MUSE2API_HOME"] = _IMPORT_HOME.name
    os.environ["MUSE2API_KEY"] = "test-only"
    import app
finally:
    for key, (was_set, value) in _env_before_import.items():
        if was_set:
            os.environ[key] = value
        else:
            os.environ.pop(key, None)

from config import Config
from store import Store
import store as store_module


@pytest.fixture(autouse=True)
def isolate_service_state(tmp_path, monkeypatch):
    cfg = Config(base_dir=str(tmp_path))
    cfg.ensure_dirs()
    isolated_store = Store(cfg)
    monkeypatch.setattr(app, "CFG", cfg)
    monkeypatch.setattr(app, "store", isolated_store)
    monkeypatch.setattr(app, "ACCOUNT_POOL", app.AccountPoolManager(isolated_store))
    monkeypatch.setattr(app, "CONNECT_TICKETS", {})


async def _inline_to_thread(func, *args, **kwargs):
    return func(*args, **kwargs)


def _cleanup_new_tasks(original):
    for task_id in set(app.store.tasks) - set(original):
        app.store.update_task(task_id, system_managed=False,
                              video_request_key=None, video_request_hash=None)
        app.store.delete_task(task_id)


def test_atomic_json_write_retries_temporary_windows_permission_error():
    real_replace = store_module.os.replace
    attempts = 0

    def replace_once_with_sharing_error(source, target):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise PermissionError("temporary sharing violation")
        return real_replace(source, target)

    with tempfile.TemporaryDirectory(prefix="muse-atomic-write-") as home:
        target = os.path.join(home, "state.json")
        with patch.object(store_module.os, "replace", side_effect=replace_once_with_sharing_error):
            store_module._write(target, {"ok": True})

        assert attempts == 2
        with open(target, encoding="utf-8") as saved:
            assert saved.read() == '{\n "ok": true\n}'


def test_factory_video_request_pins_account_and_deduplicates():
    account = app.store.add_account({"hatch_sess": "session-test", "hatch_vml": "vml-test"})
    original_tasks = dict(app.store.tasks)
    request = app.VideoRequest(prompt="A quiet test scene", duration=2,
                               size="1280x720", account_id=account["id"],
                               system_managed=True)
    headers = {"idempotency_key": "factory-test-idem-key"}

    class NoStartThread:
        def __init__(self, *args, **kwargs):
            self.target = kwargs.get("target")
        def start(self):
            pass

    try:
        with patch.object(app, "_prepare_reference_images", return_value=[]), \
             patch.object(app.asyncio, "to_thread", _inline_to_thread), \
             patch.object(app.threading, "Thread", NoStartThread):
            first = asyncio.run(app.create_video(request, **headers))
            second = asyncio.run(app.create_video(request, **headers))
        assert first["task_id"] == second["task_id"]
        task = app.store.get_task(first["task_id"])
        assert task["account_id_requested"] == account["id"]
        assert task["system_managed"] is True
        assert task["attempts"] == 0
    finally:
        _cleanup_new_tasks(original_tasks)
        app.store.delete_account(account["id"])


def test_system_managed_video_requires_idempotency_key_for_direct_call():
    account = app.store.add_account({"hatch_sess": "session-required-key"})
    request = app.VideoRequest(prompt="A scene without a request key", account_id=account["id"],
                               system_managed=True)
    original_tasks = dict(app.store.tasks)
    try:
        try:
            asyncio.run(app.create_video(request))
        except app.HTTPException as exc:
            assert exc.status_code == 400
            assert "Idempotency-Key" in str(exc.detail)
        else:
            raise AssertionError("system-managed request without an idempotency key was accepted")
        assert app.store.tasks == original_tasks
    finally:
        app.store.delete_account(account["id"])


def test_idempotency_key_cannot_be_reused_for_different_video():
    account = app.store.add_account({"hatch_sess": "session-conflict", "hatch_vml": "vml-conflict"})
    request_a = app.VideoRequest(prompt="Scene A", account_id=account["id"], system_managed=True)
    request_b = app.VideoRequest(prompt="Scene B", account_id=account["id"], system_managed=True)
    headers = {"idempotency_key": "factory-conflict-key"}

    class NoStartThread:
        def __init__(self, *args, **kwargs):
            pass
        def start(self):
            pass

    original_tasks = dict(app.store.tasks)
    try:
        with patch.object(app, "_prepare_reference_images", return_value=[]), \
             patch.object(app.asyncio, "to_thread", _inline_to_thread), \
             patch.object(app.threading, "Thread", NoStartThread):
            asyncio.run(app.create_video(request_a, **headers))
            try:
                asyncio.run(app.create_video(request_b, **headers))
            except app.HTTPException as exc:
                assert exc.status_code == 409
            else:
                raise AssertionError("reused idempotency key with different payload was accepted")
    finally:
        _cleanup_new_tasks(original_tasks)
        app.store.delete_account(account["id"])


def test_idempotency_lookup_finds_task_after_lost_post_response():
    account = app.store.add_account({"hatch_sess": "session-lookup", "hatch_vml": "vml-lookup"})
    request = app.VideoRequest(prompt="Scene to reconcile", account_id=account["id"], system_managed=True)
    headers = {"idempotency_key": "factory-lookup-key"}

    class NoStartThread:
        def __init__(self, *args, **kwargs): pass
        def start(self): pass

    original_tasks = dict(app.store.tasks)
    try:
        with patch.object(app, "_prepare_reference_images", return_value=[]), \
             patch.object(app.asyncio, "to_thread", _inline_to_thread), \
             patch.object(app.threading, "Thread", NoStartThread):
            created = asyncio.run(app.create_video(request, **headers))
            app.store.update_task(created["id"], status="completed", progress=100,
                                  result={"url": "http://example.test/video.mp4"})
            # Clearing visible history must retain a compact idempotency record.
            app.store.clear_tasks()
            repeated = asyncio.run(app.create_video(request, **headers))
        assert repeated["id"] == created["id"]
        assert repeated["status"] == "completed"
        assert app.store.get_task(created["id"]) is None
        key_hash = hashlib.sha256(headers["idempotency_key"].encode()).hexdigest()
        tombstone = app.store.video_idempotency[key_hash]
        assert "prompt" not in tombstone
        assert app.Store(app.CFG).find_video_by_request_key(key_hash)["id"] == created["id"]
        found = app.find_video_by_idempotency("factory-lookup-key")
        assert found["id"] == created["id"]
        assert found["status"] == "completed"
        assert "video_request_key" not in found
        assert app.get_video(created["id"])["status"] == "completed"
        try:
            app.find_video_by_idempotency("missing-key")
        except app.HTTPException as exc:
            assert exc.status_code == 404
        else:
            raise AssertionError("missing idempotency key unexpectedly matched a task")
    finally:
        _cleanup_new_tasks(original_tasks)
        app.store.delete_account(account["id"])


def test_restart_marks_inflight_video_failed_but_keeps_idempotency_reconciliation():
    raw_key = "factory-restart-reconcile-key"
    original_tasks = dict(app.store.tasks)
    task = app.store.create_task("video", "Scene interrupted by service restart")
    app.store.update_task(
        task["id"], status="processing", system_managed=True,
        video_request_key=hashlib.sha256(raw_key.encode()).hexdigest(),
        account="restart-test-account", attempts=1,
    )

    def close_keepalive(coro):
        coro.close()

    try:
        with patch.object(app.asyncio, "create_task", close_keepalive):
            asyncio.run(app._startup())

        recovered = app.store.get_task(task["id"])
        assert recovered["status"] == "failed"
        assert recovered["video_request_key"] == hashlib.sha256(raw_key.encode()).hexdigest()

        response = app.find_video_by_idempotency(raw_key, _=None)
        assert response["id"] == task["id"]
        assert response["status"] == "failed"
        assert "video_request_key" not in response
    finally:
        _cleanup_new_tasks(original_tasks)


def test_idempotency_ledger_migrates_existing_tasks_and_fails_closed_if_corrupt():
    with tempfile.TemporaryDirectory(prefix="muse-idempotency-migration-") as home:
        cfg = Config(base_dir=home)
        cfg.ensure_dirs()
        store = Store(cfg)
        raw_key = "migration-test-key"
        key_hash = hashlib.sha256(raw_key.encode()).hexdigest()
        task = store.create_task("video", "private prompt")
        store.update_task(task["id"], status="completed", system_managed=True,
                          video_request_key=key_hash,
                          video_request_hash="migration-request-hash")
        os.remove(cfg.video_idempotency_file)

        migrated = Store(cfg)
        tombstone = migrated.find_video_by_request_key(key_hash)
        assert tombstone["id"] == task["id"]
        migrated.clear_tasks()
        assert "prompt" not in migrated.find_video_by_request_key(key_hash)

        with open(cfg.video_idempotency_file, "w", encoding="utf-8") as ledger:
            ledger.write("not json")
        try:
            Store(cfg)
        except RuntimeError as exc:
            assert "refusing unsafe retries" in str(exc)
        else:
            raise AssertionError("corrupt idempotency ledger was silently ignored")


def test_clearing_history_keeps_system_video_that_is_still_running():
    original_tasks = dict(app.store.tasks)
    task = app.store.create_task("video", "in-flight request")
    key_hash = hashlib.sha256(b"in-flight-key").hexdigest()
    app.store.update_task(task["id"], status="processing", system_managed=True,
                          video_request_key=key_hash,
                          video_request_hash="in-flight-request-hash")
    try:
        assert app.store.delete_task(task["id"]) is False
        app.store.clear_tasks()
        assert app.store.get_task(task["id"])["status"] == "processing"
    finally:
        _cleanup_new_tasks(original_tasks)


def test_system_managed_video_does_not_use_account_during_video_limit_cooldown():
    account = app.store.add_account({"hatch_sess": "session-cooldown"})
    app.store.update_account(account["id"], espera_ate=int(app.time.time()) + 3600)
    generated = []
    try:
        with patch.object(app.engine, "generate", side_effect=lambda *a, **k: generated.append(True)):
            try:
                app._run_generation_locked("scene", "video", 30,
                                           account_id=account["id"],
                                           retry_failed=False)
            except app.MuseGenerationError as exc:
                assert "冷却" in str(exc)
            else:
                raise AssertionError("video generation ignored account cooldown")
        assert generated == []
        # Non-video operations can still lease the pinned account.
        leased = app.ACCOUNT_POOL.acquire(account_id=account["id"], timeout=0.1)
        assert leased["id"] == account["id"]
        app.ACCOUNT_POOL.release(account["id"])
    finally:
        app.store.delete_account(account["id"])


def test_account_status_exposes_busy_without_session_data():
    account = app.store.add_account({"hatch_sess": "session-private", "hatch_vml": "vml-private"})
    try:
        with app.ACCOUNT_POOL.cond:
            app.ACCOUNT_POOL.busy_accounts.add(account["id"])
        listed = app.list_accounts()["accounts"]
        row = next(item for item in listed if item["id"] == account["id"])
        assert row["busy"] is True
        assert "cookies" not in row
        assert "session-private" not in repr(row)
    finally:
        with app.ACCOUNT_POOL.cond:
            app.ACCOUNT_POOL.busy_accounts.discard(account["id"])
        app.store.delete_account(account["id"])


def test_account_status_counts_only_completed_managed_videos_in_last_24h():
    account = app.store.add_account({"hatch_sess": "session-usage"})
    now = app.time.time()
    original_tasks = dict(app.store.tasks)
    try:
        app.store.tasks.update({
            "managed-recent": {"kind": "video", "system_managed": True,
                               "account": account["id"], "status": "completed",
                               "updated_at": now - 60},
            "managed-old": {"kind": "video", "system_managed": True,
                            "account": account["id"], "status": "completed",
                            "updated_at": now - 25 * 3600},
            "user-video": {"kind": "video", "system_managed": False,
                           "account": account["id"], "status": "completed",
                           "updated_at": now - 120},
            "managed-failed": {"kind": "video", "system_managed": True,
                               "account": account["id"], "status": "failed",
                               "updated_at": now - 10,
                               "error": "账号已达到过去 24 小时的视频生成上限"},
            "managed-other-account": {"kind": "video", "system_managed": True,
                                      "account": "another-account", "status": "completed",
                                      "updated_at": now - 240},
        })
        app.store._reconciliar_uso_video_gerenciado()
        app.store._reconciliar_uso_video_gerenciado()
        listed = app.list_accounts()["accounts"]
        row = next(item for item in listed if item["id"] == account["id"])
        assert row["managed_videos_24h"] == 1
        assert row["managed_video_daily_limit_lower_bound"] == 1
        assert row["managed_video_limit_observed_at"] == int(now - 10)
        app.store.clear_tasks()
        assert app.store.managed_video_usage_24h(account["id"], now=now) == 1
        assert app.store.managed_video_limit_observation(account["id"])["lower_bound"] == 1
        reopened = app.Store(app.CFG)
        assert reopened.managed_video_usage_24h(account["id"], now=now) == 1
        assert reopened.managed_video_limit_observation(account["id"])["lower_bound"] == 1
    finally:
        app.store.tasks.clear()
        app.store.tasks.update(original_tasks)
        app.store.delete_account(account["id"])


def test_short_lived_connect_ticket_imports_one_session_once():
    expired = app.issue_account_connect_ticket()["ticket"]
    app.CONNECT_TICKETS[expired]["expires_at"] = app.time.time() - 1
    issued = app.issue_account_connect_ticket()
    ticket = issued["ticket"]
    assert issued["expires_in"] == app.CONNECT_TICKET_TTL_S
    assert expired not in app.CONNECT_TICKETS
    multi = app.AccountRequest(cookies={"hatch_sess": "session-from-browser"}, batch="many accounts")
    request = app.AccountRequest(label="Studio test", cookies={"hatch_sess": "session-from-browser"})
    async def verified(_aid, _=True): return {"ok": True}
    with patch.object(app, "test_account", verified):
        try:
            asyncio.run(app.add_account_with_connect_ticket(multi, ticket))
        except app.HTTPException as exc:
            assert exc.status_code == 400
        else:
            raise AssertionError("one-account ticket accepted a batch")
        imported = asyncio.run(app.add_account_with_connect_ticket(request, ticket))
        try:
            asyncio.run(app.add_account_with_connect_ticket(request, ticket))
        except app.HTTPException as exc:
            assert exc.status_code == 401
        else:
            raise AssertionError("connect ticket was reusable")
    account = imported["added"][0]
    try:
        assert account["label"] == "Studio test"
        assert imported["essential_missing"] == []
        assert imported["session_verified"] is True
    finally:
        app.store.delete_account(account["id"])


def test_relogin_ticket_replaces_existing_session_without_adding_account():
    account = app.store.add_account({"hatch_sess": "old-session"}, "Existing")
    cooldown_until = int(app.time.time()) + 3600
    app.store.update_account(account["id"], espera_ate=cooldown_until,
                             espera_motivo="test cooldown")
    ticket = app.issue_account_relogin_ticket(account["id"])["ticket"]
    request = app.AccountRequest(cookies={"hatch_sess": "new-session"})
    async def verified(_aid, _=True): return {"ok": True}
    before = len(app.store.accounts)
    with patch.object(app, "test_account", verified):
        with app.ACCOUNT_POOL.cond:
            app.ACCOUNT_POOL.busy_accounts.add(account["id"])
        try:
            asyncio.run(app.add_account_with_connect_ticket(request, ticket))
        except app.HTTPException as exc:
            assert exc.status_code == 409
            assert ticket in app.CONNECT_TICKETS
        else:
            raise AssertionError("relogin changed a busy account")
        finally:
            with app.ACCOUNT_POOL.cond:
                app.ACCOUNT_POOL.busy_accounts.discard(account["id"])
        result = asyncio.run(app.add_account_with_connect_ticket(request, ticket))
    try:
        updated = app.store.get_account(account["id"])
        assert result["relogin"] is True
        assert result["session_verified"] is True
        assert result["added"][0]["id"] == account["id"]
        assert updated["cookies"]["hatch_sess"] == "new-session"
        assert updated["espera_ate"] == cooldown_until
        assert len(app.store.accounts) == before
    finally:
        app.store.delete_account(account["id"])
