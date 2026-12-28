#!/bin/bash
# Run on a native Mac before tauri build. Never package a developer's data root.
set -euo pipefail
cd "$(dirname "$0")/.."
test "$(uname -s)" = Darwin
dest="$PWD/frontend/src-tauri/binaries/mac-setup"
case "$(uname -m)" in
  arm64) arch=aarch64; sha=8f49cf65aeaf5f9e412ba809c8fd298bdd062e51995dcbe68fc566d70495ead4 ;;
  x86_64) arch=x86_64; sha=b97d29d167d50b9e266b853edfcf8a2ff7923fb063cdf72c7e8f62e4ea9fc2f6 ;;
  *) echo "Unsupported Mac architecture" >&2; exit 1 ;;
esac
url="https://github.com/astral-sh/python-build-standalone/releases/download/20261215/cpython-3.12.16%2B20261215-$arch-apple-darwin-install_only.tar.gz"
if [[ "${1:-}" != --check ]]; then
  mkdir -p "$dest/stt_lab/tools" "$dest/stt_lab/sttbench/runtime"
  curl --fail --location --proto '=https' --retry 3 "$url" -o "$dest/python.tar.gz"
  echo "$sha  $dest/python.tar.gz" | shasum -a 256 -c -
  cp stt_lab/models.json "$dest/stt_lab/"
  cp stt_lab/sttbench/*.py "$dest/stt_lab/sttbench/"
  cp stt_lab/sttbench/runtime/*.py "$dest/stt_lab/sttbench/runtime/"
  for file in setup_macos.py macos-py312.lock.txt model_assets.py install_local_worker.py provision_local_asr.py; do
    cp "stt_lab/tools/$file" "$dest/stt_lab/tools/"
  done
  if [[ "$arch" == aarch64 ]]; then
    # Reuse the tested Metal environment plus the same two multilingual
    # wheels as Intel. The installer checks all hashes and runs pip check.
    {
      cat scripts/trelis_native/macos-py312.lock.txt
      printf '\n'
      grep '^sherpa-onnx' stt_lab/tools/macos-py312.lock.txt
    } > "$dest/stt_lab/tools/macos-py312.lock.txt"
  fi
  exit 0
fi
# Validate the exact payload, including wheel availability for this architecture.
probe=$(mktemp -d)
tar -xzf "$dest/python.tar.gz" -C "$probe"
"$probe/python/bin/python3" -I -B "$dest/stt_lab/tools/setup_macos.py" --data-root "$probe/test data" --check-dependencies
