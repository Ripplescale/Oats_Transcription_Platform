# Oats for Mac preview

Use an Apple silicon Mac (M1 or newer) with macOS 15 or later. Check **Apple menu → About This Mac → Chip**. The disk image below is for Apple silicon only.

## Install the latest preview

1. Download [Oats-arm64.dmg](https://github.com/Ripplescale/Oats_Transcription_Platform/releases/latest/download/Oats-arm64.dmg). No GitHub account is required. If you have an earlier preview, finish any recordings and quit Oats first.
2. Open the disk image, drag **oats** to **Applications**, then eject the disk image. Start Oats from Applications.
3. In **Settings → Transcription**, choose **Download full speech setup**. Leave about 10 GB free, or 14 GB with the extra languages for Tamil. Keep Oats open until setup finishes. It includes its own Python environment.

This preview is ad hoc signed and lacks Apple Developer ID signing and notarization. macOS or workplace policy may block the app or its login helper. Keep system protections enabled.

For an optional integrity check, download [MAC-SHA256SUMS.txt](https://github.com/Ripplescale/Oats_Transcription_Platform/releases/latest/download/MAC-SHA256SUMS.txt) into the same folder as the disk image. Run `grep '  Oats-arm64.dmg$' MAC-SHA256SUMS.txt | shasum -a 256 -c -` in that folder. [MAC-SOURCE-COMMIT.txt](https://github.com/Ripplescale/Oats_Transcription_Platform/releases/latest/download/MAC-SOURCE-COMMIT.txt) identifies the source used to build the image.

## Update Oats

**On 0.9.4 or earlier?** Once the first release with Mac updates is available, follow steps 1 and 2 above one more time. Choose **Replace** when prompted. You can keep your existing speech setup, notes and recordings.

After that, start Oats from **Applications**. Oats automatically checks for updates when it opens and periodically while it runs. You can also use **About → Check for updates**.

1. Choose **View update** and **Download update**, or choose **Later**.
2. Finish recording, dictation or speech setup and save your work. Choose **Install now**. Oats verifies the signed update, replaces the app and reopens.
3. If macOS asks, review your microphone, system audio and Login Items permissions. If your organization restricts updates, ask your administrator for help.

## Switch between Hinglish and Tamil during a call

1. In the full setup, tick **Include Tamil and 20 more Indian languages**. If you already installed full speech, choose **Install 21 more languages** if offered. The English-only setup cannot switch languages.
2. Click **Set up Auto** to download the language detector once (about 117 MB). Select **Auto** as the recording language before starting a new note.
3. Auto starts in Hinglish. Two strong language checks can switch the recording to another installed model, including Tamil, then switch back. The draft can change from the start of the detected passage. Oats keeps edited segments. Brief changes and overlapping conversations in different languages can be missed. The language choice applies to both tracks.

New full installations use MLX on Apple silicon. Auto normally starts with two five-second chunks, then uses ten-second chunks. If both opening chunks are already waiting when the GPU finishes loading, Auto processes them together. Detected language boundaries divide the audio between models. First words and switches can take tens of seconds, particularly with overlapping speakers.

An existing CPU setup can be slower. Intel Macs keep the previous one-time detection path. Explicit language choices stay fixed and manual Tamil transcription runs after recording.

## Get the first words sooner

Opening Oats prepares Trelis for the first meeting when the full Apple silicon model is installed and memory is available. When the setting below is off, quitting Oats releases that worker.

1. Open **Settings → Transcription**. If you installed an earlier CPU version, choose **Update Trelis for Apple silicon**.
2. Turn on **Keep Trelis ready in the background**. If macOS requests approval, choose **Open Login Items** and allow Oats. Check this setting again after replacing a preview build.
3. Wait for **Trelis is ready for your next meeting**. You can quit Oats. The helper loads Trelis at sign-in and prepares it again between meetings. It uses memory while idle and never opens the microphone or captures system audio.

You can record while Trelis loads or if the helper is unavailable. First words may take longer. The opening words are a draft from the same model pass. The complete segment replaces them in the live view. Only completed segments go into the saved transcript.

Turn the setting off between meetings to release the idle model. The option requires Apple silicon and the full MLX speech setup. Intel Macs and English-only setups use their existing paths.

## Try a first recording

1. Choose a language and start **New note**. Allow microphone and system audio access when asked. Check both permissions in **System Settings → Privacy & Security**.
2. Open **Transcript**. Speak and play an audio clip to check that both tracks work. Finish the recording, then reopen the note to check playback and the saved transcript.
3. To try dictation, go to **Settings → Dictation**, record, stop and copy the result into your destination app.

If setup fails, check disk space and connectivity, review `~/Library/Application Support/STTApp/mac-setup.log` locally and retry. An existing working setup stays in place on failure.

Setup downloads public dependencies and models. Speech recognition runs locally. User data defaults to `~/Library/Application Support/STTApp`. Replacing the app leaves saved data in place. Recordings from the isolated Trelis-only experiment stay in its separate workspace.

## How quickly did the first words appear?

The [0.9.4 disk image test](https://github.com/Ripplescale/Oats_Transcription_Platform/actions/runs/52378771112/job/162013547568) used a hosted virtual Apple M1. It replayed the same 100 seconds of public speech in real time on two simulated tracks. The times below start when the replay begins and end when the worker publishes text. Drawing it on screen can take longer.

| Trelis at recording start | First computer words | First microphone words | Both opening segments complete |
| --- | ---: | ---: | ---: |
| Loading from scratch | 21.74 s | 21.78 s | 29.11 s |
| Already prepared | 8.93 s | 8.99 s | 12.71 s |

Preparation took 23.42 seconds before the second replay. The same model, precision and decoding settings were used in both runs. Auto confirmed the switch to Tamil at 30 seconds and the return to Hinglish at 70 seconds. The prepared run covered the full 100 seconds on both tracks and finished 5.66 seconds after the replay ended. This checks timing and coverage. It does not measure word accuracy.

The test also mounted the disk image, checked the ad hoc signature, launched the app and upgraded an English-only setup to full speech. The installed worker reused the loaded model through both the login helper and the app-only path. The test simulated permission to run the helper. With startup disabled, the packaged helper exited without opening Oats.

## What still needs a physical Mac

- Approve the helper in Login Items, sign out and back in, and start a meeting after Oats has been closed. Measure time from clicking Record to the first words on screen. Check memory pressure alongside Office and a calling app over a 90-minute meeting.
- Verify first-run permissions, denial and regrant, device switching, sleep and wake, pause and resume, and playback of both tracks. A silent system stream can mean a silent call or denied capture. A passed synthetic test cannot distinguish those cases.
- Test optional multilingual setup on clean Macs and confirm speaker traces against a recording. Windows-only features include Teams and Zoom recording prompts and active-speaker names, the global dictation shortcut and typing into another app, the native Claude launch and the Windows updater. Use manual copy or export on Mac.
- For a public release, verify all third-party notices, sign the bundled executables with a Developer ID certificate, notarize, staple, check Gatekeeper on a clean Mac and perform an upgrade and rollback test.

## Build and verify

Use a native Mac matching the desired architecture, Xcode command line tools, Rust stable, Node 22 and pnpm 9.15.9. The [preview workflow](../.github/workflows/oats-macos.yml) is the reference. From the repository root run

```bash
pnpm --dir frontend install --frozen-lockfile
bash scripts/prepare-macos.sh
python3 -I -B scripts/stage-live-english.py frontend/src-tauri/binaries/mac-setup/stt_lab/live-english
bash scripts/prepare-macos.sh --check
cd frontend
NEXT_PUBLIC_OATS_MAC=1 NEXT_PUBLIC_OATS_LIVE_PREVIEW=1 pnpm exec tauri build --bundles app,dmg -- --locked
```

The app is under `target/release/bundle/macos` and its disk image is under `target/release/bundle/dmg` at the repository root. Standalone preview runs upload test artifacts. The [stable release workflow](UPDATES.md) publishes the verified Apple silicon image alongside Windows.
