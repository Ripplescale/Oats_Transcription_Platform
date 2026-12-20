"""Offline benchmark. Feed the same public speech to a single Trelis worker."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import platform
import runpy
import sys
import time
import wave
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parents[1] / "stt_lab")]
from prepare import REVISION

MIB = 2**20


def memory():
    import psutil
    info = psutil.Process().memory_info()
    if sys.platform == "win32":
        peak = info.peak_wset
    else:
        import resource
        peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        if sys.platform != "darwin":
            peak *= 1024
    data = dict(rss_mib=round(info.rss/MIB, 1), peak_mib=round(peak/MIB, 1))
    if sys.platform == "darwin":
        # Darwin's rusage_info_v4, including the two initial 64-bit UUID words.
        # Report the kernel's charge separately from RSS and the MLX allocator.
        import ctypes
        usage = (ctypes.c_uint64 * 64)()
        if ctypes.CDLL("/usr/lib/libproc.dylib").proc_pid_rusage(os.getpid(), 4, ctypes.byref(usage)) == 0:
            data.update(physical_mib=round(usage[9]/MIB, 1),
                        physical_peak_mib=round(usage[30]/MIB, 1))
    return data


def digest(x):
    return hashlib.sha256(x).hexdigest()


def read(path):
    return json.loads(path.read_bytes())


def pcm(path, expected):
    with wave.open(str(path), "rb") as stream:
        if (stream.getnchannels(), stream.getsampwidth(), stream.getframerate()) != (1, 2, 16000):
            raise ValueError("Expected mono 16 kHz WAV")
        raw = stream.readframes(stream.getnframes())
    if digest(raw) != expected:
        raise ValueError("PCM changed")
    return raw


def get_prompt(tokens, language):
    if language not in ("english", "hindi", "hinglish"):
        raise ValueError(language)
    names = ["startoftranscript", "en" if language == "english" else "hi"]
    if language == "hinglish":
        names.append("mixedcode")
    names += ["transcribe", "notimestamps"]
    ids = [tokens["<|" + word + "|>"] for word in names]
    if ids[0] != 50258 or ids[-1] != 50364 or (language == "hinglish" and ids[2] != 51866):
        raise ValueError("Unexpected Trelis prompt")
    return ids


def ct2_runner(root, path, tokens):
    import ctranslate2 as ct
    import numpy as np
    from sttbench.runtime import direct_openvino as direct
    config = read(path/"generation_config.json")
    proc = read(path/"preprocessor_config.json")
    size = proc["n_fft"]
    features = SimpleNamespace(
        np=np, processor=proc, hann=np.hanning(size+1)[:-1].astype(np.float32),
        mel_filters=direct._slaney_filters(np, proc["sampling_rate"], size, proc["feature_size"]))
    model = ct.models.Whisper(str(root/"ct2"), device="cpu", compute_type="int8_float32",
                              intra_threads=int(os.getenv("OATS_PROBE_THREADS", "4")), inter_threads=1)
    if model.compute_type != "int8_float32" or model.n_mels != 128:
        raise ValueError("CPU changed the requested precision or feature count")
    print("CT2", ct.__version__, model.compute_type, flush=True)
    def batch(windows, language):
        prompt = get_prompt(tokens, language)
        mel = np.concatenate([direct._features(features, raw) for raw in windows])
        out = model.generate(ct.StorageView.from_array(mel), [prompt] * len(windows),
                             beam_size=1, sampling_topk=1, max_length=len(prompt)+440,
                             suppress_blank=True, suppress_tokens=config["suppress_tokens"])
        return [list(item.sequences_ids[0]) for item in out]

    def infer(raw, language):
        return batch([raw], language)[0]

    infer.batch = batch
    return infer


def reference(path):
    import torch
    from transformers import AutoModelForSpeechSeq2Seq, AutoProcessor
    torch.set_num_threads(4)
    processor = AutoProcessor.from_pretrained(str(path), local_files_only=True, trust_remote_code=False)
    model = AutoModelForSpeechSeq2Seq.from_pretrained(str(path), local_files_only=True,
        trust_remote_code=False, use_safetensors=True, torch_dtype=torch.float32).eval()
    def infer(raw, language):
        from sttbench.runtime.api import _generate_whisper
        import numpy as np
        result = {"timing": {}, "provenance": {}, "warnings": []}
        _generate_whisper({"repo_id": "Trelis/whisper-hinglish-preview"}, raw,
                          {"num_beams": 1, "max_new_tokens": 440}, result,
                          processor, model, torch, np, "cpu", torch.float32,
                          {"task": "transcribe", "language": "en" if language == "english" else "hi",
                           "mixed_code": language == "hinglish"})
        return result["text"]
    return infer


def worker_runner(root, path, clips, mode):
    """Use the real Oats configuration, verification, cache, and WAV decoder offline."""
    from sttbench.local_worker import job_model
    from sttbench.runtime.api import warmup, transcribe

    options = dict(backend="mlx", device="gpu", mlx_schedule=mode, num_beams=1,
                   artifact_path=str(path))
    config = {"registry_path": str(HERE.parents[1]/"stt_lab"/"models.json"),
              "models": {"trelis": options}}
    specs = {language: job_model(config, {"profile": "trelis-auto", "language_mode": language})
             for language in ("english", "hindi", "hinglish")}
    spec, runtime = specs["hinglish"]
    result = warmup(spec, runtime, should_continue=lambda: True)
    if result["status"] != "ok":
        raise RuntimeError(result["error"])
    files = {(clip["pcm_sha256"], clip["language"]): root/f"{i}.wav"
             for i, clip in enumerate(clips)}

    def infer(raw, language):
        spec, runtime = specs[language]
        result = transcribe(spec, files[digest(raw), language], runtime, should_continue=lambda: True)
        if result["status"] != "ok":
            raise RuntimeError(result["error"])
        if not result["provenance"]["model_reused"] or result["decoding_diagnostics"]["token_cap_reached"]:
            raise RuntimeError("Cold reload or truncated transcript in Oats worker")
        return result["text"]

    # The shipping worker schedules two tracks one after the other.
    infer.batch = lambda windows, language: [infer(data, language) for data in windows]
    return infer


def bench(root, mode, *, windows_factory=None):
    from tokenizers.decoders import ByteLevel
    from sttbench.local_worker import disable_network
    disable_network()
    public = runpy.run_path(str(HERE.parent/"qualify-live-english.py"))
    clips = read(root/"clips.json")
    use_mlx = mode not in ("ref", "ct2", "worker_openvino")
    if mode == "worker_openvino":
        start = time.perf_counter()
        infer = windows_factory()
    else:
        path = root/"models"/"trelis"/REVISION
        source = read(path/"artifact-manifest.json")
        if source["source_revision"] != REVISION or source["model_id"] != "trelis":
            raise ValueError("Expected verified Trelis assets")
        tokens = read(path/"added_tokens.json")
        vocab = {v: k for k, v in read(path/"vocab.json").items()}
        decoder = ByteLevel()
        start = time.perf_counter()
        if mode == "ref":
            infer = reference(path)
        elif mode == "ct2":
            infer = ct2_runner(root, path, tokens)
        else:
            import trelis_mlx_probe as mlx
            if mode.startswith("worker_"):
                infer = worker_runner(root, path, clips, mode.removeprefix("worker_"))
            else:
                infer = mlx.load(path, mode)
    meta = dict(mode=mode, revision=REVISION, host=platform.system(), arch=platform.machine(),
                load_s=round(time.perf_counter()-start, 3), loaded=memory())
    print("LOAD", json.dumps(meta), flush=True)
    rows = []
    for index in [0, *range(len(clips))]:
        entry = clips[index]
        raw = pcm(root/f"{index}.wav", entry["pcm_sha256"])
        start = time.perf_counter()
        out = infer(raw, entry["language"])
        if isinstance(out, str):
            text = out.strip()
        else:
            # Special tokens are omitted from the human-readable transcript only.
            if len(out) >= 440 and out[-1] != 50257:
                raise RuntimeError("Unfinished generation at token limit")
            text = decoder.decode([vocab[i] for i in out if i < 50257]).strip()
        elapsed = time.perf_counter()-start
        errors, count = public["edits"](entry["reference"], text)
        row = dict(sample=entry["name"], pcm=entry["pcm_sha256"], language=entry["language"],
                   audio_s=entry["seconds"], seconds=round(elapsed, 3), errors=errors, words=count,
                   text_hash=digest(text.encode()), normalized_hash=digest(
                       json.dumps(public["normalized"](text)).encode()), **memory())
        if use_mlx:
            row["allocator"] = mlx.memory()
        if not isinstance(out, str):
            row["tokens"] = len(out)
        print("WARMUP" if not rows else "SAMPLE", json.dumps(row), flush=True)
        rows.append(row)
    meta.update(warmup=rows[0], samples=rows[1:])
    # Time both tracks within a call window and compare them with individual decodes.
    if mode != "ref":
        pairs = []
        for i, j in [(0, 1), (2, 4), (7, 8)]:
            windows = [pcm(root/f"{k}.wav", clips[k]["pcm_sha256"]) for k in (i, j)]
            assert clips[i]["language"] == clips[j]["language"]
            assert clips[i]["seconds"] == clips[j]["seconds"] == 10
            start = time.perf_counter()
            output = infer.batch(windows, clips[i]["language"])
            if len(output) != 2:
                raise RuntimeError("Lost a track")
            if mode.startswith("worker_"):
                texts = output
            else:
                if any(len(seq) >= 440 and seq[-1] != 50257 for seq in output):
                    raise RuntimeError("Incomplete paired output")
                texts = [decoder.decode([vocab[t] for t in seq if t < 50257]).strip() for seq in output]
            duration = time.perf_counter()-start
            pair = dict(indices=[i, j], seconds=round(duration, 3),
                        edits=[public["edits"](clips[k]["reference"], text)[0]
                               for k, text in zip((i,j), texts)],
                        text_hashes=[digest(text.encode()) for text in texts], **memory())
            if use_mlx:
                pair["allocator"] = mlx.memory()
            if mode.startswith("worker_"):
                pair["strategy"] = "sequential_oats"
            else:
                pair["strategy"] = "batch"
                pair["token_counts"] = [len(seq) for seq in output]
            pairs.append(pair)
            print("PAIR", json.dumps(pair), flush=True)
        meta["pairs"] = pairs
    total = round(sum(r["seconds"] for r in rows[1:]), 3)
    print("TOTAL", mode, "seconds", total, "edits", sum(r["errors"] for r in rows[1:]),
          "words", sum(r["words"] for r in rows[1:]), "peak", memory(), flush=True)
    if mode == "worker_openvino":
        return meta
    out = root.parent/"trelis-reports"
    out.mkdir(exist_ok=True)
    (out/(mode+".json")).write_text(json.dumps(meta, indent=2), encoding="utf-8")


if __name__ == "__main__":
    bench(Path(os.environ["RUNNER_TEMP"])/"trelis-probe", sys.argv[1])
