"""Compare playback files and recovery cost on generated recordings, without a device."""
from __future__ import annotations

from array import array
import hashlib
from io import BytesIO
import json
import os
from pathlib import Path
import runpy
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
import wave

HERE = Path(__file__).resolve()
LIB = Path("frontend/src-tauri/capture-core-tests")
resident = runpy.run_path(str(HERE.parent / "recorder-check/run.py"))["resident"]

DRIVER = """
use std::{env, path::PathBuf, time::Instant};
use stt_capture_core_tests::{durable_capture, source_archive};

#[allow(dead_code)]
#[path = "reference/durable_capture.rs"]
mod reference;

fn main() -> anyhow::Result<()> {
    let dir = PathBuf::from(env::args_os().nth(2).unwrap());
    let run = match env::args().nth(1).unwrap().as_str() {
        "previous" => reference::recover_capture,
        "preview" => durable_capture::recover_capture,
        _ => anyhow::bail!("Unexpected test"),
    };
    let start = Instant::now();
    let report = run(&dir)?;
    assert_eq!(report["verified"], true);
    println!("{}", start.elapsed().as_secs_f64());
    Ok(())
}
"""


def signal(rate, count, system):
    pcm = array("h", (((i * (1291 if system else 31)) % 65536) - 32768 for i in range(count)))
    if sys.byteorder != "little":
        pcm.byteswap()
    buf = BytesIO()
    with wave.open(buf, "wb") as stream:
        stream.setparams((1, 2, rate, 0, "NONE", ""))
        stream.writeframes(pcm.tobytes())
    return buf.getvalue()


def generate(folder, seconds, rates):
    with (folder / "timeline.jsonl").open("w", encoding="utf-8", newline="\n") as out:
        for track, rate in zip(("microphone", "system"), rates, strict=True):
            target = folder / "tracks" / track
            target.mkdir(parents=True)
            for n in range(seconds + 1):
                count = rate if n < seconds else rate * 3 // 8
                if n in (0, seconds):
                    raw = signal(rate, count, track == "system")
                    digest = hashlib.sha256(raw).hexdigest()
                file = target / f"{n:08d}.wav"
                file.write_bytes(raw)
                row = dict(kind="audio_chunk", track=track, sequence=n, file=file.relative_to(folder).as_posix(),
                           sample_count=count, sample_rate=rate, start_seconds=n, end_seconds=n + count/rate,
                           sha256=digest)
                print(json.dumps(row), file=out)
        print(json.dumps(dict(kind="capture_stopped", at_seconds=seconds+.375)), file=out)
        print(json.dumps(dict(kind="capture_finalized", dropped_samples=0)), file=out)


def check(tool, root, seconds, rates):
    with tempfile.TemporaryDirectory(dir=root) as name:
        folder = Path(name)
        generate(folder, seconds, rates)
        reference = None
        samples = {"previous": [], "preview": []}
        memory = {key: [] for key in samples}
        for mode in ("previous", "preview", "preview", "previous"):
            observed = []
            with subprocess.Popen([tool, mode, folder], text=True, stdout=subprocess.PIPE) as process:
                while process.poll() is None:
                    try:
                        observed.append(resident(process))
                    except (OSError, ValueError, subprocess.CalledProcessError):
                        if process.poll() is None:
                            raise
                    time.sleep(.1)
                message, _ = process.communicate()
                if process.returncode:
                    raise RuntimeError(f"Playback failed in {mode}")
            samples[mode].append(round(float(message.strip().splitlines()[-1]), 4))
            memory[mode].append(max(observed, default=0.))
            report = json.loads((folder / "recovery-verified.json").read_bytes())
            assert report["verified"] and report["duration_seconds"] == seconds+.375
            assert not report["dropped_samples"] and not report["gaps"]
            fingerprints = {}
            for path in ("microphone.wav", "system.wav", "audio.wav"):
                file = folder / path
                assert file.stat().st_size == 44 + int((seconds+.375)*48000) * 2
                with file.open("rb") as blob:
                    fingerprints[path] = hashlib.file_digest(blob, "sha256").hexdigest()
            pair = (report, fingerprints)
            if reference is None:
                reference = pair
            assert reference == pair, (mode, seconds)
            assert not list(folder.glob("*.wav.part"))
        times = {key: round(statistics.median(seq), 4) for key, seq in samples.items()}
        print("Playback check", json.dumps(dict(seconds=seconds+.375, rates=rates, matches=4,
              seconds_by_run=samples, median_s=times, sampled_mib=memory)), flush=True)


def main():
    if os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted":
        raise SystemExit("Use the disposable playback workflow")
    root = Path(os.environ["RUNNER_TEMP"]).resolve()
    if sys.platform == "darwin":
        # Rust tempdirs must use the physical path. The default /var path
        # is a symlink and is deliberately rejected for recording storage.
        os.environ["TMPDIR"] = str(root)
    examples = LIB / "examples"
    source = examples / "reference"
    source.mkdir(parents=True)
    shutil.copyfile("previous/frontend/src-tauri/src/audio/durable_capture.rs", source / "durable_capture.rs")
    (examples / "check_playback.rs").write_text(DRIVER, encoding="utf-8")
    target = root / "oats-playback-test"
    args = ["--release", "--locked", "--manifest-path", LIB / "Cargo.toml", "--target-dir", target]
    subprocess.run(["cargo", "test", *args, "--lib", "--", "durable_capture", "recording_shutdown"], check=True)
    subprocess.run(["cargo", "build", *args, "--example", "check_playback"], check=True)
    tool = target / "release/examples" / ("check_playback.exe" if os.name == "nt" else "check_playback")
    if shutil.disk_usage(root).free < 4*2**30:
        raise RuntimeError("Insufficient free space for isolated playback comparison")
    check(tool, root, 30, [44100, 16000])
    check(tool, root, 3600, [48000, 48000])


if __name__ == "__main__":
    main()
