"""Offline Windows INT8 experiment for the authenticated Oats Trelis GPU export.

Close other GPU workloads and use Oats' installed Python. First run
profile_direct_openvino.py --config PATH. Then run this script with the same
--config PATH, optionally adding --watch-pid PID for an idle Oats worker.
Redirect stdout to capture aggregate JSON. Expect several minutes. Use the
cached measurements for comparison. Weight compression can change words and
timing. A synthetic 10 s sine wave and a 24-token cap do not test accuracy.

The signed FP16 originals stay in place. One child at a time converts a graph
or runs the isolated decoder. The parent samples memory every 25 ms, including
during compilation, and stops the child if a limit is crossed. This is a
sampled guard, not an OS reservation. Scratch IR, tokenizer and cache files
are cleaned up on exit. If Windows keeps a file locked, check stderr. Nothing is activated or added to the app registry.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import ctypes
import hashlib
import json
import os
from pathlib import Path
import shutil
import site
import subprocess
import sys
import tempfile
import time
import uuid

LAB = Path(__file__).resolve().parents[1]
MIB = 2**20
GIB = 2**30


class _PhysicalMemory(ctypes.Structure):
    _fields_ = [('length', ctypes.c_uint32), ('load', ctypes.c_uint32)] + [
        (field, ctypes.c_uint64) for field in (
            'total', 'available', 'total_page', 'available_page', 'virtual', 'free_virtual', 'extended'
        )
    ]


def _available():
    status = _PhysicalMemory()
    status.length = ctypes.sizeof(status)
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
        raise ctypes.WinError()
    return status.available


def _stop_reason(available, peak, busy, timed_out):
    if available < 4 * GIB:
        return 'low_available_ram'
    if peak > 4352 * MIB:
        return 'process_memory_limit'
    if busy:
        return 'worker_active'
    if timed_out:
        return 'timeout'
    return None


@contextmanager
def _activity_monitor(pid):
    if pid is None:
        yield lambda: False
        return
    kernel = ctypes.windll.kernel32
    kernel.OpenProcess.restype = ctypes.c_void_p
    handle = ctypes.c_void_p(kernel.OpenProcess(0x1000, False, pid))
    if not handle:
        raise ctypes.WinError()

    def cpu():
        fields = [ctypes.c_uint64() for _ in range(4)]
        if not kernel.GetProcessTimes(handle, *(ctypes.byref(field) for field in fields)):
            raise ctypes.WinError()
        return (fields[2].value + fields[3].value) / 1e7

    try:
        last_time, last_cpu = time.monotonic(), cpu()

        def busy():
            nonlocal last_time, last_cpu
            now = time.monotonic()
            if now - last_time < 1:
                return False
            used = cpu()
            active = (used - last_cpu) / (now - last_time) > .08
            last_time, last_cpu = now, used
            return active

        time.sleep(2)
        yield busy
    finally:
        kernel.CloseHandle(handle)


@contextmanager
def _scratch():
    root = Path(tempfile.gettempdir()).resolve(strict=True)
    if root.is_relative_to(LAB.parent) or shutil.disk_usage(root).free < 8 * GIB:
        raise RuntimeError('Use a temporary directory outside the checkout with 8 GiB free.')
    folder = root / ('oats-int8-' + uuid.uuid4().hex)
    folder.mkdir()
    try:
        yield folder
    finally:
        if folder.resolve(strict=True) != folder:
            raise RuntimeError('Temporary directory changed during the experiment')
        try:
            shutil.rmtree(folder)
        except PermissionError:
            print('Windows left locked files in the temporary folder', folder.name, file=sys.stderr)


def _compress(stage, original, folder, digest):
    import openvino as ov
    import nncf

    name = 'openvino_' + stage + '_model.xml'
    graph = ov.Core().read_model(str(original / name))
    compressed = nncf.compress_weights(graph, mode=nncf.CompressWeightsMode.INT8_SYM)
    output = folder / name
    ov.save_model(compressed, str(output), compress_to_fp16=False)
    weights = output.with_suffix('.bin')
    hashes = {path.name: digest(path) for path in (output, weights)}
    (folder / (stage + '-hashes.json')).write_text(json.dumps(hashes))
    return dict(original_weight_mib=round((original / weights.name).stat().st_size / MIB, 1),
                derived_weight_mib=round(weights.stat().st_size / MIB, 1), nncf=getattr(nncf, '__version__', None))


def _infer(folder, source, conversion, decoding, device, properties):
    from sttbench.manifest import file_digest, read_json
    from sttbench.runtime import api, direct_openvino as direct, direct_openvino_assets as pins
    from tools.profile_direct_openvino import memory

    for component in ('encoder', 'decoder'):
        hashes = read_json(folder / (component + '-hashes.json'))
        for extension in ('xml', 'bin'):
            name = f'openvino_{component}_model.{extension}'
            if file_digest(folder / name) != hashes[name]:
                raise ValueError('Derived graph changed')
    for name in ('config.json', 'generation_config.json', 'tokenizer.json'):
        shutil.copyfile(Path(conversion['export_path']) / name, folder / name)
        if file_digest(folder / name) != pins.EXPORT_FILES[name][1]:
            raise ValueError('Tokenizer or configuration changed')
    # An in-memory experimental descriptor, never a signed deployment receipt.
    packages = conversion['metadata']['converter']['packages']
    trial = {'export_path': str(folder), 'metadata': {'converter': {'packages': packages}}}
    cache = folder / 'trial-cache'
    cache.mkdir(exist_ok=True)
    properties = {**properties, 'CACHE_DIR': str(cache), 'COMPILATION_NUM_THREADS': 2}
    timing = {}
    model = direct.load(source, trial, device, properties, timing, lambda: None)
    report = dict(loaded=memory(), cache_hits=model.disk_cache_hits, timing=timing, windows=[])
    report['devices'] = {name: api._compiled_execution_devices(graph, name, device)
                         for name, graph in model.models.items()}
    _, prefix = direct.decoder_prompt(model, decoding)
    np = model.np
    raw = np.rint(np.sin(np.arange(160000) * .1) * 16000).astype('<i2').tobytes()
    for _ in range(3):
        peaks = []
        start = time.perf_counter()
        tokens, _ = direct.generate(model, raw, prefix, 24, lambda: peaks.append(memory()['working_set_mib']))
        report['windows'].append(dict(
            seconds=round(time.perf_counter() - start, 3), token_count=len(tokens),
            token_sha256=hashlib.sha256(json.dumps(tokens).encode()).hexdigest(),
            sampled_peak_working_set_mib=max(peaks), after_window=memory()))
    return report


def _child(environment, config, stage):
    folder = Path.cwd()
    os.environ.update(NNCF_TELEMETRY_DISABLED='1', OPENVINO_TELEMETRY_DISABLED='1',
                      HF_HUB_OFFLINE='1', DO_NOT_TRACK='1', OMP_NUM_THREADS='2',
                      OPENBLAS_NUM_THREADS='1', MKL_NUM_THREADS='2', NUMEXPR_NUM_THREADS='2',
                      TMP=str(folder), TEMP=str(folder))
    site.addsitedir(environment)
    sys.path.insert(0, str(LAB))
    from sttbench.local_worker import disable_network, job_model
    from sttbench.manifest import file_digest, read_json
    from sttbench.runtime import api, direct_openvino_assets as pins

    disable_network()
    spec, options = job_model(read_json(Path(config)), {'profile': 'trelis-auto', 'language_mode': 'hinglish'})
    if options.get('artifact_path'):
        spec['artifact_path'] = options['artifact_path']
    if (options.get('backend') != 'openvino' or not pins.supports_model(spec)
            or not pins.recognizes_export(spec, options)):
        raise ValueError('A supported Trelis OpenVINO setup is required')
    decoding, device, properties = api._openvino_settings(spec, options)
    _, conversion, _, _ = pins.verify(spec, options, lambda: None)
    if stage in ('encoder', 'decoder'):
        answer = _compress(stage, Path(conversion['export_path']), folder, file_digest)
    else:
        answer = _infer(folder, spec['artifact_path'], conversion, decoding, device, properties)
    (folder / (stage + '.json')).write_text(json.dumps(answer), encoding='utf-8')


def _run(config, folder, stage, deadline, busy):
    from tools.profile_direct_openvino import _ProcessMemoryCountersEx

    low = _available()
    if low < 7 * GIB:
        return {'stopped': 'insufficient_initial_ram'}
    reason = _stop_reason(low, 0, busy(), time.monotonic() >= deadline)
    if reason:
        return {'stopped': reason}
    # A Windows venv launcher creates a second python.exe. Start the base
    # executable directly so the monitored handle belongs to the heavy child.
    command = [sys._base_executable, '-IB', '-c',
               'import runpy, sys; runpy.run_path(sys.argv[1])["_child"](*sys.argv[2:])',
               str(Path(__file__).resolve()), str(Path(sys.prefix) / 'Lib' / 'site-packages'),
               str(config), stage]
    peak = 0
    stopped = None
    start = time.monotonic()
    with subprocess.Popen(command, cwd=folder, creationflags=subprocess.BELOW_NORMAL_PRIORITY_CLASS,
                          stdout=subprocess.DEVNULL) as child:
        try:
            handle = ctypes.c_void_p(int(child._handle))
            while child.poll() is None:
                info = _ProcessMemoryCountersEx()
                if not ctypes.windll.psapi.GetProcessMemoryInfo(handle, ctypes.byref(info), ctypes.sizeof(info)):
                    if child.poll() is not None:
                        break
                    raise ctypes.WinError()
                peak = max(peak, info.peak_working_set)
                low = min(low, _available())
                stopped = _stop_reason(low, peak, busy(), time.monotonic() >= deadline)
                if stopped:
                    break
                time.sleep(.025)
        finally:
            if child.poll() is None:
                child.kill()
            child.wait()
    result = dict(seconds=round(time.monotonic() - start, 2), peak_working_set_mib=round(peak / MIB, 1),
                  min_available_gib=round(low / GIB, 2))
    if stopped or child.returncode:
        result['stopped'] = stopped or 'child_failed'
    else:
        result.update(json.loads((folder / (stage + '.json')).read_text(encoding='utf-8')))
        if stage == 'cached' and not all(result['cache_hits'].values()):
            result['warning'] = 'Cache miss. Do not compare this run with a cache hit.'
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, required=True)
    parser.add_argument('--watch-pid', type=int)
    args = parser.parse_args()
    if sys.platform != 'win32':
        parser.error('This benchmark requires Windows process memory counters.')
    config = args.config.resolve(strict=True)
    sys.path.insert(0, str(LAB))
    deadline = time.monotonic() + 600
    reports = {}
    with _activity_monitor(args.watch_pid) as busy, _scratch() as folder:
        for stage in ('encoder', 'decoder', 'cold', 'cached'):
            reports[stage] = _run(config, folder, stage, deadline, busy)
            if 'stopped' in reports[stage]:
                break
    print(json.dumps(reports, indent=2))
    return int(any('stopped' in report for report in reports.values()))


if __name__ == '__main__':
    raise SystemExit(main())
