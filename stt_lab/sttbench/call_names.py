"""Map recorded Teams/Zoom active-speaker observations to system-audio windows."""
from bisect import bisect_right
import json
import math


class CallNames:
    def __init__(self, session):
        self.path = session / 'call-speakers.jsonl'
        self.offset = 0
        self.spans = []
        self.ends = []
        self.revision = None

    def _read(self):
        try:
            with self.path.open('rb') as stream:
                stream.seek(self.offset)
                for line in stream:
                    if not line.endswith(b'\n'):
                        break
                    self.offset += len(line)
                    try:
                        row = json.loads(line)
                        start, end, app, name = (row[k] for k in ('start', 'end', 'app', 'name'))
                        if not (math.isfinite(end) and 0 <= start < end and end - start <= 2
                                and (not self.ends or start >= self.ends[-1])
                                and app in ('Teams', 'Zoom') and isinstance(name, str) and 0 < len(name) <= 80):
                            continue
                    except (ValueError, TypeError, KeyError):
                        continue
                    if self.spans and self.spans[-1]['app'] == app and self.spans[-1]['name'] == name and self.ends[-1] == start:
                        self.spans[-1]['end'] = self.ends[-1] = end
                    else:
                        self.spans.append({'start': start, 'end': end, 'app': app, 'name': name})
                        self.ends.append(end)
        except OSError:
            pass  # A recording can have audio without a supported meeting window.

    def _window(self, start, end):
        observed = []
        index = bisect_right(self.ends, start)
        while index < len(self.spans):
            span = self.spans[index]
            if span['start'] >= end:
                break
            observed.append({**span, 'start': max(start, span['start']), 'end': min(end, span['end'])})
            index += 1
        return observed

    def annotate(self, status):
        previous_end = self.ends[-1] if self.ends else 0
        self._read()
        new_audio = bool(self.ends and self.ends[-1] > previous_end)
        revised = status['segments_revision'] != self.revision
        if self.spans and (new_audio or revised):
            changed = False
            for segment in status['segments']:
                if segment['source_track'] != 'system' or not segment['text']:
                    continue
                if not revised and segment['end_seconds'] <= previous_end:
                    continue
                spans = self._window(segment['start_seconds'], segment['end_seconds'])
                if spans and segment.get('call_speakers') != spans:
                    segment['call_speakers'] = spans
                    changed = True
                elif not spans and 'call_speakers' in segment:
                    del segment['call_speakers']
                    changed = True
            if changed:
                status['segments_revision'] += 1
                if any(s.get('call_speakers') for s in status['segments']):
                    status['speaker_identification'] = 'call_app_indicators'
        self.revision = status['segments_revision']
