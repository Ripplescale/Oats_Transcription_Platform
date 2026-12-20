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


def source(root):
    import model_assets
    spec = model_assets.load_spec("trelis")
    if (spec["repo_id"], spec["source_revision"]) != ("Trelis/whisper-hinglish-preview", REVISION):
        raise ValueError("Unexpected model")
    path = Path(model_assets.fetch("trelis", lab_root=root)["artifact_path"])
    print("Checked Trelis revision", path.name, flush=True)


def fixtures(root):
    import numpy as np
    import imageio_ffmpeg
    # Keep the original checksums, licensing, decoder and text normalization.
    public = runpy.run_path(str(HERE.parent / "qualify-live-english.py"))
    def digest(data):
        return hashlib.sha256(data).hexdigest()
    ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
    en, hi = {}, {}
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
        pcm = subprocess.run([ffmpeg, "-nostdin", "-loglevel", "error", "-cpuflags", "0",
                              "-protocol_whitelist", "pipe", "-flags", "+bitexact", "-c:a", "mp3",
                              "-i", "pipe:0", "-ac", "1", "-af", "aresample=16000:tsf=s16p",
                              "-f", "s16le", "pipe:1"], input=data, capture_output=True,
                             check=True, timeout=20).stdout
        return text, np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768

    for lang, entries, result in [("en_us", public["FLEURS"], en), ("hi_in", HINDI, hi)]:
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
    {"source": source, "fixtures": fixtures, "convert": convert}[sys.argv[1]](base)
