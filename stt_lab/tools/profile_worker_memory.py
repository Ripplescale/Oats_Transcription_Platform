"""Profile worker metadata allocations using synthetic data and no speech models.

Run this file from either checkout with Python 3.12. For a revision without
this tool, copy it to that revision's stt_lab/tools directory first.
The per-operation peaks exclude the fixture, native code and model memory.
"""
import argparse
import gc
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import tracemalloc

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from sttbench import local_worker as worker


def fixture(session, minutes):
    segments = []
    current = {}
    with (session / 'timeline.jsonl').open('w', encoding='utf-8') as journal:
        for second in range(minutes * 60):
            for track in worker.TRACKS:
                name = f'tracks/{track}/{second:08}.wav'
                sha = hashlib.sha256(name.encode()).hexdigest()
                row = dict(kind='audio_chunk', track=track, sequence=second, file=name, sample_rate=48000,
                           sample_count=48000, start_seconds=float(second), end_seconds=second+1., sha256=sha)
                journal.write(json.dumps(row, separators=(',', ':')) + '\n')
                if second % 10 == 0:
                    text = 'Test transcript शब्द.' * 5
                    recognition = dict(status='ok', text=text, segments=[], timing={'total_seconds': 2.5},
                                       warnings=[], provenance={'backend': 'openvino', 'model_id': 'trelis'})
                    current[track] = []
                    segments.append(dict(id=f'{track}-{second}', text=text, source_track=track,
                                         start_seconds=second, end_seconds=second + 10,
                                         recognition=recognition, recognition_original=recognition,
                                         audio_provenance={'source_chunks': current[track]}))
                current[track].append(dict(file=name, sequence=second, sha256=sha))
    return dict(state='running', segments=segments, superseded_segments=[])


def peak_mib(operation):
    gc.collect()
    tracemalloc.start()
    try:
        operation()
        return round(tracemalloc.get_traced_memory()[1] / 2**20, 3)
    finally:
        tracemalloc.stop()


def profile(session, minutes):
    status = fixture(session, minutes)
    checkpoint = session / 'status.json'

    def snapshots():
        # The worker retains the current pass and backlog while refreshing.
        cache = getattr(worker, '_JournalCache', None)
        args = (session, cache()) if cache else (session,)
        live = [worker.journal_snapshot(*args) for _ in range(3)]
        assert all(len(snapshot[3]) == minutes * 60 * len(worker.TRACKS) for snapshot in live)

    journal_peak = peak_mib(snapshots)
    checkpoint_peak = peak_mib(lambda: worker.write_json(checkpoint, status))
    payload = checkpoint.read_bytes()
    assert json.loads(payload) == status
    return dict(minutes=minutes, segments=len(status['segments']), journal_peak_mib=journal_peak,
                checkpoint_peak_mib=checkpoint_peak, checkpoint_bytes=len(payload),
                checkpoint_sha256=hashlib.sha256(payload).hexdigest())


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--minutes', type=int, default=90)
    options = parser.parse_args()
    if options.minutes < 1:
        parser.error('--minutes must be positive')
    with tempfile.TemporaryDirectory(prefix='oats-worker-profile-') as folder:
        print(json.dumps(profile(Path(folder), options.minutes), indent=2))
