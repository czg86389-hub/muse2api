"""Regression tests for Muse 8 MiB image inline-budget pre-compression and fast-fail alert detection."""
import base64
import hashlib
import importlib.util
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from engine import (
    MUSE_IMAGE_INLINE_BUDGET_BYTES,
    MuseAttachmentRejectedError,
    MuseEngine,
    _allocate_inline_budgets,
)


def make_noisy_image(path: Path, size: str = "2400x2400") -> bytes:
    """Create a large incompressible noisy image via ffmpeg."""
    proc = subprocess.run(
        ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
         "-f", "lavfi", "-i", f"nullsrc=s={size},geq=random(1)*255:128:128",
         "-frames:v", "1", str(path)],
        capture_output=True, text=True, timeout=30, check=True,
    )
    assert proc.returncode == 0
    return path.read_bytes()


# 1. Budget allocator unit checks
assert _allocate_inline_budgets([100, 200, 300], 1000) == [100, 200, 300]
assert _allocate_inline_budgets([100, 500, 500], 700) == [100, 300, 300]
assert _allocate_inline_budgets([900, 800, 700, 600], 800) == [200, 200, 200, 200]
print("PASS: fair-share inline budget allocator")

# 2. Pre-compression for oversized PNG + WEBP batch
with tempfile.TemporaryDirectory() as home:
    engine = MuseEngine(SimpleNamespace(profile_dir=home, media_dir=home))
    if shutil.which("ffmpeg"):
        png_bytes = make_noisy_image(Path(home) / "big.png", "2200x2200")
        webp_bytes = make_noisy_image(Path(home) / "big.webp", "2200x2200")
        assert len(png_bytes) > 2 * 1024 * 1024, len(png_bytes)
        # Force a tight budget (2 MiB total -> 1 MiB each) so both PNG and WEBP must compress.
        with patch("engine.MUSE_IMAGE_INLINE_BUDGET_BYTES", 2 * 1024 * 1024):
            # Test directly through _fit_images_to_inline_budget with forced budget override
            orig_max = engine._fit_images_to_inline_budget
            files = [(1, png_bytes, "image/png"), (2, webp_bytes, "image/webp")]
            fitted, extra_hashes = orig_max(files, home)
        # Note: total_budget in _fit_images_to_inline_budget has a 4 MiB floor, so verify with 4 large images
        files4 = [
            (1, png_bytes, "image/png"),
            (2, png_bytes, "image/png"),
            (3, png_bytes, "image/png"),
            (4, webp_bytes, "image/webp"),
        ]
        total_orig = sum(len(d) for _, d, _ in files4)
        assert total_orig > MUSE_IMAGE_INLINE_BUDGET_BYTES, total_orig
        fitted4, extra_hashes4 = engine._fit_images_to_inline_budget(files4, home)
        total_fitted = sum(len(d) for _, d, _ in fitted4)
        assert total_fitted <= MUSE_IMAGE_INLINE_BUDGET_BYTES, (total_fitted, MUSE_IMAGE_INLINE_BUDGET_BYTES)
        assert all(m == "image/jpeg" for _, _, m in fitted4), [m for _, _, m in fitted4]
        assert hashlib.sha256(png_bytes).hexdigest() in extra_hashes4
        assert hashlib.sha256(webp_bytes).hexdigest() in extra_hashes4
        print(f"PASS: oversized PNG+WEBP pre-compressed {total_orig/1048576:.2f} MiB -> {total_fitted/1048576:.2f} MiB")

    # 3. Fast-fail on composer alert (no 60s wait)
    engine._clear_attachments = lambda: None
    engine._set_input_files = lambda paths, deadline, stop_event: None
    clock = [0.0]

    def fake_monotonic():
        return clock[0]

    def fake_sleep(sec):
        clock[0] += sec

    def fake_js(script):
        if "remove\\s*attachment" in script:
            return 0
        return "This image is too large to attach. Try a smaller copy."

    engine.page = SimpleNamespace(js=fake_js)
    valid = "data:image/png;base64," + base64.b64encode(b"tiny").decode()
    before = set(Path(home).iterdir())
    with patch("engine.time.monotonic", fake_monotonic), patch("engine.time.sleep", fake_sleep):
        try:
            engine._attach_images([valid])
        except MuseAttachmentRejectedError as exc:
            assert "too large to attach" in str(exc)
            assert clock[0] < 5.0, f"expected fast-fail, took {clock[0]}s"
        else:
            raise AssertionError("expected MuseAttachmentRejectedError")
    assert set(Path(home).iterdir()) == before, "temp upload dir was not cleaned up"
    print(f"PASS: composer alert fast-fails in {clock[0]:.1f}s with cleanup")

# 4. app.py must NOT rotate to a second account on MuseAttachmentRejectedError
with tempfile.TemporaryDirectory() as home:
    os.environ.update(MUSE2API_HOME=home, MUSE2API_PROFILE_ROOT=home, MUSE2API_KEY="test-only")
    spec = importlib.util.spec_from_file_location("muse_attach_reject_app", ROOT / "app.py")
    app = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = app
    spec.loader.exec_module(app)

    calls = []
    acc1 = {"id": "acc1", "email": "a1@test", "enabled": True, "ok": True, "cookies": {"hatch_sess": "x"}}
    acc2 = {"id": "acc2", "email": "a2@test", "enabled": True, "ok": True, "cookies": {"hatch_sess": "y"}}
    pool = [acc1, acc2]

    def fake_acquire(**kwargs):
        excluded = kwargs.get("extra_exclude") or set()
        return next(a for a in pool if a["id"] not in excluded)

    def fake_generate(*args, **kwargs):
        calls.append(kwargs.get("account_id"))
        raise app.MuseAttachmentRejectedError("参考素材被 Muse 拒绝（0/1）: This image is too large to attach.")

    with patch.object(app.ACCOUNT_POOL, "acquire", side_effect=fake_acquire), \
         patch.object(app.ACCOUNT_POOL, "release", lambda *a, **k: None), \
         patch.object(app, "_bind_account_proxy", lambda *a, **k: None), \
         patch.object(app, "_clear_account_proxy", lambda *a, **k: None), \
         patch.object(app, "_renew_and_persist", lambda *a, **k: None), \
         patch.object(app.engine, "start", lambda: None), \
         patch.object(app.engine, "generate", side_effect=fake_generate), \
         patch.object(app.engine, "reset_thread", lambda: None), \
         patch.object(app.engine, "close_current_page", lambda: None), \
         patch.object(app.store, "mark", lambda *a, **k: None):
        try:
            app._run_generation_locked("test", "video", 120)
        except app.MuseAttachmentRejectedError:
            pass
        else:
            raise AssertionError("expected MuseAttachmentRejectedError to propagate")
    assert calls == ["acc1"], f"should not retry on second account, got {calls}"
    print("PASS: app.py stops immediately without account rotation on MuseAttachmentRejectedError")
