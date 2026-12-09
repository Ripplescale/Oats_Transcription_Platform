# Components in the complete oats setup

The setup contains redistributed runtime components, not private notes, recordings,
accounts or training data. Original license files and package `.dist-info`
license/NOTICE metadata are retained alongside each Python distribution.

- oats: Meetily Community fork, MIT. See the included LICENSE.md.
- Python 3.12.14: Python Software Foundation license and bundled component notices,
  included at python/LICENSE.txt and within the standard library.
- Trelis/whisper-hinglish-preview, revision
  eab1188fd2d0e91f2584229b32b3bfe1901c896c: Apache-2.0, model card in
  models/trelis/source/README.md. Includes the original safetensors and an FP16
  OpenVINO conversion. Conversion receipts bind source and exported hashes;
  the source location in export metadata is rebased to its public model identity.
- NVIDIA Nemotron 3.5 ASR 0.6B uses the OpenMDW 1.1 license (included in
  setup/OpenMDW-1.1.txt). The 560 ms INT8 transducer was exported by sherpa-onnx.
  Its source URL and component checksums are in the runtime template.
- AI4Bharat IndicConformer uses the MIT license. The language-specific
  Sherpa INT8 conversions are distributed by Parismita Global Solutions under
  Apache 2.0. The export repository's notice is included in
  setup/IndicConformer-model-card.md.
- The isolated CPU runtime includes CPython, Sherpa-ONNX, SciPy and NumPy.
  Package notices and license metadata are retained under sherpa-venv/Lib/site-packages.
- Silero VAD 6.2.3: MIT, copyright Silero Team. Public package provenance and
  pinned ONNX hash appear in setup/runtime-template.json. Its license is
  included at setup/Silero-LICENSE.
- OpenVINO, optimum/optimum-intel, Transformers, PyTorch, ONNX Runtime, NumPy,
  SciPy, SoundFile and transitive dependencies: respective upstream licenses,
  retained in env/Lib/site-packages. Exact versions in setup/packages.json.
- Microsoft Edge WebView2 Evergreen Standalone Runtime: unmodified Microsoft
  redistributable, subject to its included Microsoft license terms. Its installer
  is used only if the WebView2 runtime is missing. Redistribution follows
  https://learn.microsoft.com/microsoft-edge/webview2/concepts/distribution.
- Microsoft Visual C++ runtime DLLs: unmodified app-local redistributable files,
  subject to Microsoft Visual Studio distributable-code terms.

Windows grants microphone access separately. Compatible GPU drivers remain the
PC owner's responsibility.

Apache-2.0 text is included at setup/Apache-2.0.txt. This package's model
conversions do not change the declared model license. No model accuracy or
universal hardware performance claim is made by this packaging.
