"""Offline language detection over committed recording audio, once or over JSONL."""
from __future__ import annotations

import argparse
import hashlib
from importlib import import_module
import json
import math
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


def speech_span(signal, covered, probabilities):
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
    if first is None:
        return None
    return max(0, first - 2 * FRAME_SAMPLES), last, voiced_samples / RATE


def scan_windows(duration):
    # Cover the beginning, middle and end on long or imported recordings. A
    # long silent introduction must not permanently mask later committed speech.
    if duration <= WINDOW_SECONDS:
        return [(0, duration)]
    starts = [0, max(0, (duration - WINDOW_SECONDS) / 2), duration - WINDOW_SECONDS]
    return [(start, start + WINDOW_SECONDS) for start in dict.fromkeys(starts)]


def snapshot(session):
    if not (session / "timeline.jsonl").is_file():
        return {}, False, 0
    try:
        tracks, finalized, _, _ = journal_snapshot(session)
    except (OSError, KeyError, TypeError, ValueError) as exc:
        raise ProbeFailure("invalid_audio") from exc
    duration = max((row["end_seconds"] for rows in tracks.values() for row in rows), default=0)
    return tracks, finalized, duration


def load_models(config, *, preload):
    settings = config.get("language_detection") or {}
    model_path = local_asset(settings.get("model_path"))
    labels_path = local_asset(settings.get("labels_path"))
    vad_path = local_asset((config.get("speech_gate") or {}).get("model_path"))
    verify(vad_path, VAD_SHA256)
    vad, interface, _ = _load_session(str(vad_path), VAD_SHA256, vad_path.stat().st_mtime_ns,
                                      vad_path.stat().st_size)
    engine = classifier(model_path, labels_path) if preload else None

    def get_engine():
        nonlocal engine
        if engine is None:
            engine = classifier(model_path, labels_path)
        return engine

    return vad, interface, get_engine


def analyze_window(session, tracks, start, end, models, checkpoint):
    vad, interface, get_engine = models
    candidates = []
    result = unresolved("insufficient_speech")
    latest_voice = None
    for track in ("system", "microphone"):
        checkpoint()
        if not any(row["start_seconds"] < end and row["end_seconds"] > start for row in tracks[track]):
            continue
        try:
            signal, covered, _, _ = window_pcm(session, tracks[track], start, end)
        except (OSError, ValueError, wave.Error, EOFError, KeyError, TypeError) as exc:
            raise ProbeFailure("invalid_audio") from exc
        checkpoint()
        if not signal.any():
            continue
        span = speech_span(signal, covered, _probabilities(vad, signal, 1.0, interface))
        checkpoint()
        if span is None:
            continue
        first, last, voiced_seconds = span
        clip_end = min(end, start + last / RATE)
        latest_voice = clip_end if latest_voice is None else max(latest_voice, clip_end)
        if voiced_seconds < MIN_VOICED_SECONDS:
            continue
        candidate = classify(get_engine(), signal[first:last], voiced_seconds)
        checkpoint()
        if candidate["state"] == "detected":
            candidates.append((candidate, start + first / RATE, clip_end))
        else:
            result = candidate
    if candidates:
        if len({entry[0]["language"] for entry in candidates}) != 1:
            result = unresolved("conflicting_languages")
        else:
            best, first, last = max(candidates, key=lambda entry: entry[0]["confidence"])
            return best, first, last, latest_voice
    return result, start, end, latest_voice


def detect(config, session, checkpoint):
    """Preserve the one-shot first/middle/last policy, including lazy AmberNet loading."""
    checkpoint()
    tracks, _, duration = snapshot(session)
    if duration < MIN_VOICED_SECONDS:
        return unresolved("insufficient_speech")
    models = load_models(config, preload=False)
    result = unresolved("insufficient_speech")
    for start, end in scan_windows(duration):
        candidate, _, _, _ = analyze_window(session, tracks, start, end, models, checkpoint)
        if candidate.get("reason") != "insufficient_speech":
            result = candidate
        if candidate["state"] == "detected" or candidate.get("reason") == "conflicting_languages":
            break
    return result


def fresh_probe(session, cursor, models, checkpoint):
    """Inspect at most 12 seconds past the caller's exclusive consumed frontier."""
    checkpoint()
    tracks, finalized, duration = snapshot(session)
    end = max(cursor, min(duration, cursor + WINDOW_SECONDS))
    if end - cursor < MIN_VOICED_SECONDS:
        return {**unresolved("insufficient_speech"), "start_seconds": cursor,
                "end_seconds": end, "next_cursor_seconds": cursor}
    result, start, clip_end, latest_voice = analyze_window(session, tracks, cursor, end, models, checkpoint)
    checkpoint()
    advance = end
    if result.get("reason") == "insufficient_speech" and latest_voice is not None and not (finalized and end == duration):
        if end - cursor < WINDOW_SECONDS:
            # Preserve the entire short window, including Silero's onset context.
            advance = cursor
        elif latest_voice > end - MIN_VOICED_SECONDS:
            # Old sparse speech expires, but speech straddling this window may continue.
            advance = end - MIN_VOICED_SECONDS
    return {**result, "start_seconds": start, "end_seconds": clip_end, "next_cursor_seconds": advance}


