# Oats for Mac preview

This is a test build for macOS 15 or newer. It keeps the Oats workspace, local recordings, transcription versions, corrections, playback and export. The Windows release channel and installer are unchanged.

## Live Auto on Apple silicon

Download [Oats-arm64.dmg](https://github.com/Ripplescale/Oats_Transcription_Platform/releases/download/mac-preview-2b3356a/Oats-arm64.dmg) for macOS 15 or later. Open the disk image, drag **oats** to Applications, eject the disk image and open **oats**. Use a separate folder if you are keeping an earlier copy. The multilingual preview uses the standard Oats workspace. Recordings from the isolated Trelis-only experiment stay in its separate workspace.

This [preview](https://github.com/Ripplescale/Oats_Transcription_Platform/releases/tag/mac-preview-2b3356a) uses an ad hoc signature. It is not notarized. Keep Mac security settings enabled if your device blocks it.

1. Open **Settings → Transcription**. Choose **Download full speech setup** and include the 21 extra languages for Tamil. If full setup is already installed, choose **Install 21 more languages** if offered. The small English-only setup cannot switch languages.
2. Click **Set up Auto** to download the language detector once (about 117 MB). Select **Auto** as the recording language before starting a new note.
3. Auto starts in Hinglish. Two strong language checks can switch the recording to another installed model, including Tamil, then switch back. The draft can change from the start of the detected passage. Oats keeps edited segments. Brief changes and overlapping conversations in different languages can be missed. The language choice applies to both tracks.

New full installations use MLX on Apple silicon. Auto normally starts with two five-second chunks, then uses ten-second chunks. If both opening chunks are already waiting when the GPU finishes loading, Auto processes them together. Detected language boundaries divide the audio between models. First words and switches can take tens of seconds, particularly with overlapping speakers.

An existing CPU setup can be slower. Intel Macs keep the previous one-time detection path. Explicit language choices stay fixed and manual Tamil transcription runs after recording.

## Get the first words sooner

1. Install the Apple silicon app in **Applications** and finish the full speech setup. If you installed the earlier CPU version, upgrade Trelis in **Settings → Transcription**.
2. Turn on **Keep Trelis ready in the background**. If macOS requests approval, choose **Open Login Items** and allow Oats. Check this setting again after replacing a preview build.
3. Wait for **Trelis is ready for your next meeting**. You can quit Oats. The helper loads Trelis at sign-in and prepares it again between meetings. It uses memory while idle and never opens the microphone or captures system audio.

Recording can start during preparation. When the helper is unavailable, Oats can still launch a worker for the meeting. First words may take longer in either case. During the opening window, Oats can show provisional words from the same decoding pass. The complete segment replaces them in the live view. Only completed segments go into the saved transcript.

Turn the setting off between meetings to release the idle model. The option requires Apple silicon and the full MLX speech setup. Intel Macs and English-only setups use their existing paths.

## Earlier preview downloads

Open **Apple menu → About This Mac**. A **Chip** entry with an M-series processor means Apple silicon. A **Processor** entry naming Intel means Intel. Use only the matching link in the table. GitHub requires sign-in for Actions downloads. The artifacts expire after 14 days.

| Mac | Artifact | Disk image |
| --- | --- | --- |
| Apple silicon | [Oats-Mac-arm64](https://github.com/Ripplescale/Oats_Transcription_Platform/actions/runs/50483240497) | Oats-arm64.dmg |
| Intel | [Oats-Mac-x86_64](https://github.com/Ripplescale/Oats_Transcription_Platform/actions/runs/50478486652/artifacts/17307420576) | Oats-x86_64.dmg |

**Avoid the earlier arm64 build from the Intel build run.** It failed the spoken-sentence test. The replacement and the Intel image use the native CPU.

Unzip the artifact. Verify the enclosed checksum with `shasum -a 256 -c SHA256SUMS` in the extracted folder. Open the disk image, drag **oats** to Applications and eject the disk image. Launch from Applications.

These previews use a local ad hoc signature. They have no Developer ID signature or Apple notarization. macOS or a device administrator can block them. Do not disable system protections. A public release needs [Developer ID signing and notarization](https://v2.tauri.app/distribute/sign/macos/), an approved distribution channel and physical-device checks.

## First setup

1. On first launch choose **Download and set up speech**. You can also open **Settings → Transcription**. Leave about 9 GB of free disk space for Trelis and its runtime, or 14 GB with the optional 47-language pack. The large model files download during setup. No system Python or Homebrew installation is needed.
2. Keep Oats open. Setup creates a private Python environment, verifies pinned downloads, runs an offline check with generated audio and then activates the runtime. If setup fails, check disk space and connectivity. Review `~/Library/Application Support/STTApp/mac-setup.log` locally and retry. An existing working configuration stays in place on failure.
3. Choose the conversation language and start **New note**. Allow microphone and system audio access when asked. Apple documents the [Core Audio tap permission](https://developer.apple.com/documentation/coreaudio/capturing-system-audio-with-core-audio-taps). Check both permissions in **System Settings → Privacy & Security**. Test with audible playback before recording an important call.
4. Open **Transcript**. On Apple silicon, live Trelis processes two 5-second windows and then 10-second windows. Processing time adds delay. Intel Macs use Trelis after recording, as on Windows PCs without a supported GPU. Optional Nemotron uses 20-second windows. IndicConformer runs after recording.
5. Finish recording and confirm that the note, playback and transcript reopen. In **Settings → Dictation**, start recording, stop and copy the result. Paste it into the destination app yourself.

Setup downloads public dependencies and models. Speech recognition runs locally. User data defaults to `~/Library/Application Support/STTApp`. The app bundle and the data folder are separate. Replacing the app leaves saved data in place.

## What the test covered

The test starts with the shipped disk image. It checks the checksum, mounts and copies the app, validates the signature and architecture, runs FFmpeg, starts Oats for 20 seconds and installs the bundled speech runtime. A generated English sentence about a Monday meeting is transcribed twice in one process. The first pass includes model loading. Both passes are offline.

The earlier Apple silicon build used native CPU inference. The [original Metal diagnostic](https://github.com/Ripplescale/Oats_Transcription_Platform/actions/runs/50481146000/job/155763264968) tested a separate implementation. See the [MLX measurements](../scripts/trelis_native/README.md) for the paired GPU worker used by the live Auto preview.

The [Intel CPU test](https://github.com/Ripplescale/Oats_Transcription_Platform/actions/runs/50480241658/job/155760516036) reproduced the entire ten-second sentence twice, in 41.8 seconds and then 19.5 seconds. The speech process peaked at about 6.68 GiB. This route is for saved recordings. It did not keep up with speech on the Intel test machine.

These are single-track, synthetic, hosted-runner checks. A meeting can require processing both tracks in each time window. It also involves capture, buffering, speaker labeling and drawing the transcript. The timings do not certify smooth two-way calls.

## What still needs a physical Mac

- Measure the first words and the end-of-call backlog with English, Hindi and Hinglish on Apple silicon and Intel. Check quiet speech and overlapping voices, with and without headphones. Compare memory pressure alongside Office and a calling app over a 90-minute call.
- Verify first-run permissions, denial and regrant, device switching, sleep and wake, pause and resume, and playback of both tracks. A silent system stream can mean a silent call or denied capture. A passed synthetic test cannot distinguish those cases.
- Test optional multilingual setup on clean Macs and confirm speaker traces against a recording. Windows-only features include Teams and Zoom recording prompts and active-speaker names, the global dictation shortcut and typing into another app, the native Claude launch and the Windows updater. Use manual copy or export on Mac.
- For a public release, verify all third-party notices, sign the bundled executables with a Developer ID certificate, notarize, staple, check Gatekeeper on a clean Mac and perform an upgrade and rollback test.

## Build and verify

Use a native Mac matching the desired architecture, Xcode command line tools, Rust stable, Node 22 and pnpm 9.15.9. The [preview workflow](../.github/workflows/oats-macos.yml) is the reference. From the repository root run

```bash
pnpm --dir frontend install --frozen-lockfile
bash scripts/prepare-macos.sh
bash scripts/prepare-macos.sh --check
cd frontend
pnpm exec tauri build --bundles app,dmg -- --locked
```

The app is under `target/release/bundle/macos` and its disk image is under `target/release/bundle/dmg` at the repository root. The workflow uploads checksummed test artifacts only. It never publishes a release or changes the Windows update feed.
