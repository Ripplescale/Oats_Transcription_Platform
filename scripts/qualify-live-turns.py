"""Observe the downloaded worker on two sides of recorded English at call speed.

The seven hash-checked public clips, transcripts and license information are
listed in qualify-live-english.py. First text can be wrong. The first match
counts a reference token with at least three characters. Both delays start at
the beginning of the clip, which may contain leading silence. Compare errors
against the entire source transcript separately. Do not print the recordings
or transcripts. Generated tracks and output stay in a temporary directory.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import runpy
import statistics
import subprocess
import sys
import tempfile
import time
import wave


TRACKS = ["microphone", "system"]
SLOT = 20
TOTAL = 4 * SLOT


def tracks(clips, reverse):
    """Three pairs talk over each other, then one speaker speaks alone.

    Keep four seconds or more between the same channel's clips wherever
    possible. Vary the second talker's onset in each overlapping pair.
    The second pass swaps the two channels with identical source timing.
    """
    import numpy as np
    rate = 16000
    us, india = [sorted(k for k in clips if k.startswith(c + "/"))
                 for c in ("en_us", "cv_india")]
    assert len(us) == 3 and len(india) == 4
    audio = [np.zeros(TOTAL * rate, dtype=np.int16) for _ in TRACKS]
    turns = []
    overlaps = []
    for group in range(4):
        start = group * SLOT + (.17, .63, .31, .82)[group]
        pair = [us[group], india[group]] if group < 3 else [india[3]]
        ends = []
        for pos, tag in enumerate(pair):
            side = (group + pos + int(reverse)) % 2
            offset = start
            if pos:
                offset += min((.11, 1.83, 3.11)[group], (ends[0] - start) * .48)
            begin = round(offset * rate)
            pcm = np.rint(clips[tag][1] * 32768).astype("<i2")
            stop = begin + len(pcm)
            assert stop / rate <= (group + 1) * SLOT - .95
            audio[side][begin:stop] = pcm
            turns.append(dict(label=tag, track=TRACKS[side], begin=begin/rate, stop=stop/rate))
            ends.append(stop/rate)
        if len(pair) == 2:
            overlap = min(ends) - turns[-1]["begin"]
            assert overlap > 0
            overlaps.append(round(overlap, 3))
    return audio, turns, overlaps


def packets(session, audio, rate):
    """Send one-second files using the recorder journal format."""
    import numpy as np
    offsets = np.arange(rate) * 16000 // rate
    events = []
    for sec in range(TOTAL):
        lines = []
        for name, pcm in zip(TRACKS, audio):
            filename = session / (name + "-" + str(sec) + ".wav")
            raw = pcm[offsets + sec * 16000].astype("<i2").tobytes()
            with wave.open(str(filename), "wb") as out:
                out.setparams((1, 2, rate, 0, "NONE", ""))
                out.writeframes(raw)
            lines.append(dict(kind="audio_chunk", track=name, sequence=sec,
                              file=filename.name, start_seconds=sec, end_seconds=sec+1,
                              sample_count=rate, sample_rate=rate,
                              sha256=hashlib.sha256(filename.read_bytes()).hexdigest()))
        if sec == TOTAL - 1:
            lines.extend([dict(kind="capture_stopped", at_seconds=TOTAL), dict(kind="capture_finalized")])
        events.append("".join(json.dumps(r) + "\n" for r in lines))
    return events


def read(path):
    return json.loads(path.read_bytes())


def replay(runtime, speaker, folder, clips, quality, rate):
    """Observe the packaged worker from the outside at the app's polling interval."""
    audio, turns, overlaps = tracks(clips, rate == 44100)
    root = folder / ("turns-" + str(rate))
    session, job = root / "capture", root / "job"
    session.mkdir(parents=True)
    job.mkdir()
    config = read(runtime)
    assert config["network_inference"] is False and config["preview_english_path"]
    config["callhome_model"] = str(speaker.resolve(strict=True))
    cfg = root / "runtime.json"
    cfg.write_text(json.dumps(config), encoding="utf-8")
    store = job / "request.json"
    store.write_text(json.dumps(dict(job_id="turns", session_dir=str(session), profile="nemotron-20",
                                     workflow_role="live-final", language_mode="english")), encoding="utf-8")
    (session/"session.json").write_text(json.dumps(dict(session_id="public-fixtures")),encoding="utf-8")
    timeline = session / "timeline.jsonl"
    timeline.touch()
    frames = packets(session, audio, rate)
    del audio
    normalized = quality["normalized"]
    first, matching, lag, submission = {}, {}, [], []
    turns_by_tag = {t["label"]:t for t in turns}
    assert len(turns_by_tag) == 7
    # A saved row can start in the previous clip's trailing silence.
    # Use time and input energy only. Never use the expected words to pick
    # an owner, and leave genuinely mixed rows out of per-clip scoring.
    def overlaps_row(row):
        return [t for t in turns if row["source_track"] == t["track"] and
                row["start_seconds"] < t["stop"] and row["end_seconds"] > t["begin"]]

    def owners(row):
        possible = overlaps_row(row)
        if len(possible) < 2:
            return possible

        def energy(turn):
            signal = clips[turn["label"]][1]
            begin = max(0, round((row["start_seconds"] - turn["begin"]) * 16000))
            end = min(len(signal), round((row["end_seconds"] - turn["begin"]) * 16000))
            portion = signal[begin:end]
            return float((portion * portion).sum(dtype="float64"))
        power = [energy(t) for t in possible]
        peak = max(power)
        if peak > 0 and peak >= .95 * sum(power):
            return [possible[power.index(peak)]]
        return possible

    def check(rows, now):
        for row in rows:
            words = normalized(row["text"])
            if not words:
                continue
            labels = owners(row)
            if len(labels) == 1:
                tag = labels[0]["label"]
                delay = round(now - labels[0]["begin"], 3)
                if delay < 0:
                    raise ValueError("Text arrived before audio")
                first.setdefault(tag, delay)
                if set(words) & {s for s in normalized(clips[tag][0]) if len(s) >= 3}:
                    matching.setdefault(tag, delay)
    env = dict(os.environ, STTAPP_PARENT_PID=str(os.getpid()), DO_NOT_TRACK="1",
               HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1", HF_HUB_DISABLE_TELEMETRY="1")
    # Keep the whole process at normal priority. Only the shipped implementation
    # decides if a delayed processing step needs a temporary scheduling change.
    cmd = [config["python_executable"], "-B", config["worker_script"],
           "--config", cfg, "--request", store]
    flags = subprocess.NORMAL_PRIORITY_CLASS if sys.platform == "win32" else 0
    before = time.perf_counter()
    with (job/"process.log").open("xb") as log, timeline.open("a",encoding="utf-8") as journal:
        with subprocess.Popen(cmd, stdin=subprocess.DEVNULL, cwd=root, env=env, stdout=log, stderr=log,
                              creationflags=flags) as worker:
            submitted, next_view, revision, last_audio = 0, 0., -1, 0
            try:
                while worker.poll() is None:
                    wall = time.perf_counter() - before
                    if wall > TOTAL + 40:
                        raise RuntimeError("Timed speech job did not finish within the test allowance")
                    while submitted < TOTAL and wall >= submitted + 1:
                        journal.write(frames[submitted])
                        journal.flush()
                        submitted += 1
                        submission.append(wall - submitted)
                    if wall >= next_view:
                        next_view = wall + .4
                        try:
                            state = read(job / "live-progress.json")
                            if state["segments_revision"] != revision:
                                saved = read(job / "status.json")
                                assert saved["stream_id"] == state["stream_id"]
                                check(saved["segments"], time.perf_counter() - before)
                                revision = saved["segments_revision"]
                            if revision == state["segments_revision"]:
                                seen = time.perf_counter() - before
                                check(state["live_partials"], seen)
                                count = state["processed_audio_seconds"]
                                if count > last_audio:
                                    lag.append(round(max(0., seen - count), 3))
                                    last_audio = count
                        except (PermissionError, FileNotFoundError):
                            pass
                    time.sleep(.015)
                elapsed = time.perf_counter() - before
                assert submitted == TOTAL and worker.returncode == 0
            finally:
                if worker.poll() is None:
                    worker.terminate()
                    worker.wait(timeout=12)
    result = read(job/"status.json")
    assert result["state"] == "complete" and result["live_engine"] == "zipformer"
    if result.get("live_speaker_error"):
        raise RuntimeError("Remote speaker model was unavailable")
    check(result["segments"],elapsed)
    text = {tag:[] for tag in turns_by_tag}
    costs = {}
    remote, numbered, extras = 0, 0, 0
    boundaries = []
    for track in TRACKS:
        cursor = 0
        all_words = []
        for row in result["segments"]:
            if row["source_track"] != track:
                continue
            assert row["start_seconds"] == cursor and not row.get("provisional")
            cursor = row["end_seconds"]
            if not normalized(row["text"]):
                continue
            if track == "system":
                remote += 1
                numbered += int(bool(row.get("live_speakers",{}).get("slots")))
            all_words.append(row["text"])
            owners_list = owners(row)
            if len(overlaps_row(row)) > 1 or len(owners_list) != 1:
                boundaries.append(dict(track=track, begin=row["start_seconds"], stop=row["end_seconds"],
                                       candidates=len(overlaps_row(row)), count=len(normalized(row["text"])),
                                       owner=owners_list[0]["label"] if len(owners_list)==1 else None))
            if len(owners_list) != 1:
                extras += 1
            else:
                text[owners_list[0]["label"]].append(row["text"])
        assert cursor == TOTAL
        reference = " ".join(clips[t["label"]][0] for t in turns if t["track"] == track)
        errors, count = quality["edits"](reference," ".join(all_words))
        costs[track] = dict(edits=errors,words=count)
    assert sum(row["words"] for row in costs.values()) == 113
    clips_report = []
    for item in turns:
        tag = item["label"]
        errors,count=quality["edits"](clips[tag][0]," ".join(text[tag]))
        clips_report.append(dict(sample=tag,channel=item["track"],seconds=round(item["stop"]-item["begin"],3),
                                 first_text_s=first.get(tag),first_matching_s=matching.get(tag),
                                 final_edits=errors,words=count))
    report=dict(platform=os.environ["PLATFORM"], source_rate=rate, duration=TOTAL, channel_seconds=[TOTAL,TOTAL],
                two_track_overlap_s=overlaps,remote_phrases=remote,numbered=numbered,
                unassigned_text_rows=extras, boundaries=boundaries, aligned_counts=costs, clips=clips_report,
                submission_delay_max_s=round(max(submission),3),
                finish_s=round(elapsed - TOTAL,3),first_text_count=len(first),matches=len(matching),
                first_text_median_s=round(statistics.median(first.values()),3) if first else None,
                first_text_worst_s=max(first.values()) if first else None,
                first_matching_median_s=round(statistics.median(matching.values()),3) if matching else None,
                first_matching_worst_s=max(matching.values()) if matching else None,
                last_packet_lag_max_s=round(max(lag[-10:]),3) if lag else None)
    print("Timed public speech",json.dumps(report),flush=True)
    return bool(remote and numbered and len(first) == 7 and elapsed <= TOTAL + 4 and lag)


def main(runtime, speaker, ffmpeg):
    quality = runpy.run_path(str(Path(__file__).with_name("qualify-live-english.py")))
    clips = quality["load_fixtures"](ffmpeg)
    lab = Path(read(runtime)["worker_script"]).resolve(strict=True).parent
    sys.path.insert(0, str(lab))
    from sttbench import local_worker
    assert Path(local_worker.__file__).resolve() == lab / "sttbench/local_worker.py"
    local_worker.disable_network()
    with tempfile.TemporaryDirectory(prefix="oats-public-clips-") as directory:
        root = Path(directory).resolve()
        passed = [replay(runtime, speaker, root, clips, quality, rate) for rate in (48000, 44100)]
        if not all(passed):
            raise RuntimeError("Review the timed public speech check")


if __name__ == "__main__":
    if os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted":
        raise SystemExit("Run only on a disposable test host")
    main(*map(Path, sys.argv[1:]))