def make_checkpoint(cancel_file):
    deadline = time.monotonic() + 48

    def checkpoint():
        if cancel_file and cancel_file.exists():
            raise ProbeFailure("cancelled")
        if time.monotonic() >= deadline:
            raise ProbeFailure("timeout")

    return checkpoint


def local_request_path(value):
    if not isinstance(value, str) or "\x00" in value:
        raise ProbeFailure("invalid_request")
    path = Path(value)
    if not path.is_absolute():
        raise ProbeFailure("invalid_request")
    if value.replace("\\", "/").startswith("//"):
        # Windows canonicalization may add a verbatim prefix to a local drive.
        drive = path.drive.removeprefix("\\\\?\\")
        if not (len(drive) == 2 and drive[1] == ":" and drive[0].isascii() and drive[0].isalpha()):
            raise ProbeFailure("invalid_request")
    return path


def early_confirmation(raw, cursor, target):
    """Only consume a short live window if it strongly confirms the pending route.

    A failed preview has no vote. Reuse its audio in the normal check, which
    can run as soon as the next chunk arrives. A late worker may already have
    a full window, in which case the ordinary evidence rules apply.
    """
    width = raw["next_cursor_seconds"] - cursor
    if width >= 4:
        return raw
    language = raw.get("language")
    if language in ("hi", "en"):
        language = "hinglish"
    # A short sample is more vulnerable to confusion between languages.
    # Require near-continuous speech and more confidence than a full window.
    if (raw["state"] == "detected" and language == target and width >= 3
            and raw["confidence"] >= .99 and raw["margin"] >= .70
            and raw["voiced_seconds"] >= .9 * width - 1e-9):
        return raw
    contrary = (raw.get("reason") == "conflicting_languages"
                or (raw["state"] == "detected" and language != target
                    and raw["confidence"] >= .95 and raw["margin"] >= .25
                    and raw["voiced_seconds"] >= MIN_VOICED_SECONDS))
    return {**unresolved("conflicting_languages" if contrary else "low_confidence"),
            "start_seconds": cursor, "end_seconds": cursor, "next_cursor_seconds": cursor}


def confirmation_tail(raw, cursor, active):
    """Close the ordinary polling interval after an early switch without voting.

    Only inspect fresh audio. Don't move every later check earlier just because
    one confirmation was fast. Reserve contrary speech for a full check.
    """
    end = max(raw["end_seconds"], raw["next_cursor_seconds"])
    if end - cursor >= 4:
        return raw
    label = raw.get("language")
    if label in ("hi", "en"):
        label = "hinglish"
    contrary = raw.get("reason") == "conflicting_languages" or (label and label != active)
    if contrary:
        end = cursor
    return {**unresolved("conflicting_languages" if contrary else "insufficient_speech"),
            "start_seconds": cursor, "end_seconds": end, "next_cursor_seconds": end}


def return_pair(session, cursor, floor, available, models, checkpoint):
    """Verify a possible return at a speech pause using two disjoint five-second clips.

    The provisional vote triggers this check and is discarded if the pair succeeds.
    No search over splits or scores. Use the first second-long pause near the vote.
    """
    import numpy as np

    tracks, _, duration = snapshot(session)
    left = max(floor, cursor - 12)
    right = min(duration, available, cursor + 6)
    if right - floor < 11 or right <= cursor:
        return None
    vad, interface, engine = models
    speech = []
    for track in ("system", "microphone"):
        if not any(r["start_seconds"] < right and r["end_seconds"] > left for r in tracks[track]):
            continue
        checkpoint()
        signal, covered, _, _ = window_pcm(session, tracks[track], left, right)
        if not signal.any():
            continue
        probs = _probabilities(vad, signal, 1.0, interface)
        mask = (np.repeat(np.asarray(probs) >= .5, FRAME_SAMPLES)[:len(signal)]
                & covered)
        # Don't arbitrate overlapping conversations with a second pass.
        if np.count_nonzero(mask) >= RATE // 2:
            speech.append((signal, covered, probs))
    if len(speech) != 1:
        return None
    signal, covered, probs = speech[0]
    last = None
    for i, probability in enumerate(probs):
        if probability >= .5:
            last = min(len(signal), (i + 1) * FRAME_SAMPLES)
        elif (last is not None and min(len(signal), (i + 1) * FRAME_SAMPLES) - last >= RATE
              and left + last / RATE >= cursor - 1):
            break
    else:
        return None
    if last < 10 * RATE or left + last / RATE - 10 < floor:
        return None
    votes = []
    for offset in (last - 10 * RATE, last - 5 * RATE):
        checkpoint()
        clip = signal[offset:offset + 5 * RATE]
        span = speech_span(clip, covered[offset:offset + 5 * RATE],
                           _probabilities(vad, clip, 1.0, interface))
        if span is None or span[2] < 2.5:
            return None
        a, b, voiced = span
        checkpoint()
        vote = classify(engine(), clip[a:b], voiced)
        if (vote.get("language") not in ("hi", "en") or vote["confidence"] < .95
                or vote["margin"] < .25):
            return None
        votes.append({**vote, "start_seconds": left + (offset + a) / RATE,
                      "end_seconds": left + (offset + b) / RATE})
    checkpoint()
    if (votes[0]["start_seconds"] >= cursor or votes[1]["end_seconds"] < cursor - 1.5
            or available - votes[0]["end_seconds"] > WINDOW_SECONDS):
        return None
    return votes


