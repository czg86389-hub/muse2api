"""Exercise fresh processes with a shared data directory. No server or real key."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile

root = Path(__file__).resolve().parents[1]
with tempfile.TemporaryDirectory() as d:
    home = Path(d)
    def run(code, envkey="", docker=True, ok=True):
        env = dict(os.environ, MUSE2API_HOME=d, MUSE2API_PROFILE_ROOT=d,
                   MUSE2API_DOCKER="1" if docker else "0", MUSE2API_KEY=envkey)
        p = subprocess.run([sys.executable, "-B", "-c",
                            "import app; from app import CFG; app._init_api_key()\n" + code],
                           cwd=root, env=env, text=True, capture_output=True)
        assert (p.returncode == 0) == ok, p.stderr[-450:]
        return p.stdout + p.stderr

    key = home / "data" / "muse2api.key"
    logs = run("assert CFG.api_key")
    first = key.read_text().strip()
    assert first and first not in logs
    if os.name != "nt":
        assert not key.stat().st_mode & 0o077
    run("from pathlib import Path\nassert CFG.api_key == Path(CFG.data_dir, 'muse2api.key').read_text().strip()")
    assert key.read_text().strip() == first
    run("""from unittest.mock import patch
old = CFG.api_key
with patch.object(app.os, 'replace', side_effect=OSError):
    try: app.rotate_apikey()
    except OSError: pass
    else: raise AssertionError('failed write reported success')
assert CFG.api_key == old
""")
    assert key.read_text().strip() == first
    logs = run("assert app.rotate_apikey()['api_key'] == CFG.api_key")
    rotated = key.read_text().strip()
    assert rotated and rotated != first and rotated not in logs
    run("""assert CFG.api_key == 'explicit-fixture'
try: app.rotate_apikey()
except app.HTTPException as exc: assert exc.status_code == 409
else: raise AssertionError('overrode deployment key')
""", envkey="explicit-fixture")
    assert key.read_text().strip() == rotated
    key.write_text("")
    run("", ok=False)
    key.unlink()
    (home / ".env").write_text("MUSE2API_KEY=legacy-fixture\n")
    run("assert CFG.api_key == 'legacy-fixture'")
    assert key.read_text().strip() == "legacy-fixture"
    run("assert CFG.api_key == 'legacy-fixture'; app.rotate_apikey()", docker=False)
    run("assert CFG.api_key.startswith('m2a_')", docker=False)
print("PASS: private key persistence, restart, rotation, write failure, explicit override and migration")
