"""Restartable offline worker over committed recorder audio, never the capture callback.

Capture owns source audio. This worker owns only derived windows, raw recognition
and review flags. Window times are not word alignment or speaker identity.
"""
from __future__ import annotations
import argparse
import copy
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import socket
import sys
import time
import traceback
import wave
import contextlib

from sttbench.manifest import digest, file_digest, read_json, write_json as _write_json
from sttbench.normalization import basic_tokens
from sttbench.runtime import transcribe
from sttbench.runtime.api import warmup
from sttbench.speech_gate import assess_window

PROFILES = {f'trelis-{seconds}': ('trelis', seconds) for seconds in (5, 10, 15, 20)}
PROFILES.update({'trelis-auto': ('trelis', 10), 'nemotron-live': ('nemotron', 1), 'nemotron-20': ('nemotron', 20), 'indicconformer-20': ('indicconformer', 20)})
TRACKS = ('microphone', 'system')
_WINDOWS_SNAPSHOTS = sys.platform == 'win32'


def window_end(profile: str, seconds: int, cursor: float, limit: float, finalized: bool) -> float | None:
    if limit <= cursor + 1 / 16000:
        return None
    if profile == 'trelis-auto':
        # Both tracks use the same capture clock. An almost-complete live
        # window must wait so journal timing cannot shift the next boundary.
        step = 5 if cursor < 10 else seconds
        boundary = (math.floor(cursor / step) + 1) * step
        if not finalized and limit < boundary:
            return None
    else:
        boundary = cursor + seconds
        if not finalized and limit - cursor < seconds - .001:
            return None
    return min(boundary, limit)


def write_json(path: Path, value):
    """Publish this worker's status checkpoints without indentation overhead.

    Other documents keep the manifest writer's existing default formatting.
    Historical jobs retain their immutable worker, so their checkpoint bytes and
    downstream speaker identity bindings are never rewritten by this change.
    """
    if not _WINDOWS_SNAPSHOTS:
        _write_json(path, value, compact=True)
        return True
    # Keep decoding while a Windows reader holds a progress or history file.
    # Only intermediate snapshots may be retried by the streaming loop. All
    # terminal states must be published or report an error to the parent.
    live = path.name == 'status.json' and value.get('stream_id')
    opening_draft = (path.name == 'status.json' and value.get('profile') == 'trelis-auto'
                     and value.get('state') == 'running' and value.get('live_partials'))
    update = path.name == 'live-progress.json' or opening_draft or (
        live and value.get('phase') in ('streaming', 'waiting_for_audio')
        and value.get('state') in ('running', 'waiting_for_audio'))
    terminal = live and value.get('state') in ('complete', 'stopped', 'failed')
    try:
        _write_json(path, value, compact=True, replace_attempts=1 if update else (48 if terminal else 12))
    except PermissionError as exc:
        if update and getattr(exc, 'winerror', None) in (5, 32, 33):
            return False
        raise
    return True


def contained(root: Path, relative: str) -> Path:
    path = (root / relative).resolve(strict=True)
    if not path.is_relative_to(root.resolve()):
        raise ValueError('Committed audio path leaves the recording')
    return path


class _JournalCache:
    """One job's committed rows. Recheck the prefix before reusing parsed events."""

    def __init__(self):
        self.rows = []
        self.chunks = {track: [] for track in TRACKS}
        self.finalized = False
        self.final_time = 0.0
        self.offset = 0
        self.prefix = hashlib.sha256().digest()

    def read(self, source):
        verification = hashlib.sha256()
        remaining = self.offset
        while remaining:
            block = source.read(min(remaining, 128 * 1024))
            if not block:
                break
            verification.update(block)
            remaining -= len(block)
        if remaining or verification.digest() != self.prefix:
            raise ValueError('Committed capture journal changed during transcription')
        for line in source:
            if not line.endswith(b'\n'):
                # Leave a live writer's partial record for the next read. Crash
                # recovery must still verify every byte, including this tail.
                self.prefix = verification.digest()
                verification.update(line)
                return verification.hexdigest()
            verification.update(line)
            self.offset += len(line)
            if line.strip():
                # JSON decodes the same field names afresh for each line.
                row = {sys.intern(k): v for k, v in json.loads(line).items()}
                self.append(row)
        self.prefix = verification.digest()
        return verification.hexdigest()

    def append(self, row):
        chunks = self.chunks
        if row.get('kind') == 'audio_chunk':
            track = row.get('track')
            if track not in chunks:
                raise ValueError('Unknown capture track')
            start, end = row.get('start_seconds'), row.get('end_seconds')
            if not all(type(t) in (int, float) and math.isfinite(t) for t in (start, end)) or not 0 <= start < end:
                raise ValueError('Invalid committed audio timeline')
            if row['sequence'] != len(chunks[track]):
                raise ValueError('Missing or non-monotonic committed audio sequence')
            if row['sample_count'] <= 0 or row['sample_rate'] <= 0 or abs((end-start) - row['sample_count']/row['sample_rate']) > .002:
                raise ValueError('Committed sample count differs from timeline')
            chunks[track].append(row)
            self.final_time = max(self.final_time, end)
        elif row.get('kind') == 'capture_stopped':
            self.final_time = max(self.final_time, float(row.get('at_seconds', 0)))
        elif row.get('kind') == 'capture_finalized':
            self.finalized = True
        self.rows.append(row)


def journal_snapshot(session: Path, cache=None):
    if cache is None:
        cache = _JournalCache()
    with (session / 'timeline.jsonl').open('rb') as source:
        journal_sha256 = cache.read(source)
    finalized, final_time = cache.finalized, cache.final_time
    # Crash recovery keeps the original journal immutable. Only a recovery
    # report bound to those exact bytes may finalize a missing tail marker.
    if not finalized and (session/'metadata.json').is_file():
        metadata = read_json(session/'metadata.json')
        report_path = session/'recovery-verified.json'
        if metadata.get('status') == 'recovered' and report_path.is_file():
            report = read_json(report_path)
            if report.get('verified') is not True or report.get('source_journal_sha256') != journal_sha256:
                raise ValueError('Recovered recording no longer matches its verified journal')
            duration = report.get('duration_seconds')
            if type(duration) not in (int,float) or not math.isfinite(duration) or duration < final_time:
                raise ValueError('Invalid recovered duration')
            finalized = True
            final_time = duration
    # Keep the speaker thread and the current inference pass on their original
    # lengths while the backlog check reads newer events. Rows are immutable.
    chunks = {track: rows.copy() for track, rows in cache.chunks.items()}
    return chunks, finalized, final_time, cache.rows.copy()


