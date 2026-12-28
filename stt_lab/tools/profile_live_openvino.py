"""Paired OpenVINO trial with the installed Trelis weights and generated audio.

Use the Oats runtime interpreter. The default probe isolates the convolution
front end and the first of 32 encoder blocks, useful on busy laptops. It
measures kernels only and cannot establish transcription speed or accuracy.
--full runs the actual decoder. --wav must be a synthetic 16 kHz mono PCM16
clip. Only hashes, timing and memory results are emitted. No cache, model or
configuration is written. With --fixtures the user selects a new report file. Launch only on an idle machine. Supply --watch-pid
for each idle worker to stop the probe if another speech session starts.

Each variant runs in its own process. Windows samples the child every 25 ms.
This is a best-effort guard. The app and other processes are never stopped.
"""
from __future__ import annotations

import argparse
from contextlib import ExitStack
import ctypes
import hashlib
import io
import json
import os
from pathlib import Path
import site
import statistics
import subprocess
import sys
import time
from types import SimpleNamespace
import wave
import xml.etree.ElementTree as ET

LAB = Path(__file__).resolve().parents[1]
if str(LAB) not in sys.path:
    sys.path.insert(0, str(LAB))
from tools.profile_direct_openvino import memory, _ProcessMemoryCountersEx
from tools.profile_int8_openvino import _activity_monitor, _available, MIB, GIB


def _limits(full):
    # Start, running floor, peak child working set (including compilation).
    return (9 * GIB, 4 * GIB, 6 * GIB) if full else (2304 * MIB, 1792 * MIB, 640 * MIB)


def _stop(full, started, available, peak, busy, expired):
    start, floor, ceiling = _limits(full)
    if available < (floor if started else start):
        return "low_available_ram"
    if peak > ceiling:
        return "child_memory_limit"
    if busy:
        return "worker_active"
    if expired:
        return "timeout"
    return None


def _clip(np, filename, expected_sha256):
    if not filename:
        return np.rint(np.sin(np.arange(160000) * .1) * 16000).astype("<i2").tobytes()
    with Path(filename).open("rb") as file:
        original = file.read(MIB + 1)
    if len(original) > MIB or hashlib.sha256(original).hexdigest() != expected_sha256.lower():
        raise ValueError("Synthetic WAV size or SHA256 mismatch")
    with wave.open(io.BytesIO(original), "rb") as source:
        size = source.getnframes()
        if (source.getnchannels(), source.getsampwidth(), source.getframerate(),
                source.getcomptype()) != (1, 2, 16000, "NONE") or not 0 < size <= 160000:
            raise ValueError("Expected 1 to 160,000 frames of mono 16 kHz PCM16")
        data = source.readframes(size)
        if len(data) != size * 2:
            raise ValueError("Truncated synthetic audio")
        return data.ljust(320000, b"\0")


def _prefix_ir(export, pins):
    """Read a verified prefix of the pinned encoder. Preserve original nodes and constants."""
    xml_path = export / "openvino_encoder_model.xml"
    bin_path = xml_path.with_suffix(".bin")
    data = xml_path.read_bytes()
    if (len(data), hashlib.sha256(data).hexdigest()) != pins.EXPORT_FILES[xml_path.name]:
        raise ValueError("Encoder graph changed")
    root = ET.fromstring(data)
    layers, edges = root.find("layers"), root.find("edges")
    target = next(layer for layer in layers if layer.get("name") == "__module.layers.0/aten::add/Add_1")
    result = next(layer for layer in layers if layer.get("type") == "Result")
    end = int(target.get("id"))
    if end != 95 or target.find("output/port").get("id") != "2":
        raise ValueError("Unexpected Trelis encoder layout")
    layers[:] = [layer for layer in layers if int(layer.get("id")) <= end] + [result]
    edges[:] = [edge for edge in edges if int(edge.get("to-layer")) <= end]
    ET.SubElement(edges, "edge", {"from-layer": str(end), "from-port": "2",
                                  "to-layer": result.get("id"), "to-port": "0"})
    extent = max(int(d.get("offset")) + int(d.get("size"))
                 for layer in layers if layer.get("type") == "Const" for d in layer.findall("data"))
    if not 0 < extent <= 60 * MIB:
        raise ValueError("Unexpected prefix weight size")
    # Verify the exact weight stream while retaining only the bytes we use.
    with bin_path.open("rb") as file:
        weights = file.read(extent)
        digest = hashlib.sha256(weights)
        for block in iter(lambda: file.read(MIB), b""):
            digest.update(block)
    if digest.hexdigest() != pins.EXPORT_FILES[bin_path.name][1]:
        raise ValueError("Encoder weights changed")
    return ET.tostring(root), weights


