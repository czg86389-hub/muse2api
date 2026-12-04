"""Factory integration contract: pinned account + idempotent async task admission."""
import asyncio
import hashlib
import os
import tempfile
from unittest.mock import patch

_TEST_HOME = tempfile.TemporaryDirectory(prefix="muse-system-video-")
os.environ["MUSE2API_HOME"] = _TEST_HOME.name
os.environ["MUSE2API_KEY"] = "test-only"

import app


async def _inline_to_thread(func, *args, **kwargs):
    return func(*args, **kwargs)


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
        for task_id in set(app.store.tasks) - set(original_tasks):
            app.store.delete_task(task_id)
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
        for task_id in set(app.store.tasks) - set(original_tasks):
            app.store.delete_task(task_id)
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
        found = app.find_video_by_idempotency("factory-lookup-key")
        assert found["id"] == created["id"]
        assert found["status"] == "queued"
        assert "video_request_key" not in found
        try:
            app.find_video_by_idempotency("missing-key")
        except app.HTTPException as exc:
            assert exc.status_code == 404
        else:
            raise AssertionError("missing idempotency key unexpectedly matched a task")
    finally:
        for task_id in set(app.store.tasks) - set(original_tasks):
            app.store.delete_task(task_id)
        app.store.delete_account(account["id"])


def test_restart_marks_inflight_video_failed_but_keeps_idempotency_reconciliation():
    raw_key = "factory-restart-reconcile-key"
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
        app.store.delete_task(task["id"])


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
        assert len(app.store.accounts) == before
    finally:
        app.store.delete_account(account["id"])
