"""Auth separation, opt-in self update and local-only defaults."""
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
HOME = tempfile.TemporaryDirectory(prefix="muse-security-")
os.environ.update(MUSE2API_HOME=HOME.name, MUSE2API_PROFILE_ROOT=HOME.name, MUSE2API_KEY="api-test")
os.environ.pop("MUSE2API_ADMIN_KEY", None)
os.environ.pop("MUSE2API_HOST", None)
os.environ.pop("MUSE2API_ALLOW_SELF_UPDATE", None)

from fastapi.testclient import TestClient  # noqa: E402
import app  # noqa: E402

app._init_admin_key()
client = TestClient(app.app)
admin = app.CFG.admin_key


def code(method, path, key=None):
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    return client.request(method, path, headers=headers).status_code


assert app.CFG.host == "127.0.0.1"
assert admin.startswith("m2a_admin_") and admin != "api-test"
assert Path(app.CFG.data_dir, "admin.key").read_text().strip() == admin

for bad in (None, "LLM_x", "wrong"):
    assert code("GET", "/v1/models", bad) == 401
assert code("GET", "/v1/models", "api-test") == 200
assert code("GET", "/v1/models", admin) == 200

# every data-bearing /admin route rejects the API key
public = {"/admin", "/admin/cookie-helper", "/admin/extension", "/admin/extension/files"}
checked = 0
for route in app.app.routes:
    path = getattr(route, "path", "")
    if path.startswith("/admin") and path not in public:
        for method in route.methods - {"HEAD", "OPTIONS"}:
            url = path.replace("{aid}", "x").replace("{tid}", "x").replace("{name}", "x")
            assert code(method, url, "api-test") == 401, (method, path)
            checked += 1
assert checked >= 28, checked

assert code("POST", "/admin/update/upgrade", admin) == 403
assert code("POST", "/admin/repo/pull", admin) == 403
assert code("POST", "/admin/repo/push", admin) == 404
print(f"PASS: security hardening ({checked} admin routes)")
