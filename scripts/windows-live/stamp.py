"""Stamp only the Windows runner's disposable checkout. Never run on an installation."""
import json
import os
from pathlib import Path
import re
import shutil

revision = os.environ["GITHUB_SHA"]
assert re.fullmatch(r"[0-9a-f]{40}", revision)
if os.environ.get("GITHUB_ACTIONS") != "true" or os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted":
    raise SystemExit("The preview build requires a disposable runner")
variant = os.environ["OATS_WINDOWS_VARIANT"]
assert variant in {"english", "installed"}
portable = variant == "english"
native = Path("frontend/src-tauri")
src = native / "src"
config = native / "tauri.conf.json"
settings = json.loads(config.read_text(encoding="utf-8"))
settings["identifier"] = ("com.sttapp.englishpreview.v" if portable else "com.sttapp.livepreview.v") + revision[:12]
settings["productName"] = "Oats English Preview" if portable else "Oats Live Preview"
settings["app"]["windows"][0]["title"] = settings["productName"]
settings["bundle"]["createUpdaterArtifacts"] = False
assert not settings["plugins"]["updater"]["pubkey"]
config.write_text(json.dumps(settings), encoding="utf-8")
windows = native / "tauri.windows.conf.json"
options = json.loads(windows.read_text(encoding="utf-8"))
options["bundle"]["resources"] = {
    "resources/callhome": "resources/callhome", "templates": "templates",
    "binaries/onnxruntime": ".", "binaries/msvc-runtime": ".",
}
windows.write_text(json.dumps(options), encoding="utf-8")
assert "sttbench/live_stream.py" in (src / "bundled_asr_runtime.rs").read_text(encoding="utf-8")
assert "streaming_language_modes" in (src / "local_transcription/profiles.rs").read_text(encoding="utf-8")

def replace_once(file, old, new):
    path = src / file
    contents = path.read_text(encoding="utf-8")
    if contents.count(old) != 1:
        raise ValueError(f"Review the preview startup changes for {file}")
    path.write_text(contents.replace(old, new), encoding="utf-8")

replace_once("main.rs", "fn main() {", """mod live_preview;
fn main() {
    if let Err(error) = live_preview::prepare() {
        live_preview::explain(&error);
        return;
    }""")
# Keep the command state while leaving global dictation shortcuts
# with the installed app. The preview only needs meeting ASR.
replace_once("dictation/mod.rs", "    app.manage(this.clone());",
             '    app.manage(this.clone());\n    if cfg!(windows) { return; }')
replace_once("dictation/mod.rs", 'available: cfg!(any(windows, target_os = "macos"))',
             'available: false')
replace_once("meeting_detection/mod.rs", "Err(e) => e.kind() == std::io::ErrorKind::NotFound,",
             "Err(_) => false,")

here = Path(__file__).resolve().parent
(src / "live_preview").mkdir()
shutil.copyfile(here / "preview.rs", src / "live_preview.rs")
shutil.copyfile(here / (variant + ".rs"), src / "live_preview/install.rs")
if portable:
    # Isolated Python ignores PYTHONPATH and does not add the script's
    # directory. Match install_local_worker.py for each immutable snapshot.
    wrapper = ("import runpy, sys\nfrom pathlib import Path\n"
               "sys.path.insert(0, str(Path(__file__).resolve().parent))\n"
               "runpy.run_module('sttbench.local_worker', run_name='__main__')\n")
    old = "import runpy\nrunpy.run_module('sttbench.local_worker', run_name='__main__')\n"
    replace_once("bundled_asr_runtime.rs", '("worker.py", b' + json.dumps(old) + ')',
                 '("worker.py", b' + json.dumps(wrapper) + ')')
    (Path(os.environ["RUNNER_TEMP"]) / "job-worker.py").write_bytes(wrapper.encode("utf-8"))