def check_return(session, cursor, floor, raw, result, models, checkpoint):
    """A failed follow-up can replace one pending vote, never supplement it."""
    if (result["state"] != "unresolved" or raw.get("reason") not in
            ("low_confidence", "insufficient_speech")):
        return result
    end = max(raw["next_cursor_seconds"], raw["end_seconds"])
    if not 2 <= end - cursor <= 6:
        return result
    votes = return_pair(session, cursor, floor, end, models, checkpoint)
    if votes is None:
        return result
    return {**result, "return_pair": votes, "next_cursor_seconds": end}


def handle_request(line, models):
    request_id = None
    cursor = 0.0
    try:
        try:
            request = json.loads(line)
        except (ValueError, RecursionError) as exc:
            raise ProbeFailure("invalid_request") from exc
        if not isinstance(request, dict) or not isinstance(request.get("id"), str) or not request["id"]:
            raise ProbeFailure("invalid_request")
        request_id = request["id"]
        position = request.get("cursor_seconds")
        if type(position) not in (int, float) or not 0 <= position <= sys.maxsize or not math.isfinite(position):
            raise ProbeFailure("invalid_request")
        cursor = float(position)
        session = local_request_path(request.get("session"))
        cancel = request.get("cancel_file")
        checkpoint = make_checkpoint(local_request_path(cancel) if cancel is not None else None)
        target = request.get("early_confirmation")
        tail = request.get("confirmation_tail")
        if ((target is not None and tail is not None) or any(
                value is not None and (not isinstance(value, str) or not value)
                for value in (target, tail))):
            raise ProbeFailure("invalid_request")
        floor = request.get("return_floor")
        if floor is not None and (type(floor) not in (float, int) or not 0 <= floor < cursor
                                  or tail is not None or target not in (None, "hinglish")):
            raise ProbeFailure("invalid_request")
        raw = result = fresh_probe(session, cursor, models, checkpoint)
        if target is not None:
            result = early_confirmation(result, cursor, target)
        elif tail is not None:
            result = confirmation_tail(result, cursor, tail)
        if floor is not None:
            result = check_return(session, cursor, floor, raw, result, models, checkpoint)
        checkpoint()
        return {"id": request_id, **result}
    except ProbeFailure as exc:
        result = unresolved(str(exc))
    except Exception:
        result = unresolved("runtime_unavailable")
    return {"id": request_id, **result, "start_seconds": cursor, "end_seconds": cursor,
            "next_cursor_seconds": cursor}


def serve(config, requests, emit):
    # window_pcm uses SciPy even for 16 kHz chunks. Load it before the first request.
    import_module("scipy.signal")
    models = load_models(config, preload=True)
    emit({"state": "ready"})
    for line in requests:
        emit(handle_request(line, models))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--session", type=Path)
    mode.add_argument("--serve", action="store_true")
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--cancel-file", type=Path)
    args = parser.parse_args()
    if args.serve and args.cancel_file:
        parser.error("--serve accepts a per-request cancel_file")

    def emit(result):
        print(json.dumps(result, allow_nan=False, separators=(",", ":")), flush=True)

    disable_network()
    try:
        checkpoint = make_checkpoint(args.cancel_file)
        checkpoint()
        import onnxruntime as ort
        ort.disable_telemetry_events()
        config = json.loads(args.config.read_text(encoding="utf-8-sig"))
        if args.serve:
            serve(config, sys.stdin.buffer, emit)
            return
        result = detect(config, args.session, checkpoint)
        checkpoint()
    except ProbeFailure as exc:
        result = unresolved(str(exc))
    except Exception:
        result = unresolved("runtime_unavailable")
    emit(result)


if __name__ == "__main__":
    main()
