#!/bin/bash
# Exercise the installed speech runtime using public audio only, on a disposable CI Mac.
set -euo pipefail
test "$(uname -m)" = arm64
test "${GITHUB_ACTIONS:-}" = true
root=$1
runtime=$(/usr/bin/plutil -extract python_executable raw -o - "$root/runtime.json")
source_url=https://huggingface.co/surogate/ambernet-langid/resolve/3b7b3fbfcc51753745f1d9abd107c9530c391d5b
for file in ambernet.onnx config.json; do
  curl --fail --location --retry 3 --proto '=https' "$source_url/$file" -o "$root/$file"
done
# The desktop supplies these paths in a job snapshot. This fixture has
# its own temporary data root. recording_language checks both hashes.
"$runtime" -I -B - "$root" <<'PY'
import json, sys
from pathlib import Path
root = Path(sys.argv[1]).resolve()
path = root / 'runtime.json'
cfg = json.loads(path.read_bytes())
assert cfg['models']['trelis']['backend'] == 'mlx'
assert cfg['models']['trelis']['mac_live_ready']
assert 'ta' in cfg['models']['indicconformer']['languages']
assert 'es' in cfg['models']['nemotron']['languages']
cfg['language_detection'] = dict(python_executable=cfg['python_executable'],
                                 model_path=str(root/'ambernet.onnx'), labels_path=str(root/'config.json'))
path.write_text(json.dumps(cfg))
PY
"$runtime" -I -B scripts/trelis_native/prepare.py live-auto
sysctl -n machdep.cpu.brand_string
"$runtime" -I -B scripts/trelis_native/verify_live_auto.py "$root"
