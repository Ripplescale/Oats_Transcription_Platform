"""Language boundaries for live Auto only. The recorder and manual jobs never wait on this code."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import contextlib
import copy
import json
import math
import os
from pathlib import Path
import queue
import subprocess
import sys
import threading
import time

from sttbench.manifest import read_json


@contextlib.contextmanager
def selection_lock(job):
    # local_workspace.rs holds an exclusive Windows handle or a BSD lock while
    # checking the current checkpoint and pinning an edited transcript row.
    for attempt in range(100):
        try:
            handle = (job / 'protected-segments.lock').open('a+b')
            break
        except PermissionError:
            if attempt == 99:
                raise
            time.sleep(.02)
    with handle:
        if os.name != 'nt':
            import fcntl
            fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def protected(job):
    try:
        return set(read_json(job / 'protected-segments.json')['ids'])
    except FileNotFoundError:
        return set()


def serve():
    # Run in the installed Sherpa environment. Use the same verified ASR
    # adapter as manual jobs; release the old recognizer on a model change.
    from sttbench.local_worker import disable_network
    from sttbench.runtime import reset_runtime_cache, transcribe
    disable_network()
    previous = None
    for line in sys.stdin.buffer:
        try:
            spec, path, runtime = json.loads(line)
            key = (spec['id'], runtime['sha256'])
            if key != previous:
                reset_runtime_cache()
                previous = key
            result = transcribe(spec, Path(path), runtime)
        except Exception as exc:
            result = {'status': 'failed', 'error': str(exc)}
        print(json.dumps(result, allow_nan=False), flush=True)


def _responses(stream, replies):
    try:
        for line in stream:
            replies.put(json.loads(line))
    except (ValueError, OSError):
        pass
    finally:
        replies.put(None)


class Sherpa:
    """One bounded child, scoped to this worker. No server or shared model state."""
    child = None

    def close(self):
        child, self.child = self.child, None
        if child is None:
            return
        try:
            child.stdin.close()
        except OSError:
            pass
        try:
            child.wait(timeout=2)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait()
        child.stdout.close()

    def infer(self, spec, path, runtime, running):
        python = runtime['python_executable']
        if self.child is None or self.python != python or self.child.poll() is not None:
            self.close()
            self.python = python
            self.replies = queue.Queue()
            self.child = subprocess.Popen(
                [python, '-B', '-u', '-m', 'sttbench.live_auto'],
                cwd=Path(__file__).resolve().parents[1],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
            threading.Thread(target=_responses, args=(self.child.stdout, self.replies), daemon=True).start()
        try:
            self.child.stdin.write((json.dumps([spec, str(path.absolute()), runtime]) + '\n').encode())
            self.child.stdin.flush()
            deadline = time.monotonic() + 90
            while running() and time.monotonic() < deadline:
                try:
                    result = self.replies.get(timeout=.15)
                except queue.Empty:
                    continue
                if result is None:
                    raise RuntimeError('The multilingual speech worker exited.')
                return result
            raise RuntimeError('Multilingual decoding timed out or stopped.')
        except (OSError, RuntimeError):
            self.close()
            raise


def sample_time(value):
    if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
        raise ValueError('Invalid language evidence time')
    return round(value * 16000) / 16000


class Routing:
    def __init__(self, request, config, session, job, status, worker):
        if (request['language_mode'] != 'hinglish' or request['workflow_role'] != 'live-final'
                or worker.PROFILES[request['profile']][0] != 'trelis'):
            raise ValueError('Live Auto requires a primary Hinglish job.')
        self.routes = request['live_routes']
        self.session_id = request['capture_session_id']
        self.config, self.session, self.job = config, session, job
        self.status, self.worker = status, worker
        self.events = status.setdefault('applied_switches', [])
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix='auto-prepare')
        self.vote = self.pending = None
        self.child = Sherpa()
        self.last_read = None
        self.complete = False
        self.deadline = None
        self.cache = {}
        self.publish_language()

    def publish_language(self):
        language = next((e['language'] for e in reversed(self.events) if e['language'] in self.routes), 'hinglish')
        self.status.update(live_language=language, live_profile=self.routes[language], live_auto=True)

    def refresh(self, available, finalized):
        if finalized and self.deadline is None:
            self.deadline = time.monotonic() + 20
        path = self.session / 'background-language.json'
        try:
            info = path.stat()
            stamp = (info.st_mtime_ns, info.st_size, info.st_ino)
            if stamp == self.last_read:
                return []
            data = read_json(path)
            if data['version'] != 1 or data['session_id'] != self.session_id:
                raise ValueError('Language evidence belongs to another recording.')
            observation = data['observation']
            events = observation.get('switches', [])
            cursor = sample_time(observation['cursor_seconds'])
            if cursor > available + .001:
                return []  # Journal advanced while the worker was reading it.
            if not isinstance(events, list) or len(events) < len(self.events) or any(
                saved['language'] != current['language'] or
                any(sample_time(saved[k]) != sample_time(current[k])
                    for k in ('start_seconds', 'confirmed_at_seconds'))
                for saved, current in zip(self.events, events)
            ):
                raise ValueError('Language switch history changed.')
            previous = self.events[-1]['confirmed_at_seconds'] if self.events else 0
            for event in events[len(self.events):]:
                start = sample_time(event['start_seconds'])
                end = sample_time(event['confirmed_at_seconds'])
                if not previous <= start < end <= cursor or not isinstance(event['language'], str):
                    raise ValueError('Invalid language switch boundary.')
                previous = end
            self.complete = observation.get('complete') is True
            self.vote = observation.get('candidate')
            self.vote_clock = cursor
            self.last_read = stamp
            return events[len(self.events):]
        except FileNotFoundError:
            return []
        except (KeyError, OSError, TypeError, ValueError, OverflowError):
            self.status['live_auto_error'] = 'Language history unavailable. Keeping the current model.'
            return []

    def waiting(self):
        if self.complete:
            return False
        if time.monotonic() < self.deadline:
            return True
        self.status['live_auto_error'] = 'Final language check timed out. Existing transcript retained.'
        return False

    def parts(self, start, end, events):
        language = 'hinglish'
        for event in events:
            boundary = sample_time(event['start_seconds'])
            if boundary >= end:
                break
            if event['language'] not in self.routes or event['language'] == language:
                continue
            if boundary > start:
                yield start, boundary, language
                start = boundary
            language = event['language']
        if end > start:
            yield start, end, language

    def decode(self, track, rows, start, end, language, infer, running):
        w = self.worker
        if not running():
            raise w._RecoveryInterrupted()
        profile = self.routes[language]
        if language not in self.cache:
            spec, options = w.job_model(self.config, dict(profile=profile, language_mode=language))
            if spec['id'] == 'trelis':
                options['speech_gate'] = self.config.get('speech_gate')
            elif self.config['models']['trelis'].get('backend') == 'mlx':
                # Keep Sherpa off the Metal thread and out of the Trelis cache.
                options['python_executable'] = sys.executable
            self.cache[language] = spec, options
        spec, options = self.cache[language]

        def recognize(spec, path, runtime):
            if spec['id'] == 'trelis' or not runtime.get('python_executable'):
                return infer(spec, path, runtime)
            return self.child.infer(spec, path, runtime, running)

        key = f"{track}-a-{round(start*16000)}-{round(end*16000)}-{language}"
        result = w.evaluate_window(spec, options, self.session, rows, start, end,
                                   self.job / 'windows' / (key + '.wav'), infer=recognize, gate=w.assess_window)
        segment = w._segment_record(f"{self.status['job_id']}-{key}", track, profile,
                                    spec['id'], start, end, result)
        segment['language_mode'] = language
        return segment

    def prepare(self, rows, available, infer, running):
        """Overlap one alternate-engine window with the foreground draft.

        Never publish a candidate. Cache only a complete, immutable audio
        window that the normal backfill would decode with identical settings.
        """
        vote = self.vote
        if not isinstance(vote, dict) or vote.get('evidence_windows') != 1:
            return
        language = vote.get('language')
        if not isinstance(language, str) or language not in self.routes:
            return
        if (language == 'hinglish') == (self.status['live_language'] == 'hinglish'):
            return  # Never run two requests against one model or Sherpa pipe.
        if language == 'hinglish' and self.config['models']['trelis'].get('backend') == 'mlx':
            # MLX streams are thread-local. Decode confirmed returns on the owner thread.
            return
        try:
            start = sample_time(vote['first_start_seconds'])
            cursor = sample_time(vote['vote_cursor'])
            if (not start < cursor <= self.vote_clock or cursor - start > 18.001
                    or self.vote_clock - cursor > 30
                    or not .95 <= vote['confidence'] <= 1 or not .25 <= vote['margin'] <= 1
                    or vote['voiced_seconds'] < 2):
                return
        except (TypeError, ValueError, KeyError, OverflowError):
            return
        if self.pending:
            previous, future = self.pending
            if previous[1] == start and previous[3] == language:
                return
            if not future.done():
                return
            self.pending = None
        if self.events and start < self.events[-1]['confirmed_at_seconds']:
            return
        # A lagging track may still be using the previous model. Do not
        # compete for the same decoder or its single request/response pipe.
        if self.events and any(limit and self.status['cursors'].get(t, 0)
                               < self.events[-1]['start_seconds'] for t, limit in available.items()):
            return
        profile = self.status['profile']
        for track in ('system', 'microphone'):
            window = next((s for s in self.status['segments'] if s['source_track'] == track
                           and s['start_seconds'] <= start < s['end_seconds']), None)
            if window:
                if window['id'] in protected(self.job):
                    continue
                end = window['end_seconds']
            else:
                position = self.status['cursors'].get(track, 0)
                if position > start:
                    continue
                end = self.worker.window_end(profile, self.worker.PROFILES[profile][1],
                                             position, available[track], False)
                if end is None or end <= start:
                    continue
            if end - start < 1 or not any(r['start_seconds'] < end and r['end_seconds'] > start for r in rows[track]):
                continue
            key = (track, start, end, language)
            self.pending = key, self.pool.submit(self.decode, track, rows[track], start, end,
                                                  language, infer, running)
            return

    def prepared(self, rows, events):
        if not self.pending:
            return None
        key, future = self.pending
        self.pending = None
        track, start, end, language = key
        try:
            # Join before either engine is reassigned. Any speculative failure
            # falls through to the normal, verified recognition path.
            segment = future.result()
            if not any(e['language'] == language and sample_time(e['start_seconds']) == start
                       for e in events):
                return None
            check = self.worker.materialize(self.session, rows[track], start, end,
                                            self.job / 'windows' / 'verify-prepared.wav')
            if check['audio_sha256'] == segment['audio_provenance']['audio_sha256']:
                return key, segment
        except Exception:
            return None
        return None

    def close(self):
        self.pool.shutdown(wait=True, cancel_futures=True)
        self.child.close()

    def recover(self, track, rows, spec, runtime, finalized, infer, running):
        """Keep Trelis context repair inside its language and outside saved edits."""
        w, state = self.worker, self.status
        core = w._pending_recovery(state, track)
        left = core['recovery']['context_start_seconds']
        right = core['recovery']['desired_context_end_seconds']
        affected = {s['id'] for s in state['segments'] if s['source_track'] == track
                    and s['start_seconds'] < right and s['end_seconds'] > left}

        def retain():
            core['recovery'].update(state='complete', method='original')
            core['quality_flags'] = [f for f in core['quality_flags'] if f != 'context_retry_pending']
            w._selection_changed(state)
            return True

        if (affected & protected(self.job)
                or any(lang != 'hinglish' for _, _, lang in self.parts(left, right, self.events))):
            return retain()
        # Never hold the editor lock over model inference. The normal recovery
        # path may publish attempt diagnostics but publishes no changed text.
        trial = dict(state, segments=list(state['segments']), cursors=dict(state['cursors']),
                     superseded_segments=list(state['superseded_segments']))
        trial['segments'][trial['segments'].index(core)] = copy.deepcopy(core)
        if not w.recover_pending_segment(trial, self.job/'status.json', self.job, spec,
                runtime, self.session, rows, track, finalized, infer=infer, gate=w.assess_window,
                keep_running=running):
            return False
        with selection_lock(self.job):
            if affected & protected(self.job):
                return retain()
            for segment in trial['segments']:
                segment.setdefault('language_mode', 'hinglish')
            state.update(trial)
            w.write_json(self.job/'status.json', state)
        return True

    def new_window(self, track, rows, start, end, infer, running):
        return [self.decode(track, rows, left, right, language, infer, running)
                for left, right, language in self.parts(start, end, self.events)]

    def commit_window(self, source, pieces, reused, publish):
        """Publish one whole source window, including both sides of a split."""
        w, state = self.worker, self.status
        with selection_lock(self.job):
            if source['id'] in protected(self.job):
                return
            if reused:
                state['prepared_windows_used'] = state.get('prepared_windows_used', 0) + 1
            w._archive_segments(state, [source], [s['id'] for s in pieces])
            for segment in pieces:
                segment['replaces_segment_ids'] = [source['id']]
            index = state['segments'].index(source)
            state['segments'][index:index + 1] = pieces
            state['segments'].sort(key=lambda s: (s['start_seconds'], s['source_track']))
            w._selection_changed(state)
            publish()

    def apply(self, events, rows, infer, running, publish):
        """Only a complete, successful set of replacements may supersede provisional rows."""
        w, state = self.worker, self.status
        plan = self.events + events
        first = sample_time(events[0]['start_seconds'])
        prepared = self.prepared(rows, events)
        candidates = [s for s in state['segments'] if s['end_seconds'] > first]
        pins = protected(self.job)
        errors = []
        for event in events:
            if event['language'] not in self.routes:
                errors.append('A detected language pack is unavailable.')
        for source in candidates:
            if source['id'] in pins:
                continue
            track = source['source_track']
            parts = list(self.parts(source['start_seconds'], source['end_seconds'], plan))
            if len(parts) == 1 and parts[0][2] == source.get('language_mode', 'hinglish'):
                continue
            try:
                pieces = []
                reused = False
                for a, b, lang in parts:
                    if prepared and prepared[0] == (track, a, b, lang):
                        pieces.append(prepared[1])
                        reused = True
                    else:
                        pieces.append(self.decode(track, rows[track], a, b, lang, infer, running))
                if source['text'].strip() and not any(s['text'].strip() for s in pieces):
                    errors.append('An empty retry was discarded.')
                    continue
            except w._RecoveryInterrupted:
                raise
            except (ValueError, RuntimeError, KeyError, OSError, StopIteration) as exc:
                if not running():
                    raise w._RecoveryInterrupted() from exc
                # A broken model must not erase drafts or stop future monitoring.
                errors.append('A language retry failed. The original text was retained.')
                continue
            if not running():
                raise w._RecoveryInterrupted()
            # A restart replays the outstanding event. Rows already covered
            # by this language and boundary are skipped without decoding.
            self.commit_window(source, pieces, reused, publish)
        if not running():
            raise w._RecoveryInterrupted()
        self.events.extend(events)
        self.publish_language()
        if errors:
            state['live_auto_error'] = errors[0]
        state['phase'] = 'transcribing'
        publish()


if __name__ == '__main__':
    serve()