def window_pcm(session: Path, rows: list[dict], start: float, end: float, *, live=False):
    import numpy as np
    n = round((end - start) * 16000)
    values = np.zeros(n, dtype=np.float32)
    covered = np.zeros(n, dtype=np.bool_)
    bindings, overlaps, spans = [], 0, []
    for row in rows:
        if row['end_seconds'] <= start or row['start_seconds'] >= end:
            continue
        path = contained(session, row['file'])
        actual_hash = file_digest(path)
        expected_hash = row.get('sha256') or row.get('audio_sha256')
        if not expected_hash or actual_hash != expected_hash:
            raise ValueError('Committed audio digest does not match')
        with wave.open(str(path), 'rb') as wav:
            rate = wav.getframerate()
            if (wav.getnchannels(), wav.getsampwidth(), rate, wav.getnframes()) != (1, 2, row['sample_rate'], row['sample_count']):
                raise ValueError('Committed WAV metadata differs from journal')
            audio = np.frombuffer(wav.readframes(wav.getnframes()), dtype='<i2')
            if len(audio) != row['sample_count']:
                raise ValueError('Committed WAV data is shorter than its frame count')
        # Resample adjacent source chunks together: resetting the filter at every
        # recorder file boundary would add avoidable artifacts each second.
        if spans and rate == spans[-1]['rate'] and abs(row['start_seconds'] - spans[-1]['end']) <= .5/rate:
            spans[-1]['parts'].append(audio)
            spans[-1]['end'] = row['end_seconds']
        else:
            spans.append({'rate':rate,'start':row['start_seconds'],'end':row['end_seconds'],'parts':[audio]})
        bindings.append({'file': row['file'], 'sha256': actual_hash, 'sequence': row['sequence']})
    for span in spans:
        rate = span['rate']
        # Keep source chunks as int16 until the continuous filter input is
        # needed. Release those buffers as each span is converted.
        audio = np.concatenate(span.pop('parts'), dtype=np.float32)
        audio /= 32768
        divisor = math.gcd(rate, 16000)
        if live and rate == 48000:
            from sttbench.live_stream import decimate_48k
            converted = decimate_48k(audio)
        elif live and rate == 44100:
            from sttbench.live_stream import resample_44100
            converted = resample_44100(audio)
        elif rate != 16000:
            from scipy.signal import resample_poly
            converted = resample_poly(audio, 16000 // divisor, rate // divisor)
        else:
            converted = audio
        offset = round((span['start'] - start) * 16000)
        left, right = max(0, offset), min(n, offset + len(converted))
        if right <= left:
            continue
        segment = converted[left-offset:right-offset]
        occupied = covered[left:right]
        overlaps += int(occupied.sum())
        # Do not double-amplify callback jitter; earliest committed audio wins.
        np.copyto(values[left:right], segment, where=~occupied)
        covered[left:right] = True
    return values, covered, bindings, overlaps


def materialize(session: Path, rows: list[dict], start: float, end: float, target: Path) -> dict:
    import numpy as np
    values, covered, bindings, overlaps = window_pcm(session, rows, start, end)
    n = len(values)
    pcm = np.clip(np.rint(values * 32768), -32768, 32767).astype('<i2')
    target.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(target), 'wb') as wav:
        wav.setnchannels(1); wav.setsampwidth(2); wav.setframerate(16000); wav.writeframes(pcm.tobytes())
    # Volume measurement, not VAD. Whole quiet microphone windows are omitted
    # by explicit user policy, including faint speech and background leakage.
    active = sum(float(np.sqrt(np.mean(values[i:i+320] ** 2))) > .006 for i in range(0, n, 320)) * .02
    return {'audio_sha256': file_digest(target), 'source_chunks': bindings,
            'uncovered_seconds': float((~covered).sum()) / 16000,
            'overlap_seconds': overlaps / 16000, 'active_energy_seconds': active,
            'digital_silence': not bool(pcm.any()), 'resampler': 'scipy.signal.resample_poly'}


def repetition_details(text: str) -> dict | None:
    """Detect long consecutive 1..8-word loops without treating a triple as failure."""
    words = basic_tokens(text)
    for period in range(1, 9):
        for start in range(len(words) - max(12, period * 4) + 1):
            phrase = words[start:start + period]
            cycles = 1
            while words[start + cycles * period:start + (cycles + 1) * period] == phrase:
                cycles += 1
            if cycles >= 4 and cycles * period >= 12:
                return {'start_word': start, 'period_words': period, 'cycles': cycles,
                        'repeated_words': cycles * period, 'phrase': ' '.join(phrase)}
    return None


def review_flags(text: str, audio: dict, duration: float, language=None) -> list[str]:
    words = basic_tokens(text)
    flags = []
    if audio['uncovered_seconds'] > .1:
        flags.append('capture_gap')
    if audio['overlap_seconds'] > .1:
        flags.append('capture_clock_overlap')
    if words and audio['active_energy_seconds'] == 0:
        # Quiet nonzero input can still produce a fluent or spurious draft.
        # This remains a volume label, not a claim that nobody spoke.
        flags.append('very_quiet_audio')
    if audio.get('volume_gate', {}).get('decision') == 'omit':
        flags.append('quiet_microphone_omitted')
    # A Japanese sentence often contains no word separators.
    if (duration >= 10 and audio['active_energy_seconds'] >= 8
            and (language not in ('ja', 'zh') or not words)
            and len(words) < audio['active_energy_seconds'] * .4):
        flags.append('suspiciously_sparse_text')
    if repetition_details(text):
        flags.append('repeated_phrase')
    if audio.get('speech_gate', {}).get('status') == 'unavailable':
        flags.append('speech_gate_unavailable')
    return flags


def _prepare_window(spec, session, rows, start, end, target, speech_gate, gate, *, allow_gate_skip=True):
    audio = materialize(session, rows, start, end, target)
    if audio['digital_silence']:
        return ({'status': 'ok', 'text': '', 'segments': [],
                 'warnings': ['Verified all-zero PCM; no speech inferred.'],
                 'provenance': {'digital_silence': True}, 'timing': {}}, audio)
    source_tracks = {row.get('track') for row in rows
                     if row['end_seconds'] > start and row['start_seconds'] < end}
    if source_tracks == {'microphone'} and audio['active_energy_seconds'] == 0:
        policy = {'decision': 'omit', 'reason': 'whole_microphone_window_below_volume_cutoff',
                  'threshold_rms': .006, 'frame_seconds': .02, 'source_audio_preserved': True}
        audio['volume_gate'] = policy
        return ({'status': 'ok', 'text': '', 'segments': [],
                 'warnings': ['Whole microphone window stayed below the volume cutoff; '
                              'transcription omitted and original audio retained.'],
                 'provenance': {'volume_gate': policy}, 'timing': {}}, audio)
    if spec.get('id') == 'trelis':
        # Retained windows reach Silero with analysis gain only. The explicit
        # microphone volume policy runs first; inference audio is unchanged.
        try:
            assessment = gate(target, speech_gate)
        except Exception as exc:
            assessment = {'status': 'unavailable', 'skip_stt': False, 'decision': 'keep',
                          'warning': 'speech_gate_unavailable', 'error': str(exc)}
        if not allow_gate_skip and assessment.get('skip_stt') is True:
            # A newly cut overlap fringe must not silently erase prior words.
            # Record the classifier's suggestion while retaining its raw audio.
            assessment = {**assessment, 'skip_stt': False, 'decision': 'keep',
                          'skip_overridden_for_overlap_fringe': True}
        audio['speech_gate'] = assessment
        if assessment.get('status') == 'ok' and assessment.get('skip_stt') is True:
            return ({'status': 'ok', 'text': '', 'segments': [],
                     'warnings': ['Silero found no speech evidence in either original or analysis-gain pass.'],
                     'provenance': {'speech_gate': assessment}, 'timing': {}}, audio)
    return None, audio


def _recognize_window(spec, config, session, rows, start, end, target, infer, speech_gate, gate,
                      *, allow_gate_skip=True, prepared=None):
    result, audio = prepared or _prepare_window(spec, session, rows, start, end, target,
                                               speech_gate, gate, allow_gate_skip=allow_gate_skip)
    if result is None:
        try:
            result = infer(spec, target, config)
        except _RecoveryInterrupted:
            raise
        except Exception as exc:
            result = {'status': 'failed', 'text': '', 'error': str(exc)}
    if audio.get('speech_gate', {}).get('status') == 'unavailable':
        result = copy.deepcopy(result)
        result.setdefault('warnings', []).append('speech_gate_unavailable: original audio retained for recognition.')
    return result, audio


def recognition_flags(result, audio, duration):
    flags = review_flags(result.get('text', ''), audio, duration, result.get('provenance', {}).get('language'))
    if result.get('status') != 'ok':
        flags.append('recognition_failed')
    if result.get('decoding_diagnostics', {}).get('token_cap_reached') is True:
        flags.append('token_cap_reached')
    return flags


def needs_context_recovery(result, flags):
    return any(flag in flags for flag in ('repeated_phrase', 'token_cap_reached'))


