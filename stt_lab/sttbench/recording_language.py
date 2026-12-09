"""One offline language-detection probe over committed recording audio."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import sys
import time
import wave

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sttbench.local_worker import disable_network, journal_snapshot, window_pcm
from sttbench.speech_gate import FRAME_SAMPLES, _load_session, _probabilities

MODEL_SHA256 = "67641cf58c92174b40e0bb8988cc1963464d5ec7539c5e11c1a867e91ad35811"
LABELS_SHA256 = "2dc3ddbb0eb454c2390f358cb1dc983a0f34e109177cf1b1c5a229826c88788b"
VAD_SHA256 = "1a153a22f4509e292a94e67d6f9b85e8deb25b4988682b7e174c65279d8788e3"
RATE = 16000
WINDOW_SECONDS = 12
MIN_VOICED_SECONDS = 2
MIN_CONFIDENCE = .90
MIN_MARGIN = .10


class ProbeFailure(Exception):
    """Stable reason sent to the native recording controller."""


def unresolved(reason):
    return {"state": "unresolved", "reason": reason}


def local_asset(value):
    if not value:
        raise ProbeFailure("assets_missing")
    path = Path(value)
    if not path.is_absolute() or str(path).startswith(("\\\\", "//")):
        raise ProbeFailure("assets_invalid")
    if not path.is_file():
        raise ProbeFailure("assets_missing")
    return path


def verify(path, expected):
    with path.open("rb") as handle:
        if hashlib.file_digest(handle, "sha256").hexdigest() != expected:
            raise ProbeFailure("assets_invalid")


def classifier(model, labels_path):
    import onnxruntime as ort

    verify(model, MODEL_SHA256)
    verify(labels_path, LABELS_SHA256)
    labels = json.loads(labels_path.read_text(encoding="utf-8"))["labels"]
    options = ort.SessionOptions()
    options.intra_op_num_threads = 4
    options.inter_op_num_threads = 1
    return ort.InferenceSession(str(model), options, providers=["CPUExecutionProvider"]), labels


def classify(engine, signal, voiced_seconds):
    import numpy as np

    model, labels = engine
    logits = np.asarray(model.run(None, {"audio": signal[None],
                                         "audio_len": np.array([len(signal)], dtype=np.int64)})[0],
                        dtype=np.float64).reshape(-1)
    if logits.shape != (len(labels),) or not np.isfinite(logits).all():
        raise ProbeFailure("runtime_unavailable")
    weights = np.exp(logits - logits.max())
    probabilities = weights / weights.sum()
    second, first = np.argsort(probabilities)[-2:]
    confidence = float(probabilities[first])
    margin = confidence - float(probabilities[second])
    if confidence < MIN_CONFIDENCE or margin < MIN_MARGIN:
        return unresolved("low_confidence")
    return {"state": "detected", "language": labels[first], "confidence": confidence,
            "margin": margin, "voiced_seconds": voiced_seconds}


def speech_clip(signal, covered, probabilities):
    import numpy as np

    first, last, voiced_samples = None, None, 0
    for index, probability in enumerate(probabilities):
        start = index * FRAME_SAMPLES
        end = min(start + FRAME_SAMPLES, len(signal))
        if probability < .5 or not np.any(signal[start:end]):
            continue
        samples = int(covered[start:end].sum())
        if samples:
            first = start if first is None else first
            last = end
            voiced_samples += samples
    if voiced_samples < RATE * MIN_VOICED_SECONDS:
        return None
    return signal[max(0, first - 2 * FRAME_SAMPLES):last], voiced_samples / RATE


def scan_windows(duration):
    # Cover the beginning, middle and end on long or imported recordings. A
    # long silent introduction must not permanently mask later committed speech.
    if duration <= WINDOW_SECONDS:
        return [(0, duration)]
    starts = [0, max(0, (duration - WINDOW_SECONDS) / 2), duration - WINDOW_SECONDS]
    return [(start, start + WINDOW_SECONDS) for start in dict.fromkeys(starts)]


def detect(config, session, checkpoint):
    checkpoint()
    if not (session / "timeline.jsonl").is_file():
        return unresolved("insufficient_speech")
    try:
        tracks, _, _, _ = journal_snapshot(session)
    except (OSError, KeyError, TypeError, ValueError) as exc:
        raise ProbeFailure("invalid_audio") from exc
    duration = max((row["end_seconds"] for rows in tracks.values() for row in rows), default=0)
    if duration < MIN_VOICED_SECONDS:
        return unresolved("insufficient_speech")

    settings = config.get("language_detection") or {}
    model_path = local_asset(settings.get("model_path"))
    labels_path = local_asset(settings.get("labels_path"))
    vad_path = local_asset((config.get("speech_gate") or {}).get("model_path"))
    verify(vad_path, VAD_SHA256)
    vad, interface, _ = _load_session(str(vad_path), VAD_SHA256, vad_path.stat().st_mtime_ns,
                                      vad_path.stat().st_size)
    engine = None
    result = unresolved("insufficient_speech")
    for start, end in scan_windows(duration):
        candidates = []
        for track in ("system", "microphone"):
            checkpoint()
            if not any(row["start_seconds"] < end and row["end_seconds"] > start for row in tracks[track]):
                continue
            try:
                signal, covered, _, _ = window_pcm(session, tracks[track], start, end)
            except (OSError, ValueError, wave.Error, EOFError, KeyError, TypeError) as exc:
                raise ProbeFailure("invalid_audio") from exc
            if not signal.any():
                continue
            clip = speech_clip(signal, covered, _probabilities(vad, signal, 1.0, interface))
            if clip is None:
                continue
            checkpoint()
            if engine is None:
                engine = classifier(model_path, labels_path)
            candidate = classify(engine, *clip)
            checkpoint()
            if candidate["state"] == "detected":
                candidates.append(candidate)
            else:
                result = candidate
        if candidates:
            if len({entry["language"] for entry in candidates}) != 1:
                return unresolved("conflicting_languages")
            return max(candidates, key=lambda entry: entry["confidence"])
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--session", type=Path, required=True)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--cancel-file", type=Path)
    args = parser.parse_args()
    deadline = time.monotonic() + 48

    def checkpoint():
        if args.cancel_file and args.cancel_file.exists():
            raise ProbeFailure("cancelled")
        if time.monotonic() >= deadline:
            raise ProbeFailure("timeout")

    disable_network()
    try:
        checkpoint()
        import onnxruntime as ort
        ort.disable_telemetry_events()
        config = json.loads(args.config.read_text(encoding="utf-8-sig"))
        result = detect(config, args.session, checkpoint)
        checkpoint()
    except ProbeFailure as exc:
        result = unresolved(str(exc))
    except Exception:
        result = unresolved("runtime_unavailable")
    print(json.dumps(result, allow_nan=False), flush=True)


if __name__ == "__main__":
    main()
