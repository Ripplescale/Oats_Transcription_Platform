#!/bin/bash
# Run on a disposable native Mac runner, with no microphone or meeting access.
set -euo pipefail
image=$1
arch=$(uname -m)
stage=$(mktemp -d)
mkdir "$stage/volume"
hdiutil attach "$image" -readonly -nobrowse -mountpoint "$stage/volume"
ditto "$stage/volume/oats.app" "$stage/oats.app"
hdiutil detach "$stage/volume"

app="$stage/oats.app"
codesign --verify --deep --strict "$app"
plist="$app/Contents/Info.plist"
if [[ -n "${OATS_EXPECTED_MAC_VERSION:-}" ]]; then
  built=$(/usr/libexec/PlistBuddy -c "Print :CFBundleShortVersionString" "$plist")
  echo "Mounted Mac application version $built, expected $OATS_EXPECTED_MAC_VERSION"
  test "$built" = "$OATS_EXPECTED_MAC_VERSION"
fi
exe=$(/usr/libexec/PlistBuddy -c "Print :CFBundleExecutable" "$plist")
for key in NSMicrophoneUsageDescription NSAudioCaptureUsageDescription; do
  /usr/libexec/PlistBuddy -c "Print :$key" "$plist"
done
lipo "$app/Contents/MacOS/$exe" -verify_arch "$arch"
if [[ -n "${OATS_EXPECTED_MAC_VERSION:-}" ]]; then
  # Package the actual app from the mounted image. Tauri strips the top-level
  # oats.app directory when swapping the bundle. Exclude AppleDouble metadata.
  LC_ALL=C grep -aFq "${OATS_UPDATER_PUBLIC_KEY:?}" "$app/Contents/MacOS/$exe"
  archive="$(dirname "$image")/Oats-arm64.app.tar.gz"
  COPYFILE_DISABLE=1 tar -czf "$archive" -C "$stage" oats.app
  mkdir "$stage/update"
  tar -xzf "$archive" -C "$stage/update"
  codesign --verify --deep --strict "$stage/update/oats.app"
  diff -qr "$app" "$stage/update/oats.app"
  test -x "$stage/update/oats.app/Contents/MacOS/$exe"
  # Run the launch and speech checks on the restored copy as well as checking
  # its bytes against the app from the disk image.
  app="$stage/update/oats.app"
  echo "Verified the embedded updater key and the Apple silicon update archive."
fi
"$app/Contents/MacOS/ffmpeg" -version > "$stage/ffmpeg.txt"
head -n 1 "$stage/ffmpeg.txt"
mkdir "$stage/data"
export STTAPP_DATA_DIR="$stage/data"
if [[ "$arch" == arm64 && "${GITHUB_ACTIONS:-}" == true ]]; then
  # Exercise the actual launch path and ServiceManagement framework on the
  # disposable runner. A fresh install must never register itself or capture.
  python3 -I -B - "$app/Contents/MacOS/$exe" <<'PY'
import os, pathlib, subprocess, sys
root = pathlib.Path(os.environ["STTAPP_DATA_DIR"])
subprocess.run([sys.argv[1], "--warm-trelis"], check=True, timeout=15)
assert not list(root.iterdir()), "The disabled startup agent wrote to the app workspace"
print("The packaged Mac login helper exited without starting Oats when disabled.")
PY
fi
"$app/Contents/MacOS/$exe" >"$stage/launch.log" 2>&1 &
pid=$!
trap 'kill "$pid" 2>/dev/null || true' EXIT
for i in {1..20}; do
  sleep 1
  if ! kill -0 "$pid" 2>/dev/null; then
    tail -n 35 "$stage/launch.log"
    exit 1
  fi
done
ps -p "$pid" -o pid,rss,etime,comm
echo "The installed app stayed open for 20 seconds."

# Test the shipped installer, private interpreter and bundled speech code.
# An offline generated voice avoids recording a user's meeting or microphone.
payload="$app/Contents/Resources/mac-setup"
tar -xzf "$payload/python.tar.gz" -C "$stage"
root="$stage/Oats speech"
test -s "$payload/stt_lab/live-english/NOTICE.txt"
start=$SECONDS
"$stage/python/bin/python3" -I -B "$payload/stt_lab/tools/setup_macos.py" --data-root "$root" --english-only
quick=$(/usr/bin/plutil -extract python_executable raw -o - "$root/runtime.json")
test ! -e "$root/lab/models/trelis"
echo "English setup took $((SECONDS - start)) seconds"
du -sk "$root" "$stage/python"
"$quick" -I -B - "$root/runtime.json" <<'PY'
from pathlib import Path
import json
import importlib.util
import sys
config = json.loads(Path(sys.argv[1]).read_text())
assert config["preview_english_path"]
assert not config["models"]["nemotron"]["languages"] and "trelis" not in config["models"]
assert importlib.util.find_spec("torch") is None
assert importlib.util.find_spec("transformers") is None
PY
say -r 145 -o "$stage/mic.aiff" "The meeting starts at nine on Monday. Please bring the sales report and the new budget. We need to check the numbers."
say -r 159 -o "$stage/far.aiff" "We can deliver the first order on Friday. Please confirm the price and the shipping address. We will update the customer."
for part in mic far; do
  afconvert "$stage/$part.aiff" "$stage/$part.wav" -f WAVE -d LEI16@16000 -c 1