def _prefix_engine(direct, pins, export, source, properties, np, variant):
    import openvino as ov
    pins._verify_files(source, pins.SOURCE_FILES, lambda: None)
    print("Verifying encoder weights", file=sys.stderr, flush=True)
    core = ov.Core()
    xml, weights = _prefix_ir(export, pins)
    print("Loading encoder prefix", file=sys.stderr, flush=True)
    graph = core.read_model(model=xml, weights=weights)
    del xml, weights
    direct._reshape_like_optimum(graph, "encoder")
    if variant.startswith("fixed"):
        graph.reshape({"input_features": [1, 128, 3000]})
    print("Compiling encoder prefix", file=sys.stderr, flush=True)
    compiled = core.compile_model(graph, "GPU", properties)
    processor = direct._read_json(source / "preprocessor_config.json")
    fft_size = processor["n_fft"]
    model = SimpleNamespace(np=np, processor=processor, hann=np.hanning(fft_size + 1)[:-1].astype(np.float32),
                            mel_filters=direct._slaney_filters(np, processor["sampling_rate"],
                                                               fft_size, processor["feature_size"]))
    return model, compiled, core


def _corpus_trial(config, fixtures):
    """Measure the public Mac test set using the pinned Windows GPU graphs."""
    from sttbench.local_worker import disable_network, job_model
    from sttbench.manifest import read_json
    from sttbench.runtime import api, direct_openvino as direct, direct_openvino_assets as pins
    disable_network()
    sys.path.insert(0, str(LAB.parent / "scripts" / "trelis_native"))
    import bench
    setup = read_json(Path(config))
    info = {}

    def load():
        spec, opts = job_model(setup, {"profile": "trelis-auto", "language_mode": "english"})
        spec["artifact_path"] = opts["artifact_path"]
        if (opts.get("backend") != "openvino" or not pins.supports_model(spec)
                or not pins.recognizes_export(spec, opts) or spec["source_revision"] != bench.REVISION):
            raise ValueError("Use a matching, verified Oats Trelis installation")
        _, device, properties = api._openvino_settings(spec, opts)
        if device != "GPU":
            raise ValueError("The Windows baseline requires an Intel GPU")
        _, conversion, _, _ = pins.verify(spec, opts, lambda: None)
        model = direct.load(spec["artifact_path"], conversion, device,
                            {**properties, "CACHE_DIR": "", "COMPILATION_NUM_THREADS": 2}, {}, lambda: None)
        info["devices"] = {name: api._compiled_execution_devices(graph, name, device)
                           for name, graph in model.models.items()}

        def infer(raw, language):
            spec, _ = job_model(setup, {"profile": "trelis-auto", "language_mode": language})
            _, prompt = direct.decoder_prompt(model, api._decoding(spec))
            ids, text = direct.generate(model, raw, prompt, 440, lambda: None)
            if not ids or ids[-1] != model.generation["eos_token_id"]:
                raise RuntimeError("Unfinished Trelis generation")
            return text

        infer.batch = lambda inputs, language: [infer(data, language) for data in inputs]
        return infer

    from contextlib import redirect_stdout
    with redirect_stdout(sys.stderr):
        out = bench.bench(Path(fixtures), "worker_openvino", windows_factory=load)
    return {**out, **info}


