"""Time two separate, simultaneously active streams using the actual offline speech pack.

Takes generated speech only. This measures ASR compute, including stream flush,
not wall-clock latency in the app. Run a fresh process for each thread count.
"""
import argparse
import json
import os
from pathlib import Path
import platform
import re
import statistics
import sys
import time
import wave


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--lab", type=Path, default=Path(__file__).resolve().parents[1] / "stt_lab")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--config", type=Path, help="Use an existing Nemotron language pack.")
    source.add_argument("--stage", type=Path, help="Stage the verified Mac model in this scratch folder.")
    source.add_argument("--english", type=Path, help="Compare a generated-speech Zipformer test pack")
    parser.add_argument("--microphone", type=Path, required=True)
    parser.add_argument("--system", type=Path, required=True)
    parser.add_argument("--threads", choices=(1, 2, 4), type=int, default=2)
    parser.add_argument("--repeats", type=int, default=6)
    return parser.parse_args()


def memory():
    if sys.platform == "win32":
        from tools.profile_direct_openvino import memory as counters
        return counters()["peak_working_set_mib"]
    import resource
    scale = 2**20 if sys.platform == "darwin" else 1024
    return round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / scale, 1)


def read_track(path):
    import numpy as np
    with wave.open(str(path), "rb") as audio:
        if (audio.getframerate(), audio.getnchannels(), audio.getsampwidth()) != (16000, 1, 2):
            raise ValueError("Expected 16kHz mono PCM16")
        data = np.frombuffer(audio.readframes(160000), dtype="<i2").astype(np.float32) / 32768
    return np.pad(data, (0, 160000-len(data)))


def main():
    args = parse_args()
    sys.path.insert(0, str(args.lab.resolve()))
    from sttbench.local_worker import disable_network
    from sttbench.runtime.sherpa import verify_assets
    if args.english:
        import hashlib
        files = {role: next(args.english.glob(role + "-*.int8.onnx")) for role in ("encoder", "decoder", "joiner")}
        files["tokens"] = args.english / "tokens.txt"
        pack = {"artifact_path": str(args.english.resolve()), "files": {k: p.name for k,p in files.items()},
                "sha256": {k: hashlib.sha256(p.read_bytes()).hexdigest() for k,p in files.items()}}
        print("Stream timing", args.english.name, json.dumps(pack["sha256"]), flush=True)
    elif args.config:
        config = json.loads(args.config.read_text(encoding="utf-8-sig"))
        pack = config["models"]["nemotron"]["languages"]["ja"]
    else:
        import certifi
        os.environ.setdefault("SSL_CERT_FILE", certifi.where())
        from tools.setup_macos import install_nemotron
        pack = install_nemotron(args.stage)["ja"]
    disable_network()
    import numpy as np
    import sherpa_onnx
    samples = [read_track(args.microphone), read_track(args.system)]
    started = time.monotonic()
    files = verify_assets("nemotron", pack)["files"]
    model = sherpa_onnx.OnlineRecognizer.from_transducer(
        **files, provider="cpu", num_threads=args.threads, enable_endpoint_detection=False)
    load = time.monotonic() - started
    elapsed = []
    ticks = []
    tail = np.zeros(16000, np.float32)
    keywords = [{"meeting", "monday", "report", "sales", "budget"},
                {"order", "friday", "price", "shipping", "customer"}]
    first = [None, None]
    hits = []
    for iteration in range(args.repeats):
        start = time.monotonic()
        streams = [model.create_stream(), model.create_stream()]
        prompt = "en-US" if iteration % 2 == 0 else "auto"
        if not args.english:
            for stream in streams:
                stream.set_option("language", prompt)
        for second in range(10):
            tick = time.monotonic()
            for i, stream in enumerate(streams):
                stream.accept_waveform(16000, samples[i][second*16000:(second+1)*16000])
            while ready := [s for s in streams if model.is_ready(s)]:
                if len(ready) == 1:
                    model.decode_stream(ready[0])
                else:
                    model.decode_streams(ready)
            for i, stream in enumerate(streams):
                if model.get_result(stream).strip() and first[i] is None:
                    first[i] = second + 1
            ticks.append(time.monotonic()-tick)
        for i, stream in enumerate(streams):
            stream.accept_waveform(16000, tail)
            stream.input_finished()
            while model.is_ready(stream):
                model.decode_stream(stream)
            text = model.get_result(stream)
            hits.append(len(keywords[i].intersection(re.findall(r"[a-z]+", text.lower()))))
        if iteration == 0:
            print("Stream timing", [model.get_result(stream)[:240] for stream in streams], flush=True)
        elapsed.append(round(time.monotonic() - start, 3))
    metrics = dict(model=args.english.name if args.english else "nemotron", arch=platform.machine(), threads=args.threads, pair_seconds=elapsed,
                   load_seconds=round(load, 3), peak_mib=memory(), first_text_at_audio_seconds=first,
                   worst_pair_tick=round(max(ticks), 3), median_pair=statistics.median(elapsed),
                   budget_fraction=round(sum(elapsed)/(args.repeats*10), 3), matched_keywords=hits)
    print("Stream timing", json.dumps(metrics), flush=True)
    if min(hits) < 3 or None in first or sum(elapsed) >= args.repeats*10:
        raise SystemExit("Insufficient recognition or throughput for simultaneous speech.")


if __name__ == "__main__":
    main()