done
args=(--config "$root/runtime.json" --callhome "$app/Contents/Resources/resources/callhome/ls_eend_callhome_step.onnx" --microphone "$stage/mic.wav" --system "$stage/far.wav" --repeats 6 --require-live)
check_english_dictation() {
  "$1" -I -B scripts/qualify-english-dictation.py --config "$root/runtime.json" \
    --worker "$app/Contents/Resources/dictation_worker.py" --audio "$stage/mic.wav"
}
check_english_dictation "$quick"
echo "English-only call with the bundled model"
"$quick" -I -B scripts/qualify-live-call.py "${args[@]}"
"$quick" -I -B scripts/qualify-live-call.py "${args[@]}" --pace
# Upgrade the very same test root to full setup. Any existing job must
# keep its own runtime when this switches the default interpreter.
echo "Upgrading the call setup to full speech"
if [[ "$arch" == arm64 ]]; then
  "$stage/python/bin/python3" -I -B "$payload/stt_lab/tools/setup_macos.py" --data-root "$root" --multilingual
  bash scripts/check-mac-live-auto.sh "$root"
  kill -0 "$pid"
  # Check the full setup also serves Hinglish dictation via its packaged adapter.
  runtime=$(/usr/bin/plutil -extract python_executable raw -o - "$root/runtime.json")
  "$runtime" -I -B - "$app/Contents/Resources/dictation_worker.py" "$root/runtime.json" <<'PY'
import json, runpy, sys
from pathlib import Path
worker = runpy.run_path(sys.argv[1])
config = json.loads(Path(sys.argv[2]).read_bytes())
spec, runtime = worker["model_configuration"](config, "trelis", "hinglish")
assert runtime["backend"] == "mlx" and spec["decoding"]["mixed_code"]
ready, *_ = worker["warm_runtime"](config)
assert ready["status"] == "ok", ready
print("Hinglish dictation loaded on Apple silicon")
PY
else
  "$stage/python/bin/python3" -I -B "$payload/stt_lab/tools/setup_macos.py" --data-root "$root"
fi
say -r 140 -o "$stage/test.aiff" "The meeting starts at nine on Monday. Please bring the sales report and the new budget."
"$app/Contents/MacOS/ffmpeg" -loglevel error -i "$stage/test.aiff" -ar 16000 -ac 1 -af apad -t 10 -c:a pcm_s16le "$stage/test.wav"
python=$(/usr/bin/plutil -extract python_executable raw -o - "$root/runtime.json")
"$python" -I -B - "$root/runtime.json" "$stage/test.wav" <<'PY'
import json
import re
import resource
import sys
import time
from pathlib import Path

config = json.loads(Path(sys.argv[1]).read_text())
sys.path.insert(0, str(Path(config["worker_script"]).resolve().parent))
from sttbench.local_worker import disable_network, job_model
from sttbench.runtime import transcribe

disable_network()
spec, runtime = job_model(config, {"profile": "trelis-20", "language_mode": "english"})
expected = {"meeting", "monday", "sales", "report", "budget"}
for iteration in range(2):
    start = time.perf_counter()
    result = transcribe(spec, Path(sys.argv[2]), {**runtime, "reuse_model": True})
    elapsed = time.perf_counter() - start
    if result["status"] != "ok":
        raise RuntimeError(result.get("error", "Decode failed"))
    words = expected.intersection(re.findall(r"[a-z]+", result["text"].lower()))
    print("Speech probe", json.dumps({
        "pass": iteration + 1, "device": runtime["device"],
        "seconds": round(elapsed, 2), "audio_seconds": result.get("audio_seconds"),
        "peak_mib": round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 2**20, 1),
        "keywords": sorted(words), "text": result["text"][:160],
    }), flush=True)
    if len(words) < 3:
        raise RuntimeError("Expected at least three keywords from the generated sentence")
PY

# Exercise a full cold start and a paced two-channel call with the private
# interpreter, staged worker, 48 kHz recorder input and actual local weights.
test -x "$quick"
test "$python" != "$quick"
check_english_dictation "$python"
echo "English call after full setup"
"$python" -I -B scripts/qualify-live-call.py "${args[@]}"
"$python" -I -B scripts/qualify-live-call.py "${args[@]}" --pace
# Smoke-test the pinned native Nemotron loader for older streaming jobs.
# The generated voices speak English, so this exercises automatic language
# selection and two streams without making claims about Hindi accuracy.
echo "Multilingual model with two English inputs"
"$python" -I -B scripts/qualify-live-call.py --config "$root/runtime.json" --mode hinglish \
  --callhome "$app/Contents/Resources/resources/callhome/ls_eend_callhome_step.onnx" \
  --microphone "$stage/mic.wav" --system "$stage/far.wav" --repeats 3
