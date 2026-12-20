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
exe=$(/usr/libexec/PlistBuddy -c "Print :CFBundleExecutable" "$plist")
for key in NSMicrophoneUsageDescription NSAudioCaptureUsageDescription; do
  /usr/libexec/PlistBuddy -c "Print :$key" "$plist"
done
lipo "$app/Contents/MacOS/$exe" -verify_arch "$arch"
"$app/Contents/MacOS/ffmpeg" -version > "$stage/ffmpeg.txt"
head -n 1 "$stage/ffmpeg.txt"
mkdir "$stage/data"
export STTAPP_DATA_DIR="$stage/data"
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
# Check pre-recorded public speech on both tracks without opening a microphone.
payload="$app/Contents/Resources/mac-setup"
tar -xzf "$payload/python.tar.gz" -C "$stage"
root="$stage/Oats speech"
test ! -e "$payload/stt_lab/live-english"
"$stage/python/bin/python3" -I -B "$payload/stt_lab/tools/setup_macos.py" --data-root "$root"
runtime=$(/usr/bin/plutil -extract python_executable raw -o - "$root/runtime.json")
# Install fixture tools separately. They never enter the packaged interpreter.
"$stage/python/bin/python3" -I -B -m venv "$stage/fixtures"
"$stage/fixtures/bin/python" -m pip install --only-binary=:all: numpy==1.26.4 imageio-ffmpeg==0.8.2
"$stage/fixtures/bin/python" -I -B scripts/trelis_native/prepare.py fixtures
kill -0 "$pid"
"$runtime" -I -B scripts/trelis_native/verify_installed.py "$root" "$pid"
kill -0 "$pid"
ps -p "$pid" -o pid,rss,etime,comm
