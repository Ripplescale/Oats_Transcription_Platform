"""Prepare only the pinned Trelis source and non-private speech for disposable CI jobs."""
import csv
import io
import tarfile
import platform
import struct
import subprocess
from urllib.parse import urlencode
import hashlib
import json
import os
from pathlib import Path
import runpy
import sys
import wave

HERE = Path(__file__).resolve().parent
LAB = HERE.parents[1] / "stt_lab"
sys.path.insert(0, str(LAB / "tools"))
REVISION = "eab1188fd2d0e91f2584229b32b3bfe1901c896c"
# Google FLEURS, Conneau et al. 2022, Hindi test, CC BY 4.0.
# https://huggingface.co/datasets/google/fleurs  https://creativecommons.org/licenses/by/4.0/
HINDI = [
    (1766, "10011266027513218401.wav",
     "217f3abbd8e9cd3767d6e8b87d49fbf82421fc920a103de026b4586d7e644dc5",
     "121762e001e94e3db4c53ee252f44f328ea6dffe538646b9fb225c3394187bde"),
    (1778, "10027305580492162464.wav",
     "e15385240ea707ea4edfce9db06808efc73658090d132015b8baee99514e2f30",
     "99827044a3e93a7eba797066a27ca715cb2311b6d9441e91b71879b5ab0d5241"),
]
# Google FLEURS Tamil test, same source and licence as the Hindi samples.
TAMIL = [
    (1792, "10015420708072669120.wav",
     "449d0c9516dc1cf0d5082f0ffdb744b858dd0bb67033e2c02a13ea989987b439",
     "3945fc7445f9840b92ccfdd1f9753a772f88e6d7063d8b376c90aae23211ea6f"),
    (1891, "10072217146537983584.wav",
     "b2ec2dd1f835acc101cb09ad16458fea1bbd8132ad208c38b7757e2fd1d40a88",
     "f91659bea42a27dc19c6b803cfb337c57e7354431630196fc0896503c54c8753"),
    (1771, "10151944176129497809.wav",
     "3d82f155f2e3ae24c69809083c36d86da5bba15139a7e0d386607a9d929a92b3",
     "1822266babadff5a6e21cd785313cb2df4bfb8d9c2ae46898d509a5f07611774"),
    (1800, "10170056955437280049.wav",
     "0162731daabe23ed5b3c472b60be0103cbd4febf11800da4122f7bc0c6ecdefa",
     "02a79883b5b76a36e016112cebb33186947c44b42969b60d8ca09416de0ba83a"),
]


def source(root):
    import model_assets
    spec = model_assets.load_spec("trelis")
    if (spec["repo_id"], spec["source_revision"]) != ("Trelis/whisper-hinglish-preview", REVISION):
        raise ValueError("Unexpected model")
    path = Path(model_assets.fetch("trelis", lab_root=root)["artifact_path"])
    print("Checked Trelis revision", path.name, flush=True)


