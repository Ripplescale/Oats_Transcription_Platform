"""Optional CPU speaker activity alongside a Trelis job. Only the ASR thread writes checkpoints."""
import math
import threading
from itertools import groupby


def window_speakers(activity, start, end):
    """Each bit is a meeting-local speaker. Distinguish turn taking from simultaneous activity."""
    slots = 0
    overlap = False
    turns = []
    tick = round(start * 10)
    for active, group in groupby(activity[tick:round(end * 10)]):
        next_tick = tick + sum(1 for _ in group)
        slots |= active
        overlap |= bool(active & (active - 1))
        if active:
            turns.append({'start': max(start, tick / 10), 'end': min(end, next_tick / 10),
                          'slots': [i + 1 for i in range(7) if active & (1 << i)]})
        tick = next_tick
    return {'model': 'ls-eend-callhome', 'slots': [i + 1 for i in range(7) if slots & (1 << i)],
            'overlap': overlap, 'turns': turns}


class MeetingSpeakers:
    def __init__(self, model, session, read_pcm):
        self.model, self.session, self.read_pcm = model, session, read_pcm
        self.condition = threading.Condition()
        self.rows = []
        self.limit = self.processed = 0
        self.final = self.closed = self.finished = False
        self.error = None
        self.activity = bytearray()
        self.revision = None
        self.pending = []
        self.thread = threading.Thread(target=self._run, name='callhome', daemon=True)
        self.thread.start()

    def offer(self, rows, end, final):
        with self.condition:
            self.rows, self.limit, self.final = rows, round(end * 16000), final
            self.condition.notify()

    def _run(self):
        try:
            from sttbench.callhome import CallhomeStream
            stream = None
            cursor = row_index = 0
            while True:
                with self.condition:
                    self.condition.wait_for(lambda: self.closed or self.final or cursor < self.limit)
                    if self.closed:
                        return
                    rows = self.rows
                    stop = min(cursor + 16000, self.limit)
                    last = self.final and stop == self.limit
                if rows and stream is None:
                    stream = CallhomeStream(self.model)
                activity = b''
                if stream is not None:
                    start, end = cursor / 16000, stop / 16000
                    while row_index < len(rows) and rows[row_index]['end_seconds'] <= start:
                        row_index += 1
                    right = row_index
                    while right < len(rows) and rows[right]['start_seconds'] < end:
                        right += 1
                    samples = self.read_pcm(self.session, rows[row_index:right], start, end)[0] if stop > cursor else []
                    activity = stream.push(samples, final=last)
                cursor = stop
                with self.condition:
                    self.activity.extend(activity)
                    self.processed = cursor
                    if last:
                        self.finished = True
                        return
        except Exception as exc:
            # Missing dependencies, unreadable weights or inference errors affect suggestions only.
            with self.condition:
                self.error = str(exc)

    def preview(self, partials):
        """Label only the decoded part of a live row. No waiting or writes to saved segments."""
        for line in partials:
            if line.get('provisional') and line['source_track'] == 'system':
                with self.condition:
                    end = min(line['end_seconds'], len(self.activity) / 10)
                    if end > line['start_seconds']:
                        estimate = window_speakers(self.activity, line['start_seconds'], end)
                        if estimate['slots']:
                            line['live_speakers'] = estimate

    def annotate(self, status):
        changed = False
        if self.revision != status['segments_revision']:
            self.pending = [segment for segment in status['segments'] if segment['source_track'] == 'system'
                            and segment['text'] and 'live_speakers' not in segment]
        pending = []
        with self.condition:
            if self.error:
                status['live_speaker_error'] = self.error
            for segment in self.pending:
                end = segment['end_seconds']
                if math.ceil(end * 10 - 1e-6) > len(self.activity) and not self.finished:
                    pending.append(segment)
                    continue
                segment['live_speakers'] = window_speakers(self.activity, segment['start_seconds'], end)
                changed = True
        if changed:
            status['segments_revision'] += 1
            if status.get('speaker_identification') in (None, 'unavailable'):
                status['speaker_identification'] = 'estimated_activity'
        self.pending = pending
        self.revision = status['segments_revision']

    def close(self, status):
        if status['state'] == 'complete':
            # Release transcript completion even if the optional runtime is unusually slow.
            self.thread.join(timeout=3)
        with self.condition:
            self.closed = True
            if status['state'] == 'complete' and not self.finished and not self.error:
                status['live_speaker_error'] = 'Speaker estimates cover only part of this recording.'
            self.condition.notify()
        self.annotate(status)
