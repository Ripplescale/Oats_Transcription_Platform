from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import time

if os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted":
    raise RuntimeError("This smoke test requires a disposable GitHub runner")
if not any(next(Path(os.environ[key]).glob("Microsoft/EdgeWebView/Application/*/msedgewebview2.exe"), None)
           for key in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA")):
    print("::warning::WebView2 is missing on this runner. Only packaging and setup tests ran.")
    raise SystemExit(0)

# Never install Oats or download a speech pack for this smoke test.
# The synthetic setup tests above cover the first-run provisioning.
revision = os.environ["GITHUB_SHA"]
preview = Path(os.environ["LOCALAPPDATA"]) / "OatsLivePreview" / revision[:12]
preview.mkdir(parents=True, exist_ok=False)
(preview / "preview-version").write_text(revision, encoding="utf-8")
config = {"version": 1, "models": {}, "network_inference": False}
(preview / "runtime.json").write_text(json.dumps(config), encoding="utf-8")
database = preview / "meeting_minutes.sqlite"
with closing(sqlite3.connect(database)) as db:
    db.execute("VACUUM")

app = Path("windows-preview/Oats Live Preview.exe").resolve()
trap = Path(os.environ["RUNNER_TEMP"]) / "must-remain-empty"
assert not trap.exists()
environment = {**os.environ, "STTAPP_DATA_DIR": str(trap)}
started = time.monotonic()
process = subprocess.Popen([str(app)], cwd=app.parent, env=environment)
try:
    while time.monotonic() - started < 75:
        if process.poll() is not None:
            raise RuntimeError(f"Preview closed during startup with exit code {process.returncode}")
        if trap.exists():
            raise RuntimeError("The preview followed an inherited data directory")
        try:
            with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
                rows = db.execute("SELECT success FROM _sqlx_migrations").fetchall()
            if rows and all(row[0] for row in rows) and time.monotonic() - started >= 15:
                print(f"Preview opened and applied {len(rows)} migrations to its own database.")
                break
        except sqlite3.OperationalError:
            pass
        time.sleep(1)
    else:
        raise RuntimeError("The preview never initialized its own database")
finally:
    if process.poll() is None:
        process.terminate()
        process.wait(timeout=15)