def _trial(config, wav, wav_sha256, language, full, variant, fixtures=None):
    if fixtures is not None:
        if not full or variant != "baseline" or wav:
            raise ValueError("Public speech requires an isolated full baseline")
        return _corpus_trial(config, fixtures)
    from sttbench.local_worker import disable_network, job_model
    from sttbench.manifest import read_json
    from sttbench.runtime import api, direct_openvino as direct, direct_openvino_assets as pins
    disable_network()
    import numpy as np
    raw = _clip(np, wav, wav_sha256)
    spec, opts = job_model(read_json(Path(config)), {"profile": "trelis-auto", "language_mode": language})
    if opts.get("artifact_path"):
        spec["artifact_path"] = opts["artifact_path"]
    if opts.get("backend") != "openvino" or not pins.supports_model(spec) or not pins.recognizes_export(spec, opts):
        raise ValueError("Use the authenticated Oats Trelis OpenVINO setup")
    decoding, device, properties = api._openvino_settings(spec, opts)
    if device != "GPU":
        raise ValueError("An Intel GPU is required")
    properties = {**properties, "CACHE_DIR": "", "COMPILATION_NUM_THREADS": 2}
    report = {"wav_sha256": wav_sha256, "audio_sha256": hashlib.sha256(raw).hexdigest(),
              "audio_seconds": len(raw) / 32000,
              "source_revision": spec["source_revision"], "windows": []}
    start = time.perf_counter()
    if full:
        _, conversion, _, _ = pins.verify(spec, opts, lambda: None)
        from unittest.mock import patch
        reshape = direct._reshape_like_optimum

        def reshape_encoder(graph, component):
            reshape(graph, component)
            if component == "encoder" and variant.startswith("fixed"):
                graph.reshape({"input_features": [1, 128, 3000]})

        with patch.object(direct, "_reshape_like_optimum", reshape_encoder):
            model = direct.load(spec["artifact_path"], conversion, device, properties, {}, lambda: None)
        _, prompt = direct.decoder_prompt(model, decoding)
        graphs = model.models
    else:
        model, compiled, core = _prefix_engine(direct, pins, Path(opts["export_path"]),
                                               Path(spec["artifact_path"]), properties, np, variant)
        graphs = {"encoder": compiled}
    report.update(loaded=memory(), setup_seconds=round(time.perf_counter() - start, 3),
                  devices={k: api._compiled_execution_devices(v, k, device) for k, v in graphs.items()})
    print("Running generated audio", file=sys.stderr, flush=True)
    for _ in range(4):
        peak = 0

        def observe():
            nonlocal peak
            peak = max(peak, memory()["working_set_mib"])

        observe()
        start = time.perf_counter()
        record = {}
        if full:
            tokens, text = direct.generate(model, raw, prompt, 64, observe)
            elapsed = time.perf_counter() - start
            raw_result = json.dumps(tokens).encode()
            record.update(tokens=len(tokens), token_cap_hit=tokens[-1] != model.generation["eos_token_id"],
                          text_sha256=hashlib.sha256(text.encode()).hexdigest())
        else:
            features = direct._features(model, raw)
            request = compiled.create_infer_request()
            request.infer({"input_features": features}, share_inputs=True, share_outputs=True)
            elapsed = time.perf_counter() - start
            observe()
            result = request.get_output_tensor().data
            if not np.isfinite(result).all():
                raise ValueError("Non-finite encoder output")
            raw_result = result.tobytes()
            del request, features, result
        release = time.perf_counter()
        if variant.endswith("release"):
            for graph in graphs.values():
                graph.release_memory()
        release_seconds = time.perf_counter() - release
        observe()
        record.update(seconds=round(elapsed + release_seconds, 5), release_seconds=round(release_seconds, 5),
                      output_sha256=hashlib.sha256(raw_result).hexdigest(),
                      sampled_peak_mib=peak, after_mib=memory()["working_set_mib"],
                      private_mib=memory()["private_commit_mib"])
        if not full:
            record["gpu_bytes"] = core.get_property("GPU", "GPU_MEMORY_STATISTICS")
        report["windows"].append(record)
    return report


def _child(environment, data):
    print("Preparing isolated worker", file=sys.stderr, flush=True)
    os.environ.update(OPENVINO_TELEMETRY_DISABLED="1", HF_HUB_OFFLINE="1", DO_NOT_TRACK="1",
                      OMP_NUM_THREADS="2", OPENBLAS_NUM_THREADS="1", MKL_NUM_THREADS="2", NUMEXPR_NUM_THREADS="2")
    site.addsitedir(environment)
    print("Reading local dependencies", file=sys.stderr, flush=True)
    print(json.dumps(_trial(**json.loads(data))))


