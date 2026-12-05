"""Startup must never expose an automatically generated API key in logs."""
import asyncio
import os
import secrets
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

ROOT = Path(__file__).resolve().parents[1]
os.environ.setdefault("MUSE2API_KEY", "test-only")
sys.path.insert(0, str(ROOT))

import app


def test_generated_initial_key_is_not_logged():
    class FakeStore:
        tasks = {}

        @staticmethod
        def list_tasks(_limit):
            return []

    original_cfg, original_store = app.CFG, app.store
    app.CFG = SimpleNamespace(api_key="")
    app.store = FakeStore()
    secret = "m2a_known-test-only-secret"
    try:
        with patch.object(secrets, "token_hex", return_value="known-test-only-secret"), \
             patch.object(app, "_seed_overload_from_tasks", return_value=False), \
             patch.object(app, "_persist_env") as persist, \
             patch.object(app, "_keepalive_loop", new=lambda: _noop()), \
             patch.object(app.asyncio, "create_task", side_effect=lambda coroutine: coroutine.close()), \
             patch.object(app.log, "info") as info:
            asyncio.run(app._startup())

        persist.assert_called_once_with("MUSE2API_KEY", secret)
        assert app.CFG.api_key == secret
        assert secret not in " ".join(str(call) for call in info.call_args_list)
    finally:
        app.CFG, app.store = original_cfg, original_store


async def _noop():
    pass


def test_concurrent_env_updates_keep_both_values(tmp_path):
    original_cfg = app.CFG
    app.CFG = SimpleNamespace(base_dir=str(tmp_path))
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [
                pool.submit(app._persist_env, "MUSE2API_KEY", "fixture-key"),
                pool.submit(app._persist_env, "GITHUB_TOKEN", "fixture-token"),
            ]
            for future in futures:
                future.result()

        contents = (tmp_path / ".env").read_text(encoding="utf-8")
        assert "MUSE2API_KEY=fixture-key" in contents
        assert "GITHUB_TOKEN=fixture-token" in contents
        assert not list(tmp_path.glob(".env.*.tmp"))
    finally:
        app.CFG = original_cfg


def test_env_read_error_does_not_replace_existing_file(tmp_path):
    original_cfg = app.CFG
    app.CFG = SimpleNamespace(base_dir=str(tmp_path))
    env_path = tmp_path / ".env"
    env_path.write_text("EXISTING_SETTING=preserve-me\n", encoding="utf-8")
    try:
        with patch("builtins.open", side_effect=PermissionError("fixture access denied")):
            with pytest.raises(PermissionError):
                app._persist_env("MUSE2API_KEY", "fixture-key")

        assert env_path.read_text(encoding="utf-8") == "EXISTING_SETTING=preserve-me\n"
    finally:
        app.CFG = original_cfg
