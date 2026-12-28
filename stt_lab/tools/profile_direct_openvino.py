"""Measure a Windows direct Trelis process with generated audio, without capture.

Run with the installed Oats Python and --config pointing to its runtime.json.
For before/after runs use --lab-root to select a trusted stt_lab checkout.
Compare fresh processes with matching model cache hits. The Windows working
set is sampled at inference boundaries. It includes mapped pages and excludes
other app processes. This test says nothing about speech quality.
"""
import argparse
import ctypes
from ctypes import wintypes
import hashlib
import json
from pathlib import Path
import sys
import time
import tracemalloc


class _ProcessMemoryCountersEx(ctypes.Structure):
    _fields_ = [('cb', wintypes.DWORD), ('faults', wintypes.DWORD)] + [
        (name, ctypes.c_size_t) for name in (
            'peak_working_set', 'working_set', 'peak_paged', 'paged', 'peak_nonpaged',
            'nonpaged', 'commit', 'peak_commit', 'private_commit',
        )
    ]


def memory():
    counters = _ProcessMemoryCountersEx()
    process = ctypes.c_void_p(-1)  # Windows current-process pseudo handle.
    if not ctypes.windll.psapi.GetProcessMemoryInfo(process, ctypes.byref(counters), ctypes.sizeof(counters)):
        raise ctypes.WinError()
    return {field + '_mib': round(getattr(counters, field) / 2**20, 1)
            for field in ('working_set', 'private_commit', 'peak_working_set', 'peak_commit')}


def profile(config_path):
    from sttbench.local_worker import disable_network, job_model
    from sttbench.manifest import read_json
    from sttbench.runtime import api, direct_openvino as direct, direct_openvino_assets as pins

    disable_network()
    spec, options = job_model(read_json(config_path), {'profile': 'trelis-auto', 'language_mode': 'hinglish'})
    if options.get('artifact_path'):
        spec['artifact_path'] = options['artifact_path']
    if (options.get('backend') != 'openvino' or not pins.supports_model(spec)
            or not pins.recognizes_export(spec, options)):
        raise ValueError('A supported, authenticated Trelis OpenVINO setup is required.')
    decoding, device, properties = api._openvino_settings(spec, options)
    _, conversion, _, _ = pins.verify(spec, options, lambda: None)
    timing = {}
    model = direct.load(spec['artifact_path'], conversion, device, properties, timing, lambda: None)
    report = {'loaded': memory(), 'cache_hits': model.disk_cache_hits, 'packages': model.packages,
              'devices': {name: api._compiled_execution_devices(graph, name, device)
                          for name, graph in model.models.items()},
              'windows': []}
    _, prefix = direct.decoder_prompt(model, decoding)
    np = model.np
    raw = np.rint(np.sin(np.arange(160000) * 0.1) * 16000).astype('<i2').tobytes()
    for _ in range(3):
        peak = 0

        def observe():
            nonlocal peak
            peak = max(peak, memory()['working_set_mib'])

        started = time.perf_counter()
        tokens, _ = direct.generate(model, raw, prefix, 24, observe)
        report['windows'].append({
            'audio_seconds': 10, 'token_limit': 24, 'seconds': round(time.perf_counter() - started, 3),
            'token_count': len(tokens), 'token_sha256': hashlib.sha256(json.dumps(tokens).encode()).hexdigest(),
            'sampled_peak_working_set_mib': peak, 'after_window': memory(),
        })

    # Trace Python/NumPy allocations separately to avoid perturbing inference.
    tracemalloc.start()
    try:
        features = direct._features(model, raw)
        report['feature_peak_mib'] = round(tracemalloc.get_traced_memory()[1] / 2**20, 3)
    finally:
        tracemalloc.stop()
    report['feature_sha256'] = hashlib.sha256(features.tobytes()).hexdigest()
    return report


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', required=True, type=Path)
    parser.add_argument('--lab-root', type=Path, default=Path(__file__).resolve().parents[1])
    args = parser.parse_args()
    if sys.platform != 'win32':
        parser.error('These process memory counters require Windows.')
    sys.path.insert(0, str(args.lab_root.resolve(strict=True)))
    print(json.dumps(profile(args.config), indent=2))