def _shorter_retry(spec, config, session, rows, start, end, target, evaluated, infer,
                   speech_gate, gate, *, retry_piece=None, allow_single_piece=False):
    """Bounded core-only fallback; complete nonempty pieces remain reviewable."""
    evaluated = copy.deepcopy(evaluated)
    result, audio = evaluated['result'], evaluated['audio']
    original_result, flags = evaluated['original_result'], evaluated['quality_flags']
    alternative = None
    trelis = spec.get('id') == 'trelis'
    triggered = trelis and needs_context_recovery(result, flags)
    retry_seconds = 5 if trelis else 10
    should_retry = (triggered or 'suspiciously_sparse_text' in flags) and (
        end-start > retry_seconds or allow_single_piece)
    if should_retry:
        # One bounded retry, using disjoint original-source windows. There is no
        # recursive retry: even a looping 5s piece is preserved for review.
        pieces = []
        for index, cursor in enumerate(range(round(start*16000), round(end*16000), retry_seconds*16000)):
            left, right = cursor / 16000, min(end, (cursor + retry_seconds*16000) / 16000)
            retry = target.with_name(target.stem + f'-retry-{index}.wav')
            if retry_piece is not None:
                candidate, candidate_audio = retry_piece(left, right, retry)
            else:
                try:
                    candidate, candidate_audio = _recognize_window(spec, config, session, rows, left, right, retry,
                                                                   infer, speech_gate, gate)
                except Exception as exc:
                    candidate = {'status': 'failed', 'text': '', 'error': str(exc)}
                    candidate_audio = None
            candidate_flags = (recognition_flags(candidate, candidate_audio, right-left)
                               if candidate_audio is not None else ['recognition_failed'])
            pieces.append({'start_seconds': left, 'end_seconds': right, 'timestamp_kind': 'audio_window',
                           'source_audio_sha256': audio['audio_sha256'], 'audio_provenance': candidate_audio,
                           'quality_flags': candidate_flags, 'result': candidate})
        all_ok = all(p['result'].get('status') == 'ok' for p in pieces)
        joined = '\n\n'.join(p['result'].get('text', '') for p in pieces if p['result'].get('text'))
        resolved = all_ok and not repetition_details(joined) and not any(
            'repeated_phrase' in p['quality_flags'] for p in pieces)
        # Select a completed, nonempty shorter retry even if a piece still loops,
        # so useful speech from the other pieces is not hidden by the original.
        # Failed or entirely empty retries cannot replace a speech-containing draft.
        promoted = triggered and all_ok and bool(joined.strip())
        alternative = {'text': joined, 'chunks': pieces, 'requires_review': True, 'promoted': bool(promoted),
                       'all_chunks_ok': all_ok, 'long_repetition_resolved': bool(resolved),
                       'reason': ('Repeated or token-capped core; bounded shorter-window retry' if triggered
                                  else 'Energy/text heuristic, not proof of missing speech')}
        if promoted:
            result = {'status': 'ok', 'text': joined, 'segments': [],
                      'warnings': ['Shorter-window retry selected; original recognition preserved for review.'],
                      'provenance': {'selection': 'shorter_window_retry', 'original_recognition_preserved': True},
                      'timing': {'initial': original_result.get('timing', {}),
                                 'retries': [p['result'].get('timing', {}) for p in pieces]}}
            flags = review_flags(joined, audio, end-start)
            if any('token_cap_reached' in p['quality_flags'] for p in pieces):
                flags.append('token_cap_reached')
            flags.extend(['retry_applied', 'needs_review'])
        else:
            flags.append('retry_available' if all_ok else 'retry_failed')
            if triggered:
                flags.append('needs_review')
        if any('speech_gate_unavailable' in p['quality_flags'] for p in pieces) and 'speech_gate_unavailable' not in flags:
            flags.append('speech_gate_unavailable')
    elif triggered:
        flags.append('needs_review')
    return {'text': result.get('text', ''), 'result': result, 'original_result': original_result, 'audio': audio,
            'quality_flags': flags, 'alternative': alternative}


def _live_end(profile, seconds, start, available, finalized, routing, runtime):
    end = window_end(profile, seconds, start, available, finalized)
    if (end is None or not routing or profile != 'trelis-auto'
            or runtime.get('backend') != 'mlx' or not runtime.get('mlx_pair')):
        return end
    # Each Metal call encodes a padded 30 s input. On a cold launch only,
    # if both opening chunks already exist, decode them together. Never
    # delay an available five-second chunk to wait for the second one.
    if start == 0 and available >= 10 and not finalized:
        end = 10
    # Stop at a known language boundary. The two aligned Trelis fragments
    # can then share one GPU pass, and Sherpa gets only its own audio.
    return next(routing.parts(start, end, routing.events))[1]


def _opening_preview(runtime, job, status, tracks, end, keep_running):
    """Publish replaceable words, never a segment, source cursor or revision."""
    last = None
    visible_tracks = set()

    def publish(words):
        nonlocal last
        now = time.monotonic()
        first_on_track = any(text and track not in visible_tracks for track, text in zip(tracks, words))
        if (not first_on_track and last is not None and now - last < .18) or not keep_running():
            return
        drafts = [{'id': f"{status['job_id']}-{track}-0", 'text': text, 'provisional': True,
                   'model_id': 'trelis', 'source_track': track, 'start_seconds': 0, 'end_seconds': end}
                  for track, text in zip(tracks, words) if text]
        if not drafts:
            return
        try:
            if not write_json(job / 'status.json', dict(status, state='running', phase='transcribing', live_partials=drafts)):
                return
            visible_tracks.update(draft['source_track'] for draft in drafts)
            last = now
        except OSError:
            # Failure to display a provisional update must not abort a real decode.
            pass

    return dict(runtime, _opening_words=publish)


def _ready_mlx_pair(spec, runtime, status, session, rows, available, job, profile, seconds,
                    finalized, keep_running, routing=None, *, opening=False):
    """Batch only aligned, committed windows that would both run this pass."""
    from sttbench.runtime.api import transcribe_mlx_pair
    if any(_pending_recovery(status, t) is not None for t in TRACKS):
        return {}
    starts = [status['cursors'].get(t, 0) for t in TRACKS]
    if starts[0] != starts[1]:
        return {}
    start = starts[0]
    ends = [_live_end(profile, seconds, start, available[t], finalized, routing, runtime) for t in TRACKS]
    if ends[0] is None or ends[0] != ends[1]:
        return {}
    # Never spend GPU time on a Tamil window or batch across a switch.
    if routing and any(lang != 'hinglish' for _, _, lang in routing.parts(start, ends[0], routing.events)):
        return {}
    paths = [job/'windows'/f'{track}-{round(start*16000)}.wav' for track in TRACKS]
    prepared = {t: _prepare_window(spec, session, rows[t], start, ends[0], target,
                                   runtime.get('speech_gate'), assess_window)
                for t, target in zip(TRACKS, paths)}
    if any(result is not None for result, _ in prepared.values()):
        # One side is silent. Send only the other through ordinary recognition.
        return prepared
    if opening and start == 0:
        runtime = _opening_preview(runtime, job, status, TRACKS, ends[0], keep_running)
    results = transcribe_mlx_pair(spec, paths, runtime, should_continue=keep_running)
    if any(result.get('status') == 'cancelled' for result in results):
        raise _RecoveryInterrupted()
    return {t: (result, prepared[t][1]) for t, result in zip(TRACKS, results)}


def evaluate_window(spec, config, session, rows, start, end, target, infer=transcribe,
                    speech_gate=None, gate=assess_window, *, defer_recovery=False, prepared=None):
    if speech_gate is None:
        speech_gate = config.get('speech_gate')
    result, audio = _recognize_window(spec, config, session, rows, start, end, target,
                                      infer, speech_gate, gate, prepared=prepared)
    trelis = spec.get('id') == 'trelis'
    if result.get('status') != 'ok':
        raise RuntimeError(result.get('error', 'Local model failed'))
    flags = recognition_flags(result, audio, end-start)
    evaluated = {'text': result.get('text', ''), 'result': result, 'original_result': copy.deepcopy(result),
                 'audio': audio, 'quality_flags': flags, 'alternative': None}
    if trelis and defer_recovery and needs_context_recovery(result, flags):
        flags.extend(['context_retry_pending', 'needs_review'])
        return evaluated
    return _shorter_retry(spec, config, session, rows, start, end, target, evaluated,
                          infer, speech_gate, gate)