def _run(spec, deadline, busy):
    low = _available()
    reason = _stop(spec["full"], False, low, 0, busy(), time.monotonic() > deadline)
    if reason:
        return {"stopped": reason, "min_available_gib": round(low / GIB, 3)}
    cmd = [sys._base_executable, "-IB", "-c",
           'import runpy, sys; runpy.run_path(sys.argv[1])["_child"](*sys.argv[2:])',
           str(Path(__file__).resolve()), str(Path(sys.prefix) / "Lib" / "site-packages"), json.dumps(spec)]
    peak = 0
    with subprocess.Popen(cmd, stdout=subprocess.PIPE,
                          creationflags=subprocess.BELOW_NORMAL_PRIORITY_CLASS) as child:
        try:
            handle = ctypes.c_void_p(int(child._handle))
            while True:
                try:
                    output, _ = child.communicate(timeout=.025)
                    break
                except subprocess.TimeoutExpired:
                    info = _ProcessMemoryCountersEx()
                    if not ctypes.windll.psapi.GetProcessMemoryInfo(handle, ctypes.byref(info), ctypes.sizeof(info)):
                        if child.poll() is not None:
                            output, _ = child.communicate()
                            break
                        raise ctypes.WinError()
                    low = min(low, _available())
                    peak = max(peak, info.peak_working_set)
                    reason = _stop(spec["full"], True, low, peak, busy(), time.monotonic() > deadline)
                    if reason:
                        break
        finally:
            if child.poll() is None:
                child.kill()
            child.wait()
    report = {"peak_process_mib": round(peak / MIB, 1), "min_available_gib": round(low / GIB, 3)}
    if reason or child.returncode:
        report["stopped"] = reason or "child_failed"
        return report
    report.update(json.loads(output))
    return report


def _summarize(report, original):
    rows = report["windows"]
    hashes = {row["output_sha256"] for row in rows + original["windows"]}
    same = len(hashes) == 1 and report["audio_sha256"] == original["audio_sha256"]
    if any(row.get("token_cap_hit") for row in rows + original["windows"]):
        same = False
    report["same_as_baseline"] = same
    report["median_warm_seconds"] = statistics.median(row["seconds"] for row in rows[1:])
    report["warm_peak_mib"] = max(row["sampled_peak_mib"] for row in rows[1:])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--watch-pid", type=int, action="append", default=[])
    parser.add_argument("--wav", type=Path)
    parser.add_argument("--wav-sha256", help="Expected digest of the original WAV, before padding to 10 seconds")
    parser.add_argument("--language", choices=("english", "hindi", "hinglish"), default="english")
    parser.add_argument("--full", action="store_true")
    parser.add_argument("--fixtures", type=Path, help="With --full, compare the prepared Trelis public clips on GPU")
    parser.add_argument("--report", type=Path, help="New JSON file for --fixtures output")
    args = parser.parse_args()
    if args.fixtures or args.report:
        if not (args.full and args.fixtures and args.report) or args.wav or args.report.exists():
            parser.error("Use --full --fixtures DIR --report NEW.json without --wav")
    if sys.platform != "win32":
        parser.error("This benchmark requires Windows")
    if bool(args.wav) != bool(args.wav_sha256):
        parser.error("Use --wav with --wav-sha256")
    spec = dict(config=str(args.config.resolve(strict=True)), full=args.full, language=args.language,
                wav_sha256=args.wav_sha256,
                wav=str(args.wav.resolve(strict=True)) if args.wav else None)
    reports = {}
    print(json.dumps(dict(scope="full" if args.full else "encoder_prefix_only", language=args.language)), flush=True)
    with ExitStack() as stack:
        watchers = [stack.enter_context(_activity_monitor(pid)) for pid in args.watch_pid]
        deadline = time.monotonic() + (600 if args.full else 210)
        if args.fixtures:
            report = _run({**spec, "variant": "baseline", "fixtures": str(args.fixtures.resolve(strict=True))},
                          deadline, lambda: any(fn() for fn in watchers))
            if "stopped" in report:
                print(json.dumps(report), flush=True)
                return 1
            with args.report.open("x", encoding="utf-8") as result:
                json.dump(report, result, indent=2)
            print("Saved Trelis GPU report", args.report)
            return 0
        for variant in ("baseline", "fixed", "fixed-release"):
            report = _run({**spec, "variant": variant}, deadline, lambda: any(fn() for fn in watchers))
            reports[variant] = report
            if "stopped" not in report:
                _summarize(report, reports["baseline"])
            print(json.dumps({variant: report}), flush=True)
            if "stopped" in report:
                return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
