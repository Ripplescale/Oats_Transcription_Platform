import threading
import unittest
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from sttbench.call_names import CallNames
from sttbench.live_speakers import MeetingSpeakers, window_speakers


class LiveSpeakerTests(unittest.TestCase):
    def test_call_app_names_follow_committed_observations_and_recovered_windows(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            names = CallNames(root)
            segment = dict(id='s', source_track='system', start_seconds=0, end_seconds=3, text='Hello')
            microphone = dict(segment, id='m', source_track='microphone')
            status = {'segments': [segment, microphone], 'segments_revision': 1}
            names.annotate(status)
            self.assertNotIn('call_speakers', segment)
            path = root / 'call-speakers.jsonl'
            def row(a, b, name):
                return json.dumps(dict(start=a, end=b, app='Teams', name=name))
            path.write_text(row(0, .5, 'Ana') + '\n' + row(.5, 1, 'Ana'), encoding='utf-8')
            names.annotate(status)
            self.assertEqual(segment['call_speakers'][0]['end'], .5)
            with path.open('a', encoding='utf-8') as f:
                f.write('\n' + row(2, 2.5, 'Dev') + '\n')
            names.annotate(status)
            self.assertEqual([(s['start'], s['end'], s['name']) for s in segment['call_speakers']],
                             [(0, 1, 'Ana'), (2, 2.5, 'Dev')])
            self.assertNotIn('call_speakers', microphone)
            replacement = {**segment, 'start_seconds': 1.5}
            status.update(segments=[replacement], segments_revision=10)
            names.annotate(status)
            self.assertEqual([s['name'] for s in replacement['call_speakers']], ['Dev'])

    def test_light_speaker_features_match_scipy_across_odd_packets(self):
        import numpy as np
        from scipy.signal import firwin, get_window, lfilter
        from sttbench.callhome import _filtered, _window_and_taps, mel_filters
        window, taps = _window_and_taps()
        np.testing.assert_allclose(window, np.pad(get_window('hann', 200), (28, 28)), atol=1e-15)
        reference = firwin(33, .48)
        np.testing.assert_allclose(taps, reference, atol=1e-15)
        rng = np.random.default_rng(12)
        state = np.zeros(32)
        chunks, out = [], []
        for n in (1, 19, 32, 111, 16000, 3):
            x = rng.uniform(-1, 1, n).astype(np.float32)
            chunks.append(x)
            filtered, state = _filtered(x, taps, state)
            out.append(filtered)
            self.assertEqual(state.size, 32)
        np.testing.assert_allclose(np.concatenate(out), lfilter(reference, [1.], np.concatenate(chunks)), atol=1e-12)
        power = rng.random((100, 129), dtype=np.float32)
        filters = mel_filters()
        np.testing.assert_allclose(np.einsum('ij,kj->ik', power, filters), power @ filters.T, rtol=1e-6)

    def test_alternating_and_simultaneous_voices(self):
        activity = bytes([1, 1, 2, 0, 3])
        estimate = window_speakers(activity, 0, .4)
        self.assertEqual(estimate['slots'], [1, 2])
        self.assertFalse(estimate['overlap'])
        self.assertEqual(estimate['turns'], [
            {'start': 0, 'end': .2, 'slots': [1]}, {'start': .2, 'end': .3, 'slots': [2]}])
        self.assertTrue(window_speakers(activity, .3, .5)['overlap'])
        self.assertEqual(window_speakers(activity, .3, .4)['slots'], [])

    def test_partial_labels_only_use_decoded_remote_activity(self):
        with patch.object(MeetingSpeakers, '_run'):
            speakers = MeetingSpeakers(None, None, None)
            speakers.thread.join()
        speakers.activity.extend([0, 1, 1, 2])
        remote = dict(source_track='system', start_seconds=.2, end_seconds=2, provisional=True)
        mic = dict(remote, source_track='microphone')
        saved = dict(remote, provisional=False)
        early = dict(remote, start_seconds=.4)
        speakers.preview([remote, mic, saved, early])
        self.assertEqual(remote['live_speakers']['slots'], [1, 2])
        self.assertEqual(remote['live_speakers']['turns'][-1]['end'], .4)
        for row in (mic, saved, early):
            self.assertNotIn('live_speakers', row)

    def test_late_results_and_revised_window_keep_microphone_and_text_intact(self):
        ready = threading.Event()
        release = threading.Event()

        class Stream:
            def __init__(self, model):
                pass

            def push(self, pcm, final=False):
                ready.set()
                release.wait(3)
                return bytes([1, 3, 2]) if len(pcm) else b''

        with patch('sttbench.callhome.CallhomeStream', Stream):
            speakers = MeetingSpeakers('model', None, lambda *args: ([0],))
            original = {'id': 's', 'source_track': 'system', 'text': 'मिलते हैं', 'start_seconds': 0, 'end_seconds': .3}
            microphone = dict(original, id='m', source_track='microphone')
            status = {'state': 'running', 'segments_revision': 1, 'segments': [original, microphone]}
            speakers.offer([{'start_seconds': 0, 'end_seconds': .3}], .3, True)
            self.assertTrue(ready.wait(3))
            speakers.annotate(status)
            self.assertNotIn('live_speakers', original)
            release.set()
            status['state'] = 'complete'
            speakers.close(status)
            self.assertTrue(original['live_speakers']['overlap'])
            self.assertEqual(original['text'], 'मिलते हैं')
            self.assertNotIn('live_speakers', microphone)
            self.assertEqual(status['segments_revision'], 2)
            replacement = {**original, 'end_seconds': .1}
            del replacement['live_speakers']
            status.update(segments=[replacement], segments_revision=3)
            speakers.annotate(status)
            self.assertEqual(replacement['live_speakers']['slots'], [1])
            self.assertEqual(status['segments_revision'], 4)
            speakers.annotate(status)
            self.assertEqual(status['segments_revision'], 4)

    def test_unavailable_model_leaves_transcription_complete(self):
        status = {'state': 'complete', 'segments': [], 'segments_revision': 0}
        speakers = MeetingSpeakers('missing-weights.onnx', None, None)
        speakers.offer([{'start_seconds': 0, 'end_seconds': 1}], 1, True)
        speakers.close(status)
        self.assertEqual(status['state'], 'complete')
        self.assertIn('live_speaker_error', status)