def fixtures(root, live_auto=False):
    import numpy as np
    # Keep the original checksums, licensing, decoder and text normalization.
    public = runpy.run_path(str(HERE.parent / "qualify-live-english.py"))
    def digest(data):
        return hashlib.sha256(data).hexdigest()
    en, hi, ta = {}, {}, {}
    read_url = public["read_url"]

    def checked(record, data, text):
        if digest(data) != record[2] or digest(text.encode()) != record[3]:
            raise ValueError("Public reference changed")
        if data.startswith(b"RIFF"):
            # These pinned files are mono float32 16 kHz. FFmpeg rounds
            # half samples differently on ARM. Specify one rounding policy.
            if (data[50:54] != b"data" or struct.unpack_from("<HHI", data, 20) != (3, 1, 16000)
                    or struct.unpack_from("<I", data, 54)[0] != len(data)-58):
                raise ValueError("Unexpected FLEURS WAV layout")
            samples = np.frombuffer(data, dtype="<f4", offset=58)
            return text, np.clip(samples, -1, 32767/32768)
        # The four Common Voice MP3s use a fixed-point decoder on every host.
        import imageio_ffmpeg
        ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
        pcm = subprocess.run([ffmpeg, "-nostdin", "-loglevel", "error", "-cpuflags", "0",
                              "-protocol_whitelist", "pipe", "-flags", "+bitexact", "-c:a", "mp3",
                              "-i", "pipe:0", "-ac", "1", "-af", "aresample=16000:tsf=s16p",
                              "-f", "s16le", "pipe:1"], input=data, capture_output=True,
                             check=True, timeout=20).stdout
        return text, np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768

    groups = [("en_us", public["FLEURS"], en), ("hi_in", HINDI, hi)]
    if live_auto:
        groups.append(("ta_in", TAMIL, ta))
    for lang, entries, result in groups:
        url = public["ROOT"].replace("en_us", lang)
        refs = {row[1]: row for row in csv.reader(read_url(url+"test.tsv").decode().splitlines(),
                delimiter="\t", quoting=csv.QUOTE_NONE) if len(row) >= 4}
        prefix = read_url(url+"audio/test.tar.gz", 4_000_000, partial=True)
        needed = {entry[1]: entry for entry in entries}
        with tarfile.open(mode="r|gz", fileobj=io.BytesIO(prefix)) as archive:
            for item in archive:
                name = Path(item.name).name
                if name not in needed or not item.isfile() or item.size > 1_000_000:
                    continue
                entry = needed.pop(name)
                key = str(entry[0])
                if key != refs[name][0]:
                    raise ValueError("FLEURS index changed")
                result[lang+"/"+key] = checked(entry, archive.extractfile(item).read(), refs[name][3])
                if not needed:
                    break
        if needed:
            raise ValueError("Incomplete FLEURS test set")
    if live_auto:
        # Two simultaneous tracks in each section. Change clip order per track.
        # This is a stress test made from public read speech, not a meeting.
        for i, track in enumerate(("microphone", "system")):
            def section(group, seconds):
                clips = [group[key][1] for key in sorted(group)]
                data = np.concatenate(clips[i:] + clips[:i])
                return np.resize(data, 16000 * seconds)
            pcm = np.concatenate([section(hi, 10), section(en, 10), section(ta, 40),
                                  section(hi, 20), section(en, 20)])
            data = np.rint(pcm * 32768).astype("<i2").tobytes()
            (root / f"live-auto-{track}.pcm").write_bytes(data)
            print("Live Auto test PCM", track, len(data) / 32000, digest(data))
        return
    query = urlencode({"dataset": public["INDIAN"], "config": "default", "split": "train"})
    rows = json.loads(read_url(public["VIEWER"]+query, 4_000_000))["rows"]
    by_id = {row["row_idx"]: row["row"] for row in rows}
    for entry in public["COMMON_VOICE"]:
        row = by_id[entry[1]]
        audio = row["audio"]
        source = next((x for x in audio if "wav" in x["type"]), audio[0])["src"]
        en["cv_india/"+str(entry[0])] = checked(entry, read_url(source), row["sentence"])
    if len(en) != 7 or len(hi) != 2:
        raise ValueError("Incomplete public test set")
    # The first two ten-second clips are used
    # for paired throughput, with no silence skipping or dropped words.
    clips = []
    def add(name, language, text, pcm):
        if len(pcm) > 30 * 16000:
            raise ValueError("Clip too long")
        data = np.rint(pcm * 32768).astype("<i2").tobytes()
        data = data.ljust(10 * 32000, b"\0")
        idx = len(clips)
        with wave.open(str(root / f"{idx}.wav"), "wb") as out:
            out.setparams((1, 2, 16000, 0, "NONE", ""))
            out.writeframes(data)
        clips.append(dict(name=name, language=language, seconds=len(data)/32000,
                          reference=text, pcm_sha256=hashlib.sha256(data).hexdigest()))
    for name in sorted(en):
        add(name, "english", *en[name])
    for name in sorted(hi):
        add(name, "hindi", *hi[name])
    # This checks mixed-script prompting. It is not a natural code-switched call.
    first = min(hi.values(), key=lambda pair: len(pair[1]))
    second = min(en.values(), key=lambda pair: len(pair[1]))
    add("joined/hi_en", "hinglish", first[0]+" "+second[0],
        np.concatenate([first[1], np.zeros(4000, dtype=np.float32), second[1]]))
    (root / "clips.json").write_text(json.dumps(clips), encoding="utf-8")
    print("Prepared public clips", [(c["name"], c["seconds"], c["pcm_sha256"][:12]) for c in clips])


def convert(root):
    import torch
    torch.set_num_threads(1)
    torch.set_num_interop_threads(1)
    import ctranslate2
    from transformers import AutoTokenizer
    path = root / "models" / "trelis" / REVISION
    tok = AutoTokenizer.from_pretrained(str(path), local_files_only=True, trust_remote_code=False)
    if tok.encode("<|mixedcode|>", add_special_tokens=False) != [51866]:
        raise ValueError("Custom prompt mismatch")
    # The Intel Mac PyTorch build faults while converting the initial shard
    # directly to half precision. Retain the source precision on that host.
    intel_mac = sys.platform == "darwin" and platform.machine() == "x86_64"
    conv = ctranslate2.converters.TransformersConverter(
        str(path), load_as_float16=not intel_mac, trust_remote_code=False)
    conv.convert(str(root / "ct2"), quantization="int8_float32")
    print("Converted the same Trelis checkpoint, no second recognizer")


if __name__ == "__main__":
    base = Path(os.environ["RUNNER_TEMP"]) / "trelis-probe"
    base.mkdir(exist_ok=True)
    {"source": source, "fixtures": fixtures, "convert": convert,
     "live-auto": lambda root: fixtures(root, live_auto=True)}[sys.argv[1]](base)
