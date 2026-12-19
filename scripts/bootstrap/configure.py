"""Configure only a verified, unpacked oats runtime; never download anything."""
from __future__ import annotations

import argparse
import hashlib
import importlib.metadata
import json
import math
import os
from pathlib import Path
import subprocess
import stat
import struct
import sys
import tempfile
import venv
import wave


def read(path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def write_new(path, value):
    encoded = (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    path = Path(path)
    descriptor, name = tempfile.mkstemp(prefix=".setup-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
        os.link(name, path)  # Atomic publication that refuses an existing file.
    finally:
        os.unlink(name)


def rebase(value, bundle):
    if isinstance(value, dict):
        return {k: rebase(v, bundle) for k, v in value.items()}
    if isinstance(value, list):
        return [rebase(v, bundle) for v in value]
    if isinstance(value, str) and value.startswith("@PACKAGE@/"):
        relative = value[len("@PACKAGE@/"):]
        target = (bundle / relative).resolve()
        if not target.is_relative_to(bundle):
            raise ValueError("Runtime configuration leaves its package")
        return str(target)
    return value


def private_environment(bundle):
    env = dict(os.environ, HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1", HF_HUB_DISABLE_TELEMETRY="1",
               HF_HUB_DISABLE_IMPLICIT_TOKEN="1", PYTHONNOUSERSITE="1", TOKENIZERS_PARALLELISM="false")
    # Probe the package itself; developer PATH/PYTHONPATH must not make it pass.
    env.pop("PYTHONPATH", None)
    env.pop("PYTHONHOME", None)
    env["PATH"] = os.pathsep.join([str(bundle / "env/Scripts"), str(bundle / "python"),
                                  str(Path(os.environ.get("SystemRoot", "C:/Windows")) / "System32"),
                                  os.environ.get("SystemRoot", "C:/Windows")])
    return env


def isolated(python, arguments, cwd, timeout=600, *, stdin=None):
    env = private_environment(cwd)
    completed = subprocess.run([str(python), "-I", "-B", *arguments], cwd=cwd, env=env,
                               capture_output=True, text=True, timeout=timeout, input=stdin,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if completed.returncode:
        raise RuntimeError("Packaged Python check failed: " + completed.stderr[-1600:])
    return completed.stdout


def prepare_sherpa_environment(bundle):
    environment = bundle / "sherpa-venv"
    venv.EnvBuilder(with_pip=False, symlinks=False).create(environment)
    expected = read(bundle / "setup/sherpa-packages.json")
    code = ("import json,sys,scipy.signal,numpy,sherpa_onnx,importlib.metadata as m;"
            "print(json.dumps({'prefix':sys.prefix,'base_prefix':sys.base_prefix,"
            "'packages':{n:m.version(n) for n in " + repr(list(expected)) + "}}))")
    info = json.loads(isolated(environment / "Scripts/python.exe", ["-c", code], bundle).strip().splitlines()[-1])
    if (Path(info["prefix"]).resolve() != environment.resolve()
            or Path(info["base_prefix"]).resolve() != (bundle / "python").resolve()
            or info["packages"] != expected):
        raise ValueError("Packaged Sherpa environment differs")


def probe(bundle):
    environment = bundle / "env"
    python = environment / "Scripts/python.exe"
    # Never copy the developer's venv launchers or absolute pyvenv.cfg.
    venv.EnvBuilder(with_pip=False, symlinks=False).create(environment)
    expected = read(bundle / "setup/packages.json")
    code = (
        "import json,sys,importlib.metadata as m,openvino,torch,transformers,scipy,soundfile,onnxruntime;"
        "print(json.dumps({'version':'.'.join(map(str,sys.version_info[:3])),'prefix':sys.prefix,"
        "'base_prefix':sys.base_prefix,'devices':openvino.Core().available_devices,"
        "'packages':{n:m.version(n) for n in " + repr(list(expected)) + "}}))"
    )
    info = json.loads(isolated(python, ["-c", code], bundle).strip().splitlines()[-1])
    if info["version"] != "3.12.14" or Path(info["prefix"]).resolve() != environment.resolve():
        raise ValueError("Packaged Python identity differs")
    if Path(info["base_prefix"]).resolve() != (bundle / "python").resolve() or info["packages"] != expected:
        raise ValueError("Packaged dependencies differ")
    prepare_sherpa_environment(bundle)
    result = {"gpu_available": any(d == "GPU" or d.startswith("GPU.") for d in info["devices"]), **info}
    path = bundle / "probe.json"
    if path.exists():
        path.unlink()  # This package's own disposable probe, not user data.
    write_new(path, result)
    return result


def prepare(bundle, device):
    config = rebase(read(bundle / "setup/runtime-template.json"), bundle)
    if device == "CPU":
        config["models"]["trelis"].update(backend="transformers", device="cpu", dtype="float32")
        config["models"]["trelis"].pop("export_path", None)
    elif device != "GPU":
        raise ValueError("Choose GPU or explicitly accepted CPU mode")
    ensure_working_directories(config, bundle)
    python = bundle / "env/Scripts/python.exe"
    worker = bundle / "worker"
    # Validate the same model manifests, conversion receipts, and gate hashes
    # used during ordinary inference. No model inference or network calls here.
    config_path = bundle / "candidate-runtime.json"
    # The language inventory can exceed the Windows command-line limit.
    encoded = json.dumps(config, ensure_ascii=True)
    code = (
        "import sys,json;sys.path.insert(0," + repr(str(worker)) + ");"
        "from sttbench.runtime.assets import verify_model_assets,verify_openvino_assets;"
        "c=json.load(sys.stdin);"
        "r=json.load(open(c['registry_path'],encoding='utf-8'));"
        "c['models']={m['id']:{**m,**c['models'][m['id']]} for m in r['models']};"
        "from sttbench.runtime.sherpa import verify_assets;"
        "[verify_assets(f,entry) for f in ('nemotron','indicconformer') for entry in c['models'][f]['languages'].values()];"
        "s=verify_model_assets(c['models']['trelis']);assert s['ok'],s;"
        "e=verify_openvino_assets(c['models']['trelis'],c['models']['trelis']['export_path'],s) if 'export_path' in c['models']['trelis'] else {'ok':True};"
        "assert e['ok'],e;print('verified')"
    )
    isolated(python, ["-c", code], bundle, stdin=encoded)
    gate = Path(config["speech_gate"]["model_path"])
    if hashlib.sha256(gate.read_bytes()).hexdigest() != config["speech_gate"]["model_sha256"]:
        raise ValueError("Speech gate integrity check failed")
    if config_path.exists():
        if read(config_path) == config:
            return config
        # Retry can change CPU/GPU selection; only this inactive candidate moves.
        config_path.unlink()
    write_new(config_path, config)
    return config


def gpu_trelis(config):
    trelis = config["models"]["trelis"]
    device = str(trelis.get("device", "")).upper()
    return trelis.get("backend") == "openvino" and (device == "GPU" or (device.startswith("GPU.") and device[4:].isdigit()))


def meeting_gpu_implementation(result):
    if result.get("status") != "ok":
        return None
    devices = result.get("execution_devices")
    if not isinstance(devices, dict):
        return None
    for graph in ("encoder", "decoder"):
        execution = devices.get(graph)
        if not isinstance(execution, list) or not execution or any(
                not isinstance(device, str) or (device != "GPU" and not device.startswith("GPU."))
                for device in execution):
            return None
    implementation = result.get("implementation")
    if implementation == "direct_openvino":
        return implementation
    fallback = result.get("direct_openvino_fallback")
    if (implementation == "optimum_openvino" and isinstance(fallback, dict) and fallback.get("code")
            and result.get("stock_source_and_export_verified") is True):
        return implementation
    return None


def write_check_audio(path):
    # A short, nonzero PCM signal exercises preprocessing as well as decoding.
    # Fade the three pulses at their boundaries and keep headroom below clipping.
    samples = bytearray()
    for index in range(32000):
        t = index / 16000
        envelope = math.sin(math.pi * (t * 1.5 % 1)) ** 2
        sample = 2400 * envelope * (math.sin(2 * math.pi * 170 * t) + 0.3 * math.sin(2 * math.pi * 510 * t))
        samples.extend(struct.pack("<h", round(sample)))
    with wave.open(str(path), "wb") as output:
        output.setnchannels(1)
        output.setsampwidth(2)
        output.setframerate(16000)
        output.writeframes(samples)


def smoke(bundle, setup_worker=None):
    """Run the three packaged engines on disposable synthetic audio offline."""
    candidate = bundle / "candidate-runtime.json"
    config = read(candidate)
    report_path = bundle / "speech-check.json"
    failure_path = bundle / "speech-check-failure.json"
    for owned_report in (report_path, failure_path):
        if owned_report.exists():
            owned_report.unlink()
    cache = bundle / "cache"
    cache.mkdir(exist_ok=True)
    results = {}
    with tempfile.TemporaryDirectory(prefix=".oats-speech-check-", dir=cache) as temporary:
        audio = Path(temporary) / "check.wav"
        write_check_audio(audio)
        checks = ["nemotron", "trelis", "indicconformer"]
        if gpu_trelis(config):
            checks.append("trelis_meeting")
        for check in checks:
            direct = check == "trelis_meeting"
            model = "trelis" if direct else check
            worker = setup_worker if direct else bundle / "worker"
            registry = ("r=json.loads(ZipFile(sys.path[0]).read('models.json'));" if direct else
                        "r=json.load(open(c['registry_path'],encoding='utf-8'));")
            language = {"nemotron": "ja", "indicconformer": "ta", "trelis": "hinglish"}[model]
            direct_option = "options['meeting_direct_openvino']=True;" if direct else ""
            code = (
                "import sys,json;from pathlib import Path;from zipfile import ZipFile;"
                "sys.path.insert(0," + repr(str(worker)) + ");"
                "from sttbench.runtime.api import transcribe;"
                "c=json.load(open(" + repr(str(candidate)) + ",encoding='utf-8'));"
                + registry +
                "name=" + repr(model) + ";m=next(m for m in r['models'] if m['id']==name);"
                "language=" + repr(language) + ";settings=dict(c['models'][name]);entry=settings.pop('languages',{}).get(language,{});"
                "options={**settings,**entry,'max_new_tokens':8,'num_beams':1,'timeout_seconds':90,'timestamps':False};"
                + ("m['decoding']={'task':'transcribe','language':language};" if model != "trelis" else "")
                + direct_option +
                "result=transcribe({**m,**settings},Path(" + repr(str(audio)) + "),options);"
                "p=result.get('provenance') or {};"
                "conversion=p.get('conversion') or {};"
                "print(json.dumps({'status':result['status'],'error':result.get('error'),'device':options.get('device'),'timing':result.get('timing'),"
                "'implementation':p.get('implementation'),'execution_devices':p.get('execution_devices'),"
                "'stock_source_and_export_verified':conversion.get('ok') is True and conversion.get('source_hashes_independently_verified') is True,"
                "'openvino_disk_cache_hits':p.get('openvino_disk_cache_hits'),'direct_openvino_fallback':p.get('direct_openvino_fallback')}))"
            )
            failure = {"model": model, "check": check, "device": config["models"]["trelis"]["device"]}
            try:
                if direct and (worker is None or not Path(worker).is_file()):
                    raise ValueError("Setup is missing its direct meeting speech worker")
                python = config["models"][model].get("python_executable", bundle / "env/Scripts/python.exe")
                result = json.loads(isolated(python, ["-c", code], bundle, timeout=300).strip().splitlines()[-1])
            except (subprocess.TimeoutExpired, RuntimeError, ValueError, IndexError) as error:
                write_new(failure_path, {**failure, "error": str(error)})
                raise RuntimeError(f"{model.title()} could not complete its speech test on this PC: {error}") from error
            results[check] = result
            if result.get("status") != "ok" or (direct and not meeting_gpu_implementation(result)):
                detail = result.get("error") or result.get("direct_openvino_fallback") or (
                    "The meeting inference did not verify the encoder and decoder both ran on the GPU"
                    if direct else "No successful inference result")
                # Integrity failures require the verified package to be restored.
                integrity_failure = isinstance(detail, dict) and detail.get("code") in {
                    "direct_assets_unverified", "model_assets_invalid", "conversion_unverified"}
                write_new(failure_path, {**failure, "error": detail, "allow_cpu_retry": not integrity_failure})
                raise RuntimeError(f"{model.title()} speech test failed: {detail}")
    report = {"passed": True, "candidate_sha256": hashlib.sha256(candidate.read_bytes()).hexdigest(),
              "device": config["models"]["trelis"]["device"], "models": results,
              "direct_cache_prepared": meeting_gpu_implementation(results.get("trelis_meeting", {})) == "direct_openvino",
              "scope": "synthetic audio inference; microphone and speech accuracy not tested"}
    write_new(report_path, report)
    return report


def ensure_working_directories(config, bundle):
    """Provision transient outputs, not model assets or existing checkpoints."""
    paths = []
    for model, key, leaf in (("trelis", "cache_dir", "openvino"),):
        value = config["models"][model].get(key)
        if value is None and model == "trelis" and config["models"][model].get("backend") != "openvino":
            continue
        target = Path(value) if isinstance(value, str) else None
        expected = bundle / "cache" / leaf
        if target is None or not target.is_absolute() or target != expected:
            raise ValueError("Unexpected packaged working directory for " + model)
        for item in (target, *target.parents):
            try:
                metadata = item.lstat()
            except FileNotFoundError:
                continue
            if stat.S_ISLNK(metadata.st_mode) or getattr(metadata, "st_file_attributes", 0) & 0x400:
                raise ValueError("Linked working directories are not supported")
        if target.exists() and not target.is_dir():
            raise ValueError("A file occupies a working-directory path; it was preserved")
        paths.append(target)
    for target in paths:
        target.mkdir(parents=True, exist_ok=True)
        descriptor, probe = tempfile.mkstemp(prefix=".oats-write-check-", dir=target)
        os.close(descriptor)
        os.unlink(probe)
    return paths


def activate(bundle, root):
    root.mkdir(parents=True, exist_ok=True)
    if (root / "runtime.json").exists() or (root / "dictation-runtime.json").exists():
        raise ValueError("Existing speech configuration was preserved")
    candidate = read(bundle / "candidate-runtime.json")
    report = read(bundle / "speech-check.json")
    digest = hashlib.sha256((bundle / "candidate-runtime.json").read_bytes()).hexdigest()
    if report.get("passed") is not True or report.get("candidate_sha256") != digest:
        raise ValueError("Run the speech check for this configuration before finishing setup")
    if gpu_trelis(candidate) and not meeting_gpu_implementation(report.get("models", {}).get("trelis_meeting", {})):
        raise ValueError("Run the GPU meeting speech check before finishing setup")
    for key in ("python_executable", "worker_script", "registry_path"):
        path = Path(candidate[key]).resolve(strict=True)
        if not path.is_file() or not path.is_relative_to(bundle):
            raise ValueError("Invalid candidate runtime path")
    # Exclusive publication never replaces an existing runtime or its history.
    write_new(root / "runtime.json", candidate)
    return {"activated": True, "device": candidate["models"]["trelis"]["device"]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--probe", action="store_true")
    action.add_argument("--prepare", action="store_true")
    action.add_argument("--activate", action="store_true")
    action.add_argument("--smoke", action="store_true")
    parser.add_argument("--device", choices=("GPU", "CPU"))
    parser.add_argument("--setup-worker", type=Path, help="Signed bootstrap's isolated meeting speech worker")
    args = parser.parse_args()
    bundle = Path(__file__).resolve().parent.parent
    root = args.root.resolve()
    if bundle.parent != root / "packages":
        raise ValueError("Install this package inside the selected data root")
    if root.is_symlink() or bundle.is_symlink():
        raise ValueError("Linked setup locations are not supported")
    result = probe(bundle) if args.probe else prepare(bundle, args.device) if args.prepare else smoke(bundle, args.setup_worker) if args.smoke else activate(bundle, root)
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
