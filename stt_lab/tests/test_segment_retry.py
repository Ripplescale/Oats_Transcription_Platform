import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import wave
from zipfile import ZipFile, ZIP_DEFLATED

import numpy as np
from sttbench import segment_retry


class SegmentPreviewTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.session = self.root / 'recording'
        self.session.mkdir()
        rows = []
        for track, value in [('system', 2500), ('microphone', -4000)]:
            for i in range(3):
                name = f'{track}-{i}.wav'
                p = self.session / name
                with wave.open(str(p), 'wb') as wav:
                    wav.setparams((1, 2, 16000, 0, 'NONE', 'not compressed'))
                    wav.writeframes(np.full(5*16000, value + i, dtype='<i2').tobytes())
                rows.append({'kind':'audio_chunk', 'track':track, 'sequence':i, 'sample_rate':16000,
                             'sample_count':80000, 'start_seconds':i*5, 'end_seconds':(i+1)*5,
                             'file':name, 'sha256':hashlib.sha256(p.read_bytes()).hexdigest()})
        self.rows = rows
        self.journal = self.session/'timeline.jsonl'
        self.journal.write_text(''.join(json.dumps(r)+'\n' for r in [*rows, {'kind':'capture_finalized'}]))
        self.work = self.root/'preview'
        self.work.mkdir()
        self.request = self.work/'part.json'
        self.config = self.root/'runtime.json'
        registry = self.root/'models.json'
        registry.write_text(json.dumps({'models':[{'id':'nemotron', 'language_modes':['es']}]}))
        self.config.write_text(json.dumps({'registry_path':str(registry), 'models':{
            'nemotron':{'backend':'sherpa_onnx','languages':{'es':{'artifact_path':'fixture'}}}}}))
        self.part = {'profile':'nemotron-20','language_mode':'es','source_track':'system',
                     'session_dir':str(self.session),'start_seconds':4,'end_seconds':14}

    def run_preview(self, infer):
        self.request.write_text(json.dumps(self.part))
        with patch.object(segment_retry.worker, 'disable_network') as offline:
            segment_retry.preview(self.config, self.request, infer)
            offline.assert_called_once_with()

    def test_disjoint_retry_uses_only_canonical_half_open_window_and_track(self):
        seen = []
        before = {p.name:p.read_bytes() for p in self.session.iterdir()}
        def infer(model, path, options):
            self.assertEqual(model['decoding']['language'], 'es')
            with wave.open(str(path)) as wav:
                samples = np.frombuffer(wav.readframes(wav.getnframes()), dtype='<i2')
            self.assertFalse(samples[:3200].any() or samples[-3200:].any())
            seen.extend(samples[3200:-3200])
            return {'status':'ok','text':'hola'}
        self.run_preview(infer)
        np.testing.assert_array_equal(seen, np.repeat([2500,2501,2502], [16000,80000,64000]))
        self.assertEqual(json.loads((self.work/'preview.json').read_text())['text'], 'hola hola')
        self.assertEqual(before, {p.name:p.read_bytes() for p in self.session.iterdir()})

    def test_archived_range_extracts_only_selected_track_files_to_private_scratch(self):
        archive = self.session/'source-chunks.zip'
        with ZipFile(archive, 'w', ZIP_DEFLATED) as target:
            for p in self.session.glob('*.wav'):
                target.write(p, p.name)
                p.unlink()
        before = archive.read_bytes()
        self.part.update(start_seconds=5, end_seconds=7)
        self.run_preview(lambda *args: {'status':'ok','text':'sí'})
        self.assertEqual(len(list(self.work.glob('source-*.wav'))), 1)
        self.assertFalse(list(self.session.glob('*.wav')))
        self.assertEqual(before, archive.read_bytes())

    def test_deleted_or_corrupt_audio_never_returns_a_candidate(self):
        (self.session/'system-1.wav').write_bytes(b'damaged')
        with self.assertRaises(ValueError):
            self.run_preview(lambda *args: self.fail('must not decode corrupt bytes'))
        self.assertFalse((self.work/'preview.json').exists())

    def test_missing_unfinalized_or_oversize_range_never_decodes(self):
        self.part.update(end_seconds=40)
        with self.assertRaises(ValueError):
            self.run_preview(lambda *args: self.fail())
        self.part.update(start_seconds=20, end_seconds=24)
        with self.assertRaises(ValueError):
            self.run_preview(lambda *args: self.fail())
        self.part.update(start_seconds=0, end_seconds=5)
        self.journal.write_text(''.join(json.dumps(r)+'\n' for r in self.rows))
        with self.assertRaises(ValueError):
            self.run_preview(lambda *args: self.fail())

    def test_second_piece_failure_discards_entire_candidate(self):
        calls = []
        def infer(*args):
            calls.append(1)
            return {'status':'ok','text':'first'} if len(calls)==1 else {'status':'failed'}
        with self.assertRaises(RuntimeError):
            self.run_preview(infer)
        self.assertEqual(len(calls), 2)
        self.assertFalse((self.work/'preview.json').exists())