def context_window_bounds(start, end, committed_end, finalized):
    """Thirty-second neighborhood, with no invented future capture samples."""
    start_sample, end_sample = round(start*16000), round(end*16000)
    padding = max(0, 30*16000 - (end_sample-start_sample))
    # Odd padding cannot be rounded independently at both edges: that could
    # create a 480001-sample WAV and exceed the model's strict 30s limit.
    left = max(0, start_sample-padding//2) / 16000
    desired_right = (end_sample + padding-padding//2) / 16000
    # A finalized primary may already include a verified trailing capture gap.
    # Preserve that core range, but never add new context beyond committed audio.
    limit = max(end, committed_end)
    right = min(desired_right, limit) if finalized else desired_right
    ready = finalized or committed_end >= desired_right - 1/16000
    return left, right, desired_right, ready


def _segment_record(segment_id, track, profile, model, start, end, evaluated):
    return {'id': segment_id, 'text': evaluated['text'], 'start_seconds': start,
            'end_seconds': end, 'source_track': track, 'timestamp_kind': 'audio_window', 'speaker': None,
            'model_id': model, 'profile': profile, 'quality_flags': evaluated['quality_flags'],
            'alternative': evaluated['alternative'], 'audio_provenance': evaluated['audio'],
            'recognition': evaluated['result'], 'recognition_original': evaluated['original_result']}


def _selection_changed(status):
    status['segments_revision'] = status.get('segments_revision', 0) + 1


def _archive_segments(status, originals, replacements):
    revision = status.get('segments_revision', 0) + 1
    archive = status.setdefault('superseded_segments', [])
    for original in originals:
        archive.append({**copy.deepcopy(original), 'superseded_by': list(replacements),
                        'superseded_at_segments_revision': revision})


def _pending_recovery(status, track):
    return next((segment for segment in status['segments'] if segment['source_track'] == track
                 and segment.get('recovery', {}).get('state') == 'waiting_for_context'), None)


def _idle_publication_key(status):
    """Constant-size idle state; never copy/serialize a growing transcript.

    Pending recovery returns without mutation while context is unavailable.
    Once ready, every attempt is checkpointed unconditionally and a completed
    recovery advances segments_revision before returning to the main loop.
    updated_at also distinguishes attempt checkpoints at the same revision.
    """
    return (status.get('state'), status.get('phase'), status.get('segments_revision'),
            *(status.get('cursors', {}).get(track, 0) for track in TRACKS),
            status.get('available_audio_seconds'), status.get('processed_audio_seconds'),
            status.get('backlog_seconds'), status.get('capture_finalized'),
            status.get('capture_event_count'), status.get('updated_at'))


class _RecoveryInterrupted(Exception):
    """Keep a provisional core and completed attempts when capture is stopped."""


def recover_pending_segment(status, status_path, job, spec, config, session, rows, track,
                             finalized, *, infer=transcribe, gate=assess_window, keep_running=lambda: True):
    """Replace a complete covered range, or select a bounded core-only fallback.

    We have no aligned word timestamps: trimming text would guess which words
    belong to an overlap. Re-recognize every untouched fringe, or retain all
    original segments. Checkpoint attempts before publishing a replacement.
    """
    core = _pending_recovery(status, track)
    if core is None:
        return False
    recovery = core['recovery']
    start, end = recovery['core_start_seconds'], recovery['core_end_seconds']
    committed_end = max((row['end_seconds'] for row in rows), default=0)
    left, right, desired_right, ready = context_window_bounds(start, end, committed_end, finalized)
    if not ready:
        return False
    recovery.update(context_start_seconds=left, context_end_seconds=right,
                    desired_context_end_seconds=desired_right)
    speech_gate = config.get('speech_gate')
    core_hash = core['audio_provenance']['audio_sha256']

    def attempt(kind, begin, finish, path, *, superseded=None, source_hash=core_hash):
        if not keep_running():
            raise _RecoveryInterrupted()
        saved = next((item for item in recovery['attempts'] if item['kind'] == kind
                      and item['start_seconds'] == begin and item['end_seconds'] == finish
                      and item.get('superseded_segment_id') == superseded), None)
        if saved is not None:
            # The immutable result can be reused only against the same source
            # bytes and derived waveform, including on a interrupted restart.
            verified = materialize(session, rows, begin, finish, path)
            if verified['audio_sha256'] != saved['audio_provenance']['audio_sha256']:
                raise ValueError('Recovery audio changed since its checkpoint')
            return saved
        # Publish before entering the model: a blocked context retry must not
        # masquerade as harmless waiting for future capture in the supervisor.
        status.update(state='running', phase='recovering_context')
        write_json(status_path, status)
        result, audio = _recognize_window(spec, config, session, rows, begin, finish, path,
                                          infer, speech_gate, gate,
                                          allow_gate_skip=kind != 'overlap_fringe')
        item = {'kind': kind, 'start_seconds': begin, 'end_seconds': finish,
                'timestamp_kind': 'audio_window', 'source_audio_sha256': source_hash,
                'audio_provenance': audio, 'result': result,
                'quality_flags': recognition_flags(result, audio, finish-begin)}
        if superseded is not None:
            item['superseded_segment_id'] = superseded
        recovery['attempts'].append(item)
        status.update(state='running', phase='recovering_context')
        status['updated_at'] = datetime.now(timezone.utc).isoformat()
        write_json(status_path, status)
        return item

    def clean(item):
        return item['result'].get('status') == 'ok' and not any(
            flag in item['quality_flags'] for flag in ('repeated_phrase', 'token_cap_reached',
                                                       'suspiciously_sparse_text'))

    expanded = left < start-1/16000 or right > end+1/16000
    context = None
    if expanded:
        path = job/'windows'/f'{track}-context-{round(left*16000)}-{round(right*16000)}.wav'
        context = attempt('context_window_retry', left, right, path)
    overlaps = [segment for segment in status['segments'] if segment['source_track'] == track
                and segment['start_seconds'] < right and segment['end_seconds'] > left]
    fringes = []
    promotable = context is not None and clean(context) and bool(context['result'].get('text', '').strip())
    if promotable:
        for previous in overlaps:
            residuals = []
            if previous['start_seconds'] < left:
                residuals.append((previous['start_seconds'], min(left, previous['end_seconds'])))
            if previous['end_seconds'] > right:
                residuals.append((max(right, previous['start_seconds']), previous['end_seconds']))
            for begin, finish in residuals:
                path = job/'windows'/f'{track}-fringe-{round(begin*16000)}-{round(finish*16000)}.wav'
                fringe = attempt('overlap_fringe', begin, finish, path, superseded=previous['id'],
                                 source_hash=previous['audio_provenance']['audio_sha256'])
                # An empty nonzero fringe is uncertain even when VAD calls it
                # nonspeech; it cannot erase an untouched part of prior speech.
                if not clean(fringe) or (not fringe['result'].get('text', '').strip()
                                          and not fringe['audio_provenance']['digital_silence']):
                    promotable = False
                    break
                fringes.append((previous, fringe))
            if not promotable:
                break
    if promotable:
        if not keep_running():
            raise _RecoveryInterrupted()
        originals = copy.deepcopy(overlaps)
        recovery.update(state='complete', method='context_window_retry')
        replaced_ids = [segment['id'] for segment in overlaps]
        alternative = {'text': context['result']['text'], 'chunks': [copy.deepcopy(context)],
                       'requires_review': True, 'promoted': True, 'all_chunks_ok': True,
                       'long_repetition_resolved': True, 'reason': 'Bounded context retry with complete overlap replacement'}
        evaluated = {'text': context['result']['text'], 'result': context['result'],
                     'original_result': core['recognition_original'], 'audio': context['audio_provenance'],
                     'quality_flags': [*context['quality_flags'], 'retry_applied', 'needs_review'],
                     'alternative': alternative}
        context_id = f"{status['job_id']}-{track}-c-{round(left*16000)}-{round(right*16000)}"
        selected = _segment_record(context_id, track, core['profile'], core['model_id'], left, right, evaluated)
        selected.update(replaces_segment_ids=replaced_ids, recovery=copy.deepcopy(recovery))
        replacements = [selected]
        for previous, fringe in fringes:
            begin, finish = fringe['start_seconds'], fringe['end_seconds']
            fringe_evaluated = {'text': fringe['result'].get('text', ''), 'result': fringe['result'],
                                'original_result': previous['recognition'], 'audio': fringe['audio_provenance'],
                                'quality_flags': [*fringe['quality_flags'], 'retry_applied', 'needs_review'],
                                'alternative': {**alternative, 'text': fringe['result'].get('text', ''),
                                                'chunks': [copy.deepcopy(fringe)],
                                                'reason': 'Untouched overlap fringe re-recognized without text trimming'}}
            fringe_id = f"{status['job_id']}-{track}-f-{round(begin*16000)}-{round(finish*16000)}"
            record = _segment_record(fringe_id, track, previous['profile'], previous['model_id'],
                                     begin, finish, fringe_evaluated)
            record.update(replaces_segment_ids=[previous['id']], recovery={**copy.deepcopy(recovery),
                          'original_segment_id': previous['id'], 'original_start_seconds': previous['start_seconds'],
                          'original_end_seconds': previous['end_seconds']})
            replacements.append(record)
        _archive_segments(status, originals, [segment['id'] for segment in replacements])
        status['segments'] = [segment for segment in status['segments'] if segment['id'] not in replaced_ids] + replacements
        status['segments'].sort(key=lambda segment: (segment['start_seconds'], segment['source_track'], segment['id']))
        status['cursors'][track] = max(status['cursors'].get(track, 0), right)
        _selection_changed(status)
        return True

    evaluated = {'text': core['text'], 'result': core['recognition'],
                 'original_result': core['recognition_original'], 'audio': core['audio_provenance'],
                 'quality_flags': recognition_flags(core['recognition'], core['audio_provenance'], end-start),
                 'alternative': None}
    def piece(begin, finish, path):
        item = attempt('shorter_window_retry', begin, finish, path)
        return item['result'], item['audio_provenance']
    target = job/'windows'/f'{track}-{round(start*16000)}.wav'
    fallback = _shorter_retry(spec, config, session, rows, start, end, target, evaluated,
                              infer, speech_gate, gate, retry_piece=piece, allow_single_piece=expanded)
    if not keep_running():
        raise _RecoveryInterrupted()
    promoted = fallback['alternative'] is not None and fallback['alternative']['promoted']
    original_snapshot = copy.deepcopy(core)
    recovery.update(state='complete', method='shorter_window_retry' if promoted else 'original')
    replacement = _segment_record(core['id'], track, core['profile'], core['model_id'], start, end, fallback)
    replacement['recovery'] = copy.deepcopy(recovery)
    if promoted:
        replacement['replaces_segment_ids'] = [core['id']]
        _archive_segments(status, [original_snapshot], [core['id']])
    status['segments'][status['segments'].index(core)] = replacement
    _selection_changed(status)
    return True


@contextlib.contextmanager
def job_lock(path: Path):
    handle = path.open('a+b')
    if not path.stat().st_size:
        handle.write(b'0'); handle.flush()
    handle.seek(0)
    try:
        if os.name == 'nt':
            import msvcrt
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        handle.close()


def parent_alive():
    pid = int(os.environ.get('STTAPP_PARENT_PID', '0'))
    if not pid:
        return True
    if os.name == 'nt':
        import ctypes
        from ctypes import wintypes
        dll = ctypes.WinDLL('kernel32', use_last_error=True)
        dll.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        dll.OpenProcess.restype = wintypes.HANDLE
        dll.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
        dll.CloseHandle.argtypes = (wintypes.HANDLE,)
        handle = dll.OpenProcess(0x1000, False, pid)
        if not handle:
            return False
        try:
            code = wintypes.DWORD()
            return bool(dll.GetExitCodeProcess(handle, ctypes.byref(code))) and code.value == 259
        finally:
            dll.CloseHandle(handle)
    try:
        os.kill(pid, 0); return True
    except ProcessLookupError:
        return False


def run(config_path: Path, request_path: Path):
    with job_lock(request_path.parent / 'worker.lock'):
        return run_locked(config_path, request_path)


def disable_network():
    # The installed models and recorder data are entirely local.
    def no_network(*args, **kwargs):
        raise OSError('Local transcription worker cannot connect to a network')
    socket.socket.connect = socket.socket.connect_ex = socket.create_connection = no_network


def prewarm_then_run(config_path: Path, handoff_path: Path):
    """Load Trelis at app launch, then process one real meeting in this process."""
    if not parent_alive():
        return 0
    disable_network()
    try:
        config = read_json(config_path)
        registry = read_json(Path(config['registry_path']))
        spec = next(model for model in registry['models'] if model['id'] == 'trelis')
        runtime = config['models']['trelis']
        if runtime.get('backend') == 'mlx':
            runtime = dict(runtime, prime_mlx=True)
        loaded = (warmup(spec, runtime, should_continue=parent_alive)
                  if runtime.get('meeting_direct_openvino') is True or runtime.get('backend') == 'mlx' else warmup(spec, runtime))
        if loaded['status'] != 'ok':
            print(f"Meeting model preload: {loaded.get('error')}", file=sys.stderr, flush=True)
            if runtime.get('backend') == 'mlx':
                write_json(handoff_path.with_suffix('.failed.json'), {'pid': os.getpid()})
        elif runtime.get('backend') == 'mlx':
            write_json(handoff_path.with_suffix('.ready.json'), {'pid': os.getpid(), 'backend': 'mlx'})
    except (OSError, ValueError, KeyError, StopIteration) as exc:
        print(f'Meeting model preload: {exc}', file=sys.stderr, flush=True)

    while parent_alive():
        try:
            handoff = read_json(handoff_path)
        except FileNotFoundError:
            time.sleep(.1)
            continue
        request = Path(handoff['request'])
        with (request.parent / 'worker.log').open('a', encoding='utf-8') as log:
            with contextlib.redirect_stdout(log), contextlib.redirect_stderr(log):
                try:
                    return run_job(Path(handoff['config']), request)
                except Exception:
                    traceback.print_exc()
                    return 1
    return 0


def streaming_request(config, request):
    # The public 20-second profile also describes the maximum length of
    # one saved streaming utterance. Older jobs own their previous worker.
    if request['profile'] == 'nemotron-live':
        return True
    if request['profile'] != 'nemotron-20' or request.get('workflow_role') != 'live-final':
        return False
    mode = request['language_mode']
    # Mirror profiles.rs. Installed Trelis owns Hindi and Hinglish. Windows
    # keeps its original buffered Nemotron path outside the dedicated previews.
    if isinstance(config['models'].get('trelis'), dict) and (sys.platform == 'win32' or mode in ('hindi', 'hinglish')):
        return False
    if mode == "english" and config.get("preview_english_path"):
        return True
    packs = config['models']['nemotron'].get('languages', {})
    entry = (packs.get('ja') or packs.get('es')) if mode in ('english', 'hinglish', 'hindi') else packs.get(mode)
    return bool(entry and entry.get('source_revision') == '560ms-int8-2026-06-11')


def job_model(config, request):
    model, _ = PROFILES[request['profile']]
    language = request['language_mode']
    registry = read_json(Path(config['registry_path']))
    spec = copy.deepcopy(next(m for m in registry['models'] if m['id'] == model))
    if streaming_request(config, request):
        if language == "english" and config.get("preview_english_path"):
            from sttbench.live_english import SPEC, options
            return copy.deepcopy(SPEC), options(config["preview_english_path"])
        # The shared multilingual export already ships with Windows. Resolve
        # the installed receipt without adding aliases to historical registries.
        prompts = {**spec['language_prompts'], **spec['live_language_prompts']}
        if language not in prompts:
            raise ValueError(f'Live transcription does not support {language}')
        runtime = copy.deepcopy(config['models'][model])
        packs = runtime.pop('languages')
        entry = packs.get(language) if language in spec['language_modes'] else (packs.get('ja') or packs.get('es'))
        if not entry or entry.get('source_revision') != '560ms-int8-2026-06-11':
            raise ValueError('Install the multilingual Nemotron 3.5 speech pack for live transcription')
        runtime.update(entry)
        if runtime['backend'] != 'sherpa_onnx':
            raise ValueError('Live transcription requires the local Sherpa recognizer')
        # One Windows decoder thread kept both tracks moving fastest in our
        # tests. Leave CPU time for audio capture and the speaker thread.
        runtime['threads'] = 1 if sys.platform == 'win32' else min(2, max(1, os.cpu_count() or 1))
        spec['language_prompts'] = prompts
        spec['language_modes'] = list(prompts)
        spec['decoding'] = {'task': 'transcribe', 'language': language}
        return spec, runtime
    if language not in spec['language_modes']:
        raise ValueError(f'{model} does not serve language {language}')
    runtime = copy.deepcopy(config['models'][model])
    if model == 'trelis':
        spec['decoding'].update(language='en' if language == 'english' else 'hi',
                                mixed_code=language == 'hinglish')
    else:
        entry = runtime.pop('languages').get(language)
        if not entry:
            raise ValueError(f'{model} assets for {language} are not installed')
        runtime.update(entry)
        if runtime['backend'] != 'sherpa_onnx':
            raise ValueError(f'{model} requires the local Sherpa recognizer')
        spec['decoding'] = {'task': 'transcribe', 'language': language}
    return spec, runtime


def _run_streaming(status, job, spec, runtime, session, journal, call_names, speakers, keep_running):
    """Feed each source once per tick. Resume only from its last sealed utterance."""
    # Only provisional text can be replaced by a newer update. Keep the
    # durable transcript, source audio and final checkpoint on the main path.
    drafts = _LiveDrafts(job / 'live-progress.json')
    try:
        return _stream_packets(status, job, spec, runtime, session, journal, call_names,
                               speakers, keep_running, drafts)
    finally:
        drafts.close()


class _LiveDrafts:
    """At most one in-flight file, never a queue of out-of-date drafts."""

    def __init__(self, path):
        self.path = path
        self.pool = self.writing = None
        self.dirty = False

    def ready(self, changed):
        self.dirty |= changed
        if self.writing is not None:
            if not self.writing.done():
                return False
            completed, self.writing = self.writing, None
            if completed.result() is False:
                self.dirty = True
        return self.dirty

    def send(self, document, behind):
        # Late Windows writes can take several seconds even for a small
        # file. Do not allocate another thread on a call keeping pace.
        if self.pool is None and behind and _WINDOWS_SNAPSHOTS:
            from concurrent.futures import ThreadPoolExecutor
            self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix='live-draft')
        if self.pool is None:
            self.dirty = write_json(self.path, document) is False
        else:
            # Only reached after ready(). This document contains independent
            # snapshots. Saved segments and tracks stay on this thread.
            self.writing = self.pool.submit(write_json, self.path, document)
            self.dirty = False

    def close(self):
        if self.pool is not None:
            self.pool.shutdown(wait=True)
            # Surface I/O failures. A sharing conflict may drop the last
            # provisional update, never the authoritative final snapshot.
            if self.writing is not None:
                self.writing.result()


def _stream_packets(status, job, spec, runtime, session, journal, call_names, speakers, keep_running, drafts):
    from sttbench.live_stream import Decoder, Track, RATE, catch_up

    status_path = job / 'status.json'
    status.update(state='running', phase='loading_model', live_engine=spec['id'], stream_id=os.urandom(16).hex())
    write_json(status_path, status)
    started = time.monotonic()
    decoder = Decoder(spec, runtime)
    status['model_startup'] = {'status': 'ok', 'timing': {'load_seconds': time.monotonic()-started},
                               'provenance': {'backend': 'sherpa_onnx', 'device': 'cpu',
                                              'language_prompt': decoder.prompt}}
    tracks = {name: Track(name, status['cursors'].get(name, 0)) for name in TRACKS}
    status['phase'] = 'streaming'
    checkpoint_due = write_json(status_path, status) is False
    last_input = time.monotonic()
    revision = status['segments_revision']
    served_live = False
    hint_until = 0.
    while keep_running():
        rows, final, duration, events = journal_snapshot(session, journal)
        available = {name: duration if final and rows[name] else max(
            (row['end_seconds'] for row in rows[name]), default=0) for name in TRACKS}
        if speakers is not None:
            speakers.offer(rows['system'], available['system'], final)
            speakers.annotate(status)
        call_names.annotate(status)
        pending = []
        for name, track in tracks.items():
            limit = available[name]
            if limit + .5 / RATE < track.end:
                raise ValueError('Live cursor is beyond committed audio')
            # A recording may be finalized without any additional audio.
            if limit >= track.end + 1 or (final and limit - track.end >= .5 / RATE):
                end = min(track.end + 1, limit)
                block = window_pcm(session, rows[name], track.end, end, live=True)
                track.feed(decoder, end, block)
                pending.append(track)
            if final and limit - track.end < .5 / RATE and track.end > track.start:
                track.close()
                if track not in pending:
                    pending.append(track)
        resumed = bool(pending) and status['state'] == 'waiting_for_audio'
        if pending:
            started = time.monotonic()
            # If another whole second is already waiting, give just this
            # decoding step a small Windows scheduling hint. Keep both
            # tracks, speaker estimates, output quality and every sample.
            # Stop may leave live audio in the queue. Continue helping
            # that call drain, but never elevate a saved recording opened later.
            if not final:
                served_live = True
            late = served_live and any(available[t.name] - t.end >= 1 - .5 / RATE for t in pending)
            # Avoid alternating between falling behind and catching up.
            # Remember the signal briefly, only during individual decodes.
            if late:
                hint_until = started + 4.
            with catch_up(late or (not final and started < hint_until)):
                if not decoder.decode(pending, keep_running):
                    break
            last_input = time.monotonic()
            status.update(state='running', phase='streaming')
            for track in pending:
                track.inference_seconds += last_input - started
                if not track.closing:
                    continue
                result, audio = track.finish(decoder, job)
                flags = recognition_flags(result, audio, track.end - track.start)
                evaluated = {'text': result['text'], 'audio': audio, 'quality_flags': flags,
                             'result': result, 'original_result': result, 'alternative': None}
                segment_id = track.partial(status['job_id'])['id']
                status['segments'].append(_segment_record(segment_id, track.name, status['profile'],
                    spec['id'], track.start, track.end, evaluated))
                status['cursors'][track.name] = track.end
                tracks[track.name] = Track(track.name, track.end)
                _selection_changed(status)
            call_names.annotate(status)
            if speakers is not None:
                speakers.annotate(status)
        status['capture_finalized'] = final
        status['capture_event_count'] = len(events)
        status['available_audio_seconds'] = max(available.values())
        status['processed_audio_seconds'] = min((t.end for t in tracks.values() if available[t.name]), default=0)
        status['backlog_seconds'] = max(0., *(available[t.name]-t.end for t in tracks.values()))
        if final and all(status['cursors'].get(name, 0) >= end - .5 / RATE for name, end in available.items()):
            status.update(state='complete', phase='complete')
            return
        if not keep_running():
            break
        idle = not pending and time.monotonic() - last_input > 3 and status['state'] != 'waiting_for_audio'
        if idle:
            status.update(state='waiting_for_audio', phase='waiting_for_audio')
        if checkpoint_due or resumed or idle or revision != status['segments_revision']:
            # Do not advance the published revision until the atomic swap succeeds.
            # Retry just the newest state even when the recorder has gone quiet.
            status['updated_at'] = datetime.now(timezone.utc).isoformat()
            if write_json(status_path, status) is False:
                if not checkpoint_due:
                    print("Meeting status file busy. Retrying while transcribing.", file=sys.stderr, flush=True)
                checkpoint_due = True
            else:
                revision = status['segments_revision']
                checkpoint_due = False
        if drafts.ready(bool(pending)) and not checkpoint_due:
            # Provisional text never enters a transcript, export or correction.
            # The revision and run nonce prevent a stale preview on crash/resume.
            progress = {key: status[key] for key in ('job_id', 'stream_id', 'segments_revision',
                        'available_audio_seconds', 'processed_audio_seconds', 'backlog_seconds')}
            progress['live_partials'] = [t.partial(status['job_id']) for t in tracks.values() if t.visible_text()]
            if speakers is not None:
                speakers.preview(progress['live_partials'])
            drafts.send(progress, served_live and status['backlog_seconds'] >= 2 - .5 / RATE)
        if not pending:
            # While waiting for a one-second packet, watch the file length.
            # Re-hash the committed prefix on every actual read, including an
            # unchanged length at least once per second (pause or recovery).
            for _ in range(10):
                time.sleep(.1)
                if (not keep_running() or (session / "timeline.jsonl").stat().st_size != journal.offset
                        or (drafts.writing is not None and drafts.writing.done())):
                    break
    status['state'] = 'stopped'


def run_locked(config_path: Path, request_path: Path):
    config = read_json(config_path)
    request = read_json(request_path)
    session = Path(request['session_dir']).resolve(strict=True)
    job = request_path.parent.resolve()
    model, seconds = PROFILES[request['profile']]
    spec, runtime = job_model(config, request)
    streaming = streaming_request(config, request)
    if streaming:
        # A worker runs one job. Set math pool sizes before either decoder
        # imports NumPy. These settings never change the parent application.
        for key in ("OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS", "OMP_NUM_THREADS"):
            os.environ[key] = "1"
    if streaming and config.get("speech_gate"):
        runtime = {**runtime, "speech_gate": config["speech_gate"]}
    identity = {'request_sha256': file_digest(request_path), 'session_sha256': file_digest(session/'session.json'),
                'spec': spec, 'runtime': runtime, 'worker_sha256': file_digest(Path(__file__))}
    if model == 'trelis':
        identity.update(speech_gate=config.get('speech_gate'),
                        speech_gate_worker_sha256=file_digest(Path(__file__).with_name('speech_gate.py')))
    if streaming:
        identity['streaming_worker_sha256'] = file_digest(Path(__file__).with_name('live_stream.py'))
        if spec['id'] == 'zipformer':
            identity['english_worker_sha256'] = file_digest(Path(__file__).with_name('live_english.py'))
    if request.get('live_auto') is True:
        from sttbench.live_auto import Routing
        identity['auto_worker_sha256'] = file_digest(Path(__file__).with_name('live_auto.py'))
        identity['auto_models_sha256'] = digest(config['models'])
        identity['auto_registry_sha256'] = file_digest(Path(config['registry_path']))
    identity_hash = digest(identity)
    status_path = job/'status.json'
    status = read_json(status_path) if status_path.exists() else {
        'version': 1, 'job_id': request['job_id'], 'session_dir': str(session), 'profile': request['profile'],
        'state': 'running', 'segments': [], 'segments_revision': 0, 'superseded_segments': [],
        'cursors': {}, 'identity': identity, 'identity_sha256': identity_hash,
        'processed_audio_seconds': 0, 'available_audio_seconds': 0, 'backlog_seconds': 0,
        'live_qualified': False, 'speaker_identification': 'unavailable', 'timestamp_kind': 'audio_window'}
    if status.get('identity_sha256') != identity_hash:
        raise ValueError('Cannot resume changed model, input or worker identity')
    # A crash can leave the last provisional view on disk. It has no authority
    # over the immutable recording, committed text or resume point.
    status.pop('live_partials', None)
    status.setdefault('segments_revision', 0)
    status.setdefault('superseded_segments', [])
    disable_network()
    stop = job/'stop.request'
    def keep_running():
        return not stop.exists() and parent_alive()

    def infer_window(spec, path, options):
        if options.get('meeting_direct_openvino') is not True and options.get('backend') != 'mlx':
            return transcribe(spec, path, options)
        result = transcribe(spec, path, options, should_continue=keep_running)
        if result.get('status') == 'cancelled':
            raise _RecoveryInterrupted()
        return result

    status.pop('error', None)
    last_idle_publication = None
    show_opening = (request.get('workflow_role') == 'live-final' and request['profile'] == 'trelis-auto'
                    and (runtime.get('backend') == 'mlx' or runtime.get('meeting_direct_openvino') is True))
    opening_deadline = time.monotonic() + 10 if show_opening else 0
    speakers = None
    from sttbench.call_names import CallNames
    call_names = CallNames(session)
    journal = _JournalCache()
    routing = (Routing(request, config, session, job, status, sys.modules[__name__])
               if request.get('live_auto') is True else None)

    def publish_switch():
        call_names.annotate(status)
        if speakers is not None:
            speakers.annotate(status)
        status['updated_at'] = datetime.now(timezone.utc).isoformat()
        write_json(status_path, status)

    try:
        if (model == 'trelis' or streaming) and config.get('callhome_model') and not stop.exists():
            status.pop('live_speaker_error', None)
            try:
                if (sys.platform == 'win32' and config.get('preview_windows_speakers') is True
                        and config.get('preview_english_path')):
                    # The verified CPU wheels are isolated from the installed
                    # Trelis and Sherpa environments. Never load their .pth files.
                    modules = Path(config['preview_english_path']).parent / 'windows-speakers'
                    if modules.is_absolute() and modules.is_dir() and str(modules) not in sys.path:
                        sys.path.append(str(modules))
                from sttbench.live_speakers import MeetingSpeakers
                from functools import partial
                speakers = MeetingSpeakers(config['callhome_model'], session, partial(window_pcm, live=streaming))
            except (ImportError, OSError, RuntimeError) as exc:
                status['live_speaker_error'] = str(exc)
        if streaming:
            if keep_running():
                _run_streaming(status, job, spec, runtime, session, journal, call_names, speakers, keep_running)
            else:
                status['state'] = 'stopped'
            return status
        if runtime.get('backend') in ('openvino','sherpa_onnx','mlx') and not stop.exists() and parent_alive():
            # Compile while the independent recorder accumulates its first window.
            # No dummy inference or fabricated transcript enters the checkpoint.
            status.update(state='running', phase='loading_model')
            write_json(status_path, status)
            loaded = (warmup(spec, runtime, should_continue=keep_running)
                      if runtime.get('meeting_direct_openvino') is True or runtime.get('backend') == 'mlx' else warmup(spec, runtime))
            status['model_startup'] = loaded
            if loaded.get('status') == 'cancelled':
                raise _RecoveryInterrupted()
            if loaded['status'] != 'ok':
                raise RuntimeError('Local model could not load: ' + str(loaded.get('error')))
            status['phase'] = 'transcribing'
            write_json(status_path, status)
        while True:
            if stop.exists() or not parent_alive():
                status['state'] = 'stopped'; break
            rows, finalized, final_time, events = journal_snapshot(session, journal)
            progressed = False
            available = {track: (final_time if finalized and rows[track] else max((r['end_seconds'] for r in rows[track]), default=0)) for track in TRACKS}
            if speakers is not None:
                speakers.offer(rows['system'], available['system'], finalized)
                speakers.annotate(status)
            call_names.annotate(status)
            status['available_audio_seconds'] = max(available.values())
            status['capture_finalized'] = finalized
            status['capture_event_count'] = len(events)
            if routing:
                changes = routing.refresh(status['available_audio_seconds'], finalized)
                if changes:
                    status.update(phase='switching_language', state='running')
                    write_json(status_path, status)
                    routing.apply(changes, rows, infer_window, keep_running, publish_switch)
                    # Detection and capture may have advanced during backfill.
                    continue
                if not finalized:
                    routing.prepare(rows, available, infer_window, keep_running)
            window_runtime = {**runtime, 'speech_gate': config.get('speech_gate')} if model == 'trelis' else runtime
            prepared = {}
            opening = show_opening and not finalized
            if model == 'trelis' and runtime.get('backend') == 'mlx' and runtime.get('mlx_pair') is True:
                prepared = _ready_mlx_pair(spec, window_runtime, status, session, rows, available, job,
                                           request['profile'], seconds, finalized, keep_running, routing, opening=opening)
            # Each track still has its own checkpoint, recovery and journal cursor.
            for track in TRACKS:
                if _pending_recovery(status, track) is not None:
                    if routing:
                        if not routing.recover(track, rows[track], spec, window_runtime, finalized, infer_window, keep_running):
                            continue
                    elif not recover_pending_segment(status, status_path, job, spec, window_runtime,
                            session, rows[track], track, finalized, infer=infer_window, gate=assess_window,
                            keep_running=keep_running):
                        continue
                else:
                    cursor = status['cursors'].get(track, 0)
                    limit = available[track]
                    end = _live_end(request['profile'], seconds, cursor, limit, finalized, routing, runtime)
                    if end is None:
                        continue
                    segment_id = f"{request['job_id']}-{track}-{round(cursor*16000)}"
                    target = job/'windows'/f'{track}-{round(cursor*16000)}.wav'
                    status.update(state='running', phase='transcribing')
                    write_json(status_path, status)
                    if routing and any(lang != 'hinglish' for _, _, lang in routing.parts(cursor, end, routing.events)):
                        try:
                            pieces = routing.new_window(track, rows[track], cursor, end, infer_window, keep_running)
                        except (OSError, RuntimeError, ValueError, KeyError, StopIteration):
                            if not keep_running():
                                raise _RecoveryInterrupted()
                            pieces = [routing.decode(track, rows[track], cursor, end, 'hinglish', infer_window, keep_running)]
                            status['live_auto_error'] = 'A language model failed. Trelis covered this window.'
                        status['segments'].extend(pieces)
                    else:
                        infer = infer_window
                        if opening and cursor == 0 and not any(s.get('text', '').strip() for s in status['segments']):
                            def infer(spec, path, options):
                                if path == target:
                                    options = _opening_preview(options, job, status, [track], end, keep_running)
                                return infer_window(spec, path, options)
                        evaluated = evaluate_window(spec, window_runtime, session, rows[track], cursor,
                                                     end, target, infer=infer, gate=assess_window,
                                                     defer_recovery=model == 'trelis',
                                                     **({'prepared': prepared[track]} if track in prepared else {}))
                        segment = _segment_record(segment_id, track, request['profile'], model, cursor, end, evaluated)
                        if model == 'trelis' and needs_context_recovery(evaluated['result'], evaluated['quality_flags']):
                            committed_end = max((row['end_seconds'] for row in rows[track]), default=0)
                            left, right, desired_right, _ = context_window_bounds(cursor, end, committed_end, finalized)
                            segment['recovery'] = {'state': 'waiting_for_context', 'method': 'pending',
                                'core_segment_id': segment_id, 'core_start_seconds': cursor, 'core_end_seconds': end,
                                'context_start_seconds': left, 'context_end_seconds': right,
                                'desired_context_end_seconds': desired_right, 'requires_review': True, 'attempts': []}
                        if routing:
                            segment['language_mode'] = 'hinglish'
                        status['segments'].append(segment)
                    status['cursors'][track] = end
                    _selection_changed(status)
                # Publish the complete canonical change before further work.
                call_names.annotate(status)
                if speakers is not None:
                    speakers.annotate(status)
                write_json(status_path, status)
                # Inference can be slower than capture; refresh the backlog clock.
                fresh_rows, fresh_finalized, fresh_end, _ = journal_snapshot(session, journal)
                fresh_available = {t: (fresh_end if fresh_finalized and fresh_rows[t] else max((r['end_seconds'] for r in fresh_rows[t]), default=0)) for t in TRACKS}
                status['available_audio_seconds'] = max(fresh_available.values())
                status['processed_audio_seconds'] = min((status['cursors'].get(t,0) for t in TRACKS if fresh_available[t]), default=0)
                status['backlog_seconds'] = max((fresh_available[t]-status['cursors'].get(t,0) for t in TRACKS), default=0)
                status['updated_at'] = datetime.now(timezone.utc).isoformat()
                write_json(status_path, status)
                progressed = True
                last_idle_publication = None
                if stop.exists() or not parent_alive(): break
            if stop.exists() or not parent_alive():
                status['state'] = 'stopped'; break
            if finalized and not any(_pending_recovery(status, t) for t in TRACKS) and all(
                    status['cursors'].get(t, 0) >= available[t]-1/16000 for t in TRACKS):
                if routing:
                    # Include decisions that arrived during inference, even on the last chunk.
                    if progressed:
                        continue
                    if routing.waiting():
                        status.update(state='waiting_for_audio', phase='checking_language')
                        time.sleep(.25)
                        continue
                status.update(state='complete', phase='complete'); break
            if not progressed:
                phase = 'waiting_for_context' if any(_pending_recovery(status, t) for t in TRACKS) else 'waiting_for_audio'
                status.update(state='waiting_for_audio', phase=phase)
                idle_key = _idle_publication_key(status)
                if idle_key != last_idle_publication:
                    write_json(status_path, status)
                    last_idle_publication = idle_key
                # Check for the fifth one-second packet promptly. A pause
                # during that second must not keep a fast poll running.
                opening_due = (opening and not status['segments'] and 4 <= status['available_audio_seconds'] < 5
                               and time.monotonic() < opening_deadline)
                time.sleep(.08 if opening_due else .5)
    except _RecoveryInterrupted:
        status['state'] = 'stopped'
    except Exception as exc:
        status.update(state='failed', error=str(exc))
    finally:
        if routing:
            routing.close()
        if speakers is not None:
            speakers.close(status)
        call_names.annotate(status)
        status['updated_at'] = datetime.now(timezone.utc).isoformat()
        write_json(status_path, status)
    return status


def run_job(config_path: Path, request_path: Path) -> int:
    report = run(config_path, request_path)
    print(json.dumps({'job_id': report['job_id'], 'state': report['state']}), flush=True)
    return int(report['state'] == 'failed')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, required=True)
    entry = parser.add_mutually_exclusive_group(required=True)
    entry.add_argument('--request', type=Path)
    entry.add_argument('--prewarm-and-wait', type=Path, metavar='HANDOFF')
    entry.add_argument('--preview-segment', type=Path, metavar='REQUEST')
    args = parser.parse_args()
    if args.preview_segment is not None:
        from sttbench.segment_retry import preview
        try:
            preview(args.config, args.preview_segment)
        except (OSError, ValueError, KeyError, wave.Error) as exc:
            write_json(args.preview_segment.parent / 'preview-error.json', {'reason': 'source_unavailable'})
            raise SystemExit(1) from exc
        raise SystemExit(0)
    if args.prewarm_and_wait is not None:
        raise SystemExit(prewarm_then_run(args.config, args.prewarm_and_wait))
    raise SystemExit(run_job(args.config, args.request))
