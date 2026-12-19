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
