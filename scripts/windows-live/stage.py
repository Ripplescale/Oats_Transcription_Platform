"""Stage one isolated Windows test ZIP, including the correct speech variant."""
import ast
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

revision = os.environ["GITHUB_SHA"]
portable = os.environ["OATS_WINDOWS_VARIANT"] == "english"
exe = "Oats English Preview.exe" if portable else "Oats Live Preview.exe"
dest = Path("windows-preview")
dest.mkdir()
native = Path("frontend/src-tauri")
binaries = native / "binaries"
target = Path(os.environ["CARGO_TARGET_DIR"]) / "x86_64-pc-windows-msvc/release"
shutil.copyfile(target / "xx.exe", dest / exe)
shutil.copyfile(binaries / "ffmpeg-x86_64-pc-windows-msvc.exe", dest / "ffmpeg.exe")
for name in ("onnxruntime.dll", "onnxruntime_providers_shared.dll", "onnxruntime-LICENSE.txt"):
    shutil.copyfile(binaries / "onnxruntime" / name, dest / name)
for dll in (binaries / "msvc-runtime").glob("*.dll"):
    shutil.copyfile(dll, dest / dll.name)
shutil.copytree(native / "resources/callhome", dest / "resources/callhome")
shutil.copytree(native / "templates", dest / "templates")
shutil.copyfile("LICENSE.md", dest / "LICENSE.md")
for relative in (exe, "ffmpeg.exe", "onnxruntime.dll", "vcruntime140.dll",
                 "msvcp140.dll", "resources/callhome/ls_eend_callhome_step.onnx", "templates/daily_standup.json"):
    assert (dest / relative).stat().st_size > 0, relative
subprocess.run([str((dest / "ffmpeg.exe").resolve()), "-version"], check=True)

if portable:
    runtime = Path(os.environ["RUNNER_TEMP"]) / "english-runtime.zip"
    with runtime.open("rb") as source_file:
        assert hashlib.file_digest(source_file, "sha256").hexdigest() == os.environ["OATS_PORTABLE_DIGEST"]
    shutil.copyfile(runtime, dest / runtime.name)
    (dest / "README.txt").write_text(f"""Oats English Preview for Windows x64

1. Extract the entire ZIP into a new, local folder outside cloud storage.
2. Leave english-runtime.zip beside Oats English Preview.exe. Open the EXE.
   First launch verifies and sets up the speech files. Keep the folder together.
3. Get consent to record. Open a note and select a microphone. Start recording
   and open Transcript. Both tracks transcribe in English as you speak.
4. Stop, then reopen the note to check playback and the saved transcript.

This unsigned preview needs Windows x64 and Microsoft Edge WebView2.
It works offline and needs no other Oats installation or system Python.
If security policy blocks it, keep protections enabled and consult your administrator.
Use it only for English calls. There is no dictation shortcut, updater,
automatic language selection or additional transcript generation.
Remote speaker numbers are estimates. Review names, amounts and decisions.

Your test workspace and private speech libraries are under
%LOCALAPPDATA%\\OatsEnglishPreview\\{revision[:12]}
Keep that folder if you want to keep its notes and recordings.

The private CPython 3.12 distribution comes from Astral python-build-standalone.
The English Zipformer model comes from the k2-fsa sherpa-onnx distribution.
See the license and notice files inside english-runtime.zip.
""", encoding="utf-8")
else:
    source = Path("stt_lab")
    lab = dest / "runtime" / revision[:12] / "stt_lab"
    (lab / "tools").mkdir(parents=True)
    shutil.copyfile(source / "models.json", lab / "models.json")
    # Follow local setup imports so a new language helper travels with
    # its caller. Leave unrelated installers and developer tools behind.
    tools = {p.stem: p for p in (source / "tools").glob("*.py")}
    pending = {"setup_windows_live"}
    copied = set()
    while pending:
        module = pending.pop()
        copied.add(module)
        path = tools[module]
        shutil.copyfile(path, lab / "tools" / path.name)
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8-sig"))):
            if isinstance(node, ast.Import):
                imports = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                imports = [node.module or ""]
            else:
                continue
            pending.update(name for name in imports if name in tools and name not in copied)
    for script in (source / "sttbench").rglob("*.py"):
        out = lab / script.relative_to(source)
        out.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(script, out)
    assert (lab / "sttbench/live_stream.py").is_file()
    subprocess.run([sys.executable, "-I", "-B", "scripts/stage-live-english.py",
                    str(lab / "live-english")], check=True)
    sys.dont_write_bytecode = True
    sys.path.insert(0, str((lab / "tools").resolve()))
    from setup_windows_live import SPEAKER_WHEELS
    with tempfile.TemporaryDirectory() as scratch:
        lock = Path(scratch) / "speakers.txt"
        lock.write_text("".join(
            "==".join(wheel.split("-")[:2]) + " --hash=sha256:" + digest + "\n"
            for wheel, digest in SPEAKER_WHEELS.items()), encoding="ascii")
        subprocess.run([sys.executable, "-I", "-B", "-m", "pip", "download",
                        "--require-hashes", "--only-binary=:all:", "--no-deps",
                        "--dest", str(lab / "speaker-wheels"), "-r", str(lock)], check=True)
        assert {p.name for p in (lab / "speaker-wheels").iterdir()} == set(SPEAKER_WHEELS)
        # The test tree contains only the staged modules plus fixtures.
        staged = Path(scratch) / "stt_lab"
        shutil.copytree(lab, staged)
        (staged / "tests").mkdir()
        test = staged / "tests/test_windows_live_setup.py"
        shutil.copyfile(source / "tests" / test.name, test)
        subprocess.run([sys.executable, "-I", "-B", test, "-v"], cwd=scratch, check=True)

    (dest / "README.txt").write_text(f"""Oats Live Preview for Windows x64

This unsigned test build needs Oats already set up on this PC with
its Nemotron speech pack. You can use it offline without logging in.

1. Extract the whole ZIP to a new local folder.
2. Open Oats Live Preview.exe. The first launch checks the speech files.
3. With permission from everyone on the call, start a recording.
   Select English for low-latency calls. Check both sides of the transcript.
   Hindi and Hinglish use the multilingual model and can be slower.
4. Stop the recording and wait for the last words to appear.

Live English uses the bundled Apache-licensed Zipformer model.
Local speaker estimates use the bundled CPU runtime. Speaker numbers
can change or be wrong. Review labels before relying on them.
The preview reuses your installed multilingual speech files and Python interpreter.
It keeps separate notes and recordings on this PC in
%LOCALAPPDATA%\\OatsLivePreview\\{revision[:12]}
Keep that folder if you want to keep your test recordings.
Dictation shortcuts and automatic updates are disabled in this preview.

If Windows blocks this test build, leave your protections on and ask
your administrator for help. This ZIP contains no installer.
""", encoding="utf-8")

(dest / "SOURCE-COMMIT.txt").write_text(revision + "\n", encoding="utf-8")
lines = []
for path in sorted(p for p in dest.rglob("*") if p.is_file()):
    assert path.name not in {"runtime.json", "sttapp-local-install.json", "data-location.json"}
    assert path.suffix.lower() not in {".ps1", ".sqlite", ".pdb", ".key", ".pem", ".pfx", ".nsi", ".msi"}
    with path.open("rb") as f:
        digest = hashlib.file_digest(f, "sha256").hexdigest()
    lines.append(f"{digest}  {path.relative_to(dest).as_posix()}\n")
(dest / "SHA256SUMS.txt").write_text("".join(lines), encoding="utf-8")
