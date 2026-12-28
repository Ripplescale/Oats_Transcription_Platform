import hashlib
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch
import wave

from sttbench.local_worker import job_model, PROFILES
from sttbench.manifest import read_json
from sttbench.runtime import transcribe
from sttbench.runtime.api import reset_runtime_cache, warmup
from sttbench.runtime.sherpa import ROLES, VERSION


class SherpaRouteTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        registry = Path(__file__).resolve().parents[1] / 'models.json'
        self.config = {'registry_path': str(registry), 'models': {'trelis': {}}}
        self.specs = {spec['id']: spec for spec in read_json(registry)['models']}
        for model, roles in ROLES.items():
            files = {role: role + '.bin' for role in roles}
            sha = {}
            for role, filename in files.items():
                (root/filename).write_bytes(role.encode())
                sha[role] = hashlib.sha256(role.encode()).hexdigest()
            entry = {'artifact_path': str(root), 'files': files, 'sha256': sha}
            self.config['models'][model] = {'backend':'sherpa_onnx', 'languages':{
                code:entry for code in self.specs[model]['language_modes']}}
        self.wav = root/'sample.wav'
        with wave.open(str(self.wav), 'wb') as wav:
            wav.setparams((1, 2, 16000, 0, 'NONE', 'not compressed'))
            wav.writeframes(b'\x01\x00' * 1600)
        reset_runtime_cache()
        self.addCleanup(reset_runtime_cache)

    def resolve(self, family, language):
        return job_model(self.config, {'profile': family+'-20', 'language_mode': language})

    def test_each_language_selects_one_family_and_decoder(self):
        self.assertEqual(set(PROFILES), {'trelis-auto', 'trelis-5', 'trelis-10', 'trelis-15', 'trelis-20', 'nemotron-live', 'nemotron-20', 'indicconformer-20'})
        languages = [code for model in self.specs.values() for code in model['language_modes']]
        self.assertEqual(len(languages), 50)
        self.assertEqual(len(set(languages)), len(languages))
        for model, spec in self.specs.items():
            for language in spec['language_modes']:
                selected, _ = self.resolve(model, language)
                if model == 'trelis':
                    expected = 'en' if language == 'english' else 'hi'
                    self.assertEqual(selected['decoding']['mixed_code'], language == 'hinglish')
                else:
                    expected = language
                self.assertEqual(selected['decoding']['language'], expected)
        for model, code in [('trelis','auto'), ('nemotron','ta'), ('indicconformer','hi')]:
            with self.assertRaises(ValueError):
                self.resolve(model, code)
        del self.config['models']['indicconformer']['languages']['te']
        with self.assertRaisesRegex(ValueError, 'not installed'):
            self.resolve('indicconformer','te')

    def test_sherpa_decodes_selected_language_and_reuses_shared_nemotron(self):
        package = MagicMock()
        online = package.OnlineRecognizer.from_transducer.return_value
        online.is_ready.return_value = False
        online.get_result.return_value = ' transcript '
        offline = package.OfflineRecognizer.from_nemo_ctc.return_value
        offline.create_stream.return_value.result.text = ' text '
        with patch('sttbench.runtime.api._load_dependency', return_value=package), \
                patch('sttbench.runtime.sherpa.importlib.metadata.version', return_value=VERSION):
            for language, prompt in self.specs['nemotron']['language_prompts'].items():
                spec, config = self.resolve('nemotron', language)
                self.assertEqual(warmup(spec, config)['status'], 'ok')
                result = transcribe(spec, self.wav, config)
                self.assertEqual((result['status'], result['text'], result['segments']), ('ok', 'transcript', []))
                online.create_stream.return_value.set_option.assert_called_with('language', prompt)
                self.assertEqual(result['provenance']['language_prompt'], prompt)
            package.OnlineRecognizer.from_transducer.assert_called_once()
            spec, config = self.resolve('indicconformer', 'ta')
            self.assertEqual(transcribe(spec, self.wav, config)['text'], 'text')
            offline.decode_stream.assert_called_once()
            (Path(config['artifact_path']) / config['files']['model']).write_bytes(b'changed graph')
            self.assertEqual(transcribe(spec, self.wav, config)['error']['code'], 'model_assets_invalid')


if __name__ == '__main__':
    unittest.main()
