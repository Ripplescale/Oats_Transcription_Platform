"""Exercise the packaged copy-only English dictation protocol using generated speech."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
import uuid
import wave


def wait_for(path, worker, seconds=45):
    end = time.monotonic() + seconds
    while not path.is_file():
        if worker.poll() is not None:
            raise RuntimeError(f"Dictation worker exited before publishing {path.name}")
        if time.monotonic() >= end:
            raise TimeoutError(f"Missing dictation response {path.name}")
        time.sleep(.02)
    value = json.loads(path.read_bytes())
    if value["status"] != "ok":
        raise RuntimeError(value.get("error", "English dictation failed"))
    return value


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--worker", type=Path, required=True)
    parser.add_argument("--audio", type=Path, required=True)
    args = parser.parse_args()
    config = json.loads(args.config.read_text(encoding="utf-8-sig"))
    assert config["preview_english_path"]
    config["dictation_backend"] = "zipformer"
    script = args.worker.resolve(strict=True)
    with wave.open(str(args.audio), "rb") as wav:
        assert (wav.getnchannels(), wav.getsampwidth(), wav.getframerate()) == (1, 2, 16000)
        # Exercise the 48 kHz path and an overlapping prefix as the recorder would.
        import array
        signal = array.array("h", wav.readframes(wav.getnframes()))
        pcm = array.array("h", (s for s in signal for _ in range(3))).tobytes()
    with tempfile.TemporaryDirectory(prefix="oats-english-dictation-") as temp:
        root = Path(temp).resolve()
        runtime = root / "runtime.json"
        runtime.write_text(json.dumps(config), encoding="utf-8")
        start = time.monotonic()
        process = subprocess.Popen([sys.executable, "-B", str(script), "--config", str(runtime), "--serve"],
                                   cwd=root, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                   env={**os.environ, "STTAPP_PARENT_PID": str(os.getpid())})
        try:
            ready = wait_for(root / "ready.json", process)
            assert ready["model"] == "zipformer" and ready["language_mode"] == "english"
            startup = time.monotonic() - start

            def request(session, raw, final):
                began = time.monotonic()
                identifier = str(uuid.uuid4())
                target = root / identifier
                target.mkdir()
                audio = target / "input.wav"
                with wave.open(str(audio), "wb") as out:
                    out.setparams((1, 2, 48000, 0, "NONE", ""))
                    out.writeframes(raw)
                stream = {"id": session, "live": True, "final": final}
                job = {"version": 1, "request_id": identifier, "model": "zipformer", "language_mode": "english",
                       "stream": stream, "audio_path": str(audio)}
                (target / "request.json").write_text(json.dumps(job), encoding="utf-8")
                command = json.dumps({"version": 1, "action": "transcribe", "request_id": identifier})
                process.stdin.write((command + "\n").encode())
                process.stdin.flush()
                result = wait_for(target / "result.json", process)
                assert result["request_id"] == identifier and result["stream"] == stream
                assert result["model"] == "zipformer" and result["language_mode"] == "english"
                assert result["live_delivery"] == "draft_only"
                assert result["confirmed_samples"] == (len(raw) // 6 if final else 0)
                return result, round(time.monotonic() - began, 3)

            session = str(uuid.uuid4())
            draft, preview = request(session, pcm[:4 * 48000 * 2], False)
            assert not draft["text"] and draft["draft_text"].strip()
            result, finish = request(session, pcm, True)
            words = set(re.findall("[a-z]+", result["text"].lower()))
            good = len(words & {"meeting", "monday", "sales", "report", "budget"})
            if result["draft_text"] or good < 3:
                raise RuntimeError("Expected the generated English phrase after Stop")
            silence, _ = request(str(uuid.uuid4()), bytes(2 * 48000 * 2), True)
            assert not silence["draft_text"] and not silence["text"]
            metrics = dict(startup_s=round(startup, 3), draft_s=preview, stop_s=finish,
                           audio_s=round(len(pcm) / 96000, 2), keywords=good)
        finally:
            process.stdin.close()
            try:
                process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                process.terminate()
                process.wait(timeout=15)
        if process.returncode:
            raise RuntimeError("Dictation worker did not shut down normally")
        if sys.platform == "darwin":
            import resource
            metrics["peak_mib"] = round(resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss / 2**20, 1)
        print("English dictation", json.dumps(metrics), flush=True)


if __name__ == "__main__":
    main()
