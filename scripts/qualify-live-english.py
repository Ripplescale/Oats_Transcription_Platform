"""Opt-in check of the preview recognizer on two overlapping speech tracks.

Requires the preview Python environment and FFmpeg. Downloads seven short
public samples for testing, checks hashes in memory and blocks networking
before loading the decoder. Prints aggregate scores, no text or audio.
Use the generated-voice test to measure elapsed time under continuous load.

Public sources and licenses
  Google FLEURS, Conneau et al. (2022), English en_us test, CC BY 4.0.
  https://huggingface.co/datasets/google/fleurs
  https://creativecommons.org/licenses/by/4.0/
  Mozilla Common Voice Corpus v21, Indian-accent English subset, CC0.
  https://huggingface.co/datasets/Nishanth0408/commonvoice-indian_accent
  https://creativecommons.org/publicdomain/zero/1.0/
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import unicodedata
from urllib.parse import urlencode, urlparse
from urllib.request import Request, urlopen

import numpy as np

RATE = 16000
ROOT = "https://huggingface.co/datasets/google/fleurs/resolve/main/data/en_us/"
VIEWER = "https://datasets-server.huggingface.co/first-rows?"
INDIAN = "Nishanth0408/commonvoice-indian_accent"
# key, filename/row, source audio SHA-256, reference text SHA-256
FLEURS = [
    (1904, "1003119935936341070.wav",
     "33aca50159ec2e3cbcc894eb26faa916d6badb1b49fb75994973561540a7f012",
     "94ac868ffec4f7c70ed84e34efdb3d7e5a728d7efcbe9342dda4342e32583365"),
    (1675, "10052240106321793346.wav",
     "7603cae3294309ef70d234180cefccc3b13865ee525262228a636069b9b62841",
     "78c17c59439ff7b484261f19ff7d1d49f854910035fe3b0b922297037ae285ee"),
    (1950, "10167324587744183095.wav",
     "260bdd1a15e1d35bcc5d91667516ca3bc659285e10f94872182715bcd7880398",
     "a132e2716cc6e5a3377e67e97fef5c1a09b0bf08fa3fdb15b1ae9e9532e13bb5"),
]
COMMON_VOICE = [
    (0, 0,
     "81f104a1ce4fe3d52cb682c8fd244f0c0276405f65d6ec8646816e7984327079",
     "eccf3f99c805aa791873f1f2c0b676feec1185ccc380c9c99bf4329c25e02f19"),
    (1, 1,
     "4917a6059679d884ca59cc5224bc8f72822fc296a9e1f929a53f2606d75d817c",
     "4b67bebf4b8574f05e2de4a943c04f93e7b17933a391470bb20d100d5b97065a"),
    (2, 2,
     "ccda39cf5829726fa6d8e7895cfd713671500868f3d86caff5edaf5ea8a38b0e",
     "b3369294ae76cc4f1740967a37e1c7205d24b1db301eadec9c434acbfa175d78"),
    (3, 3,
     "acb748f69e0388cd652719b6eba96e05203ec96b887d0df5acedb9728c8ad2f5",
     "99851bc0236f1d6d42575989f2494eec1287ccd673c074070217f5dbfba78be8"),
]
HOSTS = {"datasets-server.huggingface.co", "huggingface.co", "cdn.huggingface.co",
         "assets.huggingface.co", "cdn-lfs.huggingface.co", "cdn-lfs.hf.co"}


def read_url(url, limit=2_000_000, partial=False):
    parsed = urlparse(url)
    if parsed.scheme != "https" or parsed.hostname not in HOSTS:
        raise ValueError("Unrecognized fixture host")
    headers = {"Range": f"bytes=0-{limit - 1}"} if partial else {}
    with urlopen(Request(url, headers=headers), timeout=30) as response:
        value = response.read(limit if partial else limit + 1)
    if len(value) > limit:
        raise ValueError("Unexpected fixture size")
    return value


def load_fixtures(ffmpeg):
    fixtures = {}

    def add(label, record, payload, ref):
        _, _, audio_hash, text_hash = record
        if hashlib.sha256(payload).hexdigest() != audio_hash:
            raise ValueError(f"Changed audio for {label}")
        if hashlib.sha256(ref.encode("utf-8")).hexdigest() != text_hash:
            raise ValueError(f"Changed reference for {label}")
        argv = [ffmpeg, "-nostdin", "-loglevel", "error", "-protocol_whitelist", "pipe",
                "-i", "pipe:0", "-ar", "16000", "-ac", "1", "-t", "15",
                "-f", "s16le", "pipe:1"]
        pcm = subprocess.run(argv, input=payload, stdout=subprocess.PIPE, check=True, timeout=20).stdout
        samples = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768
        if not 2 * RATE <= len(samples) < 15 * RATE:
            raise ValueError("Unexpected audio duration")
        fixtures[label] = (ref, samples)

    table = read_url(ROOT + "test.tsv").decode("utf-8")
    refs = {r[1]: (r[0], r[3]) for r in csv.reader(
        table.splitlines(), delimiter="\t", quoting=csv.QUOTE_NONE) if len(r) >= 4}
    # Only the first three MB of this public archive are needed. Read only the selected bytes in memory.
    prefix = read_url(ROOT + "audio/test.tar.gz", 3_000_000, partial=True)
    pending = {item[1]: item for item in FLEURS}
    with tarfile.open(mode="r|gz", fileobj=io.BytesIO(prefix)) as archive:
        for member in archive:
            filename = Path(member.name).name
            if filename not in pending or not member.isfile() or member.size > 1_000_000:
                continue
            record = pending.pop(filename)
            if refs[filename][0] != str(record[0]):
                raise ValueError("Changed FLEURS row")
            with archive.extractfile(member) as payload:
                add("en_us/" + str(record[0]), record, payload.read(), refs[filename][1])
            if not pending:
                break
    if pending:
        raise ValueError("Archive prefix did not contain all designated FLEURS clips")
    query = urlencode({"dataset": INDIAN, "config": "default", "split": "train"})
    rows = json.loads(read_url(VIEWER + query, 4_000_000))["rows"]
    indexed = {row["row_idx"]: row["row"] for row in rows}
    for record in COMMON_VOICE:
        row = indexed[record[1]]
        audio = row["audio"]
        option = next((x for x in audio if "wav" in x["type"]), audio[0])
        add("cv_india/" + str(record[0]), record, read_url(option["src"]), row["sentence"])
    return fixtures


def normalized(s):
    text = unicodedata.normalize("NFC", s.lower())
    return "".join(c if unicodedata.category(c)[0] in "LMN" else " " for c in text).split()


def edits(reference, hypothesis):
    ref, hyp = normalized(reference), normalized(hypothesis)
    row = list(range(len(hyp) + 1))
    for i, x in enumerate(ref):
        new = [i + 1]
        for j, y in enumerate(hyp):
            new.append(min(row[j] + (x != y), row[j + 1] + 1, new[-1] + 1))
        row = new
    return row[-1], len(ref)


def replay(decoder, names, clips):
    from sttbench.live_stream import Track
    tracks = [Track("microphone", 0.), Track("system", 0.)]
    text = [[], []]
    for offset in range(0, max(len(clips[name][1]) for name in names), RATE):
        pending = []
        for i, name in enumerate(names):
            pcm = clips[name][1]
            frame = pcm[offset:offset + RATE]
            if not len(frame):
                continue
            track = tracks[i]
            track.feed(decoder, (offset + len(frame)) / RATE,
                       (frame, np.ones(len(frame), dtype=bool), [], 0))
            if offset + len(frame) == len(pcm):
                track.close()
            pending.append(track)
        decoder.decode(pending, lambda: True)
        for i, track in enumerate(tracks):
            if track.closing:
                text[i].append(track.visible_text())
                tracks[i] = Track(track.name, track.end)
    return [" ".join(phrases).strip() for phrases in text]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--english", type=Path, help="Override the model location for development")
    parser.add_argument("--lab", type=Path, help="Override the worker source for development")
    parser.add_argument("--ffmpeg", default=shutil.which("ffmpeg"))
    args = parser.parse_args()
    if not args.ffmpeg:
        parser.error("Provide a local FFmpeg executable")
    clips = load_fixtures(args.ffmpeg)
    config = json.loads(args.config.read_text(encoding="utf-8-sig"))
    lab = args.lab.resolve() if args.lab else Path(config["worker_script"]).resolve().parent
    sys.path.insert(0, str(lab))
    from sttbench.local_worker import disable_network
    from sttbench import live_english, live_stream
    disable_network()
    options = live_english.options(args.english or config["preview_english_path"])
    detector = config["speech_gate"]
    decoder = live_stream.Decoder(live_english.SPEC, {**options, "speech_gate": detector})
    controls = {"silence": ("", np.zeros(9 * RATE, dtype=np.float32)),
                "hum": ("", (.003 * np.sin(np.arange(9 * RATE) * 2 * np.pi * 110 / RATE)).astype("float32")),
                "noise": ("", np.random.default_rng(2026).normal(0, .001, 9 * RATE).astype("float32"))}
    for assisted in (False, True):
        decoder.quiet = live_stream.QuietSpeech(detector if assisted else None)
        for corpus in ("en_us", "cv_india"):
            labels = [name for name in clips if name.startswith(corpus + "/")]
            first, changed = {}, set()
            # Pair each clip twice. Score its first pass only and report
            # sensitivity to a different paired track separately.
            for i, label in enumerate(labels):
                names = [label, labels[(i + 1) % len(labels)]]
                for name, text in zip(names, replay(decoder, names, clips)):
                    if text != first.setdefault(name, text):
                        changed.add(name)
            counts = [edits(clips[name][0], hyp) for name, hyp in first.items()]
            errors, words = map(sum, zip(*counts))
            print(json.dumps(dict(corpus=corpus, assisted=assisted, errors=errors, words=words,
                                 blank=sum(not text for text in first.values()),
                                 changed_across_pairs=len(changed))), flush=True)
        if assisted and decoder.quiet.disabled:
            raise RuntimeError("The verified speech detector is unavailable")
        for pair in [("silence", "hum"), ("noise", "silence")]:
            if any(replay(decoder, pair, controls)):
                raise RuntimeError(f"Unexpected text on a quiet control in {pair}")
        print("Quiet controls passed", flush=True)


if __name__ == "__main__":
    main()
