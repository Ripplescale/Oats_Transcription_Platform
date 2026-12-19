"""Compare ordinary and pause-based Hinglish evidence on one local WAV excerpt.

This is a detector check on a pending vote. It does not run an ASR model or
simulate the recording UI. No audio or model weights are downloaded.
"""
import argparse
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import wave

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from sttbench import recording_language as detector


def write_chunk(folder, source, start, end):
    path = folder / "sample.wav"
    count = (end - start) * detector.RATE
    with wave.open(str(source), "rb") as audio:
        if audio.getparams()[:3] != (1, 2, detector.RATE):
            raise ValueError("Expected 16 kHz, mono PCM16 WAV")
        audio.setpos(start * detector.RATE)
        samples = audio.readframes(count)
    if len(samples) != count * 2:
        raise ValueError("The requested interval extends past the recording")
    with wave.open(str(path), "wb") as target:
        target.setparams((1, 2, detector.RATE, 0, "NONE", "not compressed"))
        target.writeframes(samples)
    row = dict(kind="audio_chunk", track="system", sequence=0,
               sample_count=count, sample_rate=detector.RATE,
               start_seconds=start, end_seconds=end, file=path.name,
               sha256=hashlib.sha256(path.read_bytes()).hexdigest())
    (folder / "timeline.jsonl").write_text(json.dumps(row) + "\n", encoding="utf8")


def compare(args, models, folder):
    cursor = args.cursor
    floor = cursor - 2 * args.window
    if floor < 0:
        raise ValueError("Include two complete windows before the cursor")

    def check(start, stop, **extra):
        write_chunk(folder, args.audio, floor, stop)
        request = dict(id="audit", session=str(folder), cursor_seconds=start, **extra)
        response = detector.handle_request(json.dumps(request), models)
        if response.get("reason") not in (None, "low_confidence", "insufficient_speech",
                                           "conflicting_languages"):
            raise ValueError(response["reason"])
        return response

    previous = check(floor, cursor - args.window)
    trigger = check(cursor - args.window, cursor)
    if (previous.get("reason") != "low_confidence"
            or trigger.get("language") not in ("hi", "en")
            or trigger["confidence"] < .98 or trigger["margin"] < .25
            or trigger["voiced_seconds"] < 2):
        return dict(eligible=False, previous=previous, trigger=trigger)
    opts = {"early_confirmation": "hinglish"} if args.followup == 3 else {}
    old = check(cursor, cursor + args.followup, **opts)
    new = check(cursor, cursor + args.followup, return_floor=floor, **opts)
    if "return_pair" in new:
        left, right = new["return_pair"]
        assert floor <= left["start_seconds"] < left["end_seconds"] <= right["start_seconds"]
        assert right["start_seconds"] < right["end_seconds"] <= cursor + args.followup
        assert all(vote["confidence"] >= .95 and vote["margin"] >= .25
                   and vote["voiced_seconds"] >= 2.5 for vote in (left, right))
    return dict(eligible=True, previous=previous, trigger=trigger, ordinary=old, revised=new)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("audio", type=Path)
    parser.add_argument("--runtime", type=Path, required=True, help="Oats runtime.json")
    parser.add_argument("--cursor", type=int, required=True, help="End of first strong vote in seconds")
    parser.add_argument("--window", type=int, choices=(5, 6), default=6)
    parser.add_argument("--followup", type=int, choices=(3, 5, 6), default=3)
    args = parser.parse_args()
    detector.disable_network()
    config = json.loads(args.runtime.read_text(encoding="utf-8-sig"))
    assets = args.runtime.resolve().parent / "lab" / "models" / "ambernet" / detector.MODEL_SHA256
    config["language_detection"] = dict(model_path=str(assets / "ambernet.onnx"),
                                        labels_path=str(assets / "config.json"))
    models = detector.load_models(config, preload=True)
    with tempfile.TemporaryDirectory() as tmp:
        print(json.dumps(compare(args, models, Path(tmp)), indent=2))


if __name__ == "__main__":
    main()
