# oats

**Local multilingual meeting transcription and Hindi–English dictation.**

Record a call and take notes, or speak into the app where you are already writing. oats runs speech recognition locally and keeps your recordings, notes and transcripts on your computer.

*I listen and I don't judge.*

**[Download for Windows](https://github.com/Ripplescale/Oats_Transcription_Platform/releases/latest/download/Oats-Setup.exe)** · [Windows setup](docs/COMPLETE_SETUP.md)

**[Download for Mac (Apple silicon preview)](https://github.com/Ripplescale/Oats_Transcription_Platform/releases/latest/download/Oats-arm64.dmg)** · [Mac setup](docs/MACOS.md)

[Releases](https://github.com/Ripplescale/Oats_Transcription_Platform/releases) · [How it works](docs/HOW_IT_WORKS.md)

![oats workspace with notes, recording playback and an expandable transcript](docs/assets/xx-workspace.png)

*Screenshots use fictional conversations and notes.*

**Explore:** [Transcription](#meeting-transcription) · [Dictation](#dictation-into-another-app) · [Notes and organisation](#notes-and-organisation) · [Install and update](#install-and-update)

The feature guide below describes Windows. The [Mac preview](docs/MACOS.md) supports live Hinglish and Tamil switching on Apple silicon with macOS 15 or newer. It can keep Trelis ready between meetings for faster first words. Mac dictation uses copy and paste.

## Two ways to use oats

| | Meeting transcription | Dictation |
| --- | --- | --- |
| Use it for | Calls, interviews, discussions and meeting notes | Writing messages, emails and documents by speaking |
| Audio input | Your microphone and computer audio, saved as separate tracks | Your default Windows microphone |
| Text destination | A saved transcript alongside your notes and recording | The focused text field in another app |
| Start | **New note**, or accept a Zoom/Teams recording prompt | **Ctrl + Alt + Shift + D**, or a supported Copilot key |
| Model | Trelis, Nemotron, or IndicConformer, based on the selected or detected language | Trelis |
| What is kept | Audio, notes, transcript versions and corrections | The last result remains available in Settings; no meeting is created |

## Meeting transcription

### Record and take notes

- **Import a recording.** On Home, drop one file onto the window or click **Import**. Choose the spoken language and select **Transcribe**. Oats keeps a local copy in a new note in the selected folder. The file stays on your computer and the language choice applies only to this note. A mixed recording is treated as one audio source.
- **Capture both sides of a call.** Microphone and computer audio are recorded separately, with timing information for playback and recovery.
- **Write while recording.** Notes autosave independently of transcription. You can return to Home and browse other notes while a meeting continues recording.
- **Choose when to transcribe.** A compatible Intel GPU supports Trelis updates during recording. Nemotron offers 20-second recording windows for 26 languages, including Japanese, Spanish, German, and French. CPU Trelis, IndicConformer, and deferred sessions run once the recording is saved.
- **Get the first transcript sooner.** On a compatible Windows Intel GPU, oats starts loading Trelis in the background when the app opens. The first meeting can use that worker even if loading is still in progress.
- **Choose how to set the spoken language.** Pick a language in **Settings → Transcription**, or set up **Auto language** to check for language changes as you record. Live Auto starts with Hinglish and can correct the draft after two strong checks agree. English, Hindi, and Hinglish use Trelis. Nemotron handles Japanese, Spanish, German, French, and 22 other languages. IndicConformer handles the 21 other supported Indian languages.
- **See the opening words sooner.** Live Trelis transcription processes the first ten seconds of each meeting in two five-second windows, then switches to ten-second windows. When you stop, it processes the remaining audio. Older runtimes that lack either window length keep their supported fixed setting. For deferred transcription and saved-audio replays, you can choose a fixed window of 5, 10 or 20 seconds.
- **Start from a call prompt.** Supported Zoom and Teams desktop activity can show **Record call / Dismiss**. You decide whether to record; oats does not automatically join or record a meeting. [Detection coverage](docs/MEETING_DETECTION.md).

### Review and reuse the conversation

- **Read Hindi and English together.** Trelis preserves mixed Hindi/English scripts. Microphone and computer-audio bubbles identify recording sources, not individual people.
- **Listen and correct.** Keep playback, original recognition and your corrections together. A correction does not erase the original model output.
- **Retry saved audio.** If recognition fails, retry the saved recording without asking everyone to repeat the call. Suspicious repetition and length-limited output can trigger bounded retries using surrounding audio or shorter pieces.
- **Create another transcript version.** Under **Tools → Transcription & versions**, choose the spoken language and reprocess the recording. Each version retains its notes and corrections.
- **Export or hand off.** Export TXT, Markdown or JSON, or prepare a transcript for Claude. You choose when to copy, attach and send it; oats does not automatically submit a summary request.
- **See who is speaking.** On Windows, Oats reads the active-speaker indicator in supported Teams and Zoom desktop meeting windows. When one name covers most of a Trelis transcript window, it appears on that window. Oats also estimates numbered speakers from computer audio. Expand a speaker label to see turn times and overlap. Quiet voices and interruptions can be missed.

### How transcription works

```mermaid
flowchart TD
    A["Record audio<br/>and take notes"] --> B["Save microphone<br/>and computer audio"]
    B --> C["Selected local model<br/>Trelis, Nemotron, or IndicConformer"]
    C --> E["Review and correct<br/>Notes + audio playback"]
    E --> F["Export or send to Claude<br/>You choose what to share"]
```

Loading, inference, and queued work add delay after a recording window. In live mode, the same job finishes any remaining saved audio once capture stops.

**Audio is saved before recognition.** Recording continues independently of model loading or transcription. Other transcription work can queue.

The speech checks include a conservative speech detector and a quiet-microphone policy. Very quiet microphone speech can be omitted from the transcript, while the source audio is retained. Automatic checks and retries help with review; they do not establish that every word is correct. See the [detailed processing flow](docs/HOW_IT_WORKS.md#how-each-piece-of-audio-becomes-text).

![Fictional transcript showing computer and microphone audio in separate bubbles](docs/assets/oats-transcript-bubbles.png)

## Dictation into another app

1. Keep oats running, including in the system tray.
2. Click the text field where you want to write.
3. Press **Ctrl + Alt + Shift + D** and speak.
4. Confirmed text is typed into that field while dictation continues. Press the shortcut again, or **Stop**, to finish the remaining words.

The **Copilot key** can use the same toggle when it emits the supported **Win + Shift + F23** signal. Check **Settings → Dictation** for shortcut availability; use the fallback shortcut if your laptop or Windows configuration does not support the Copilot key.

### What to expect

- **A movable slim pill.** The floating indicator shows microphone activity, status, Stop and Cancel. Drag its grip to move it; oats remembers the position.
- **Confirmed words, with a delay.** The Trelis worker compares successive recognition results and types words that agree. Tentative trailing words stay pending; pauses and Stop help finish the tail. This is not instant, guaranteed word-by-word output.
- **Focus stays with you.** Moving the mouse or dragging the indicator does not alone interrupt insertion. Changing apps or text fields, clicking to move the caret, or editing with the keyboard can stop automatic typing to protect the destination. oats does not follow you across tabs or force focus back.
- **A copy fallback.** If insertion is interrupted or unavailable, the result remains available to review and copy. Words already typed are kept. Starting dictation from Settings produces a result to copy rather than typing into another app.
- **Local model reuse.** The model can prepare while speech work is idle and be reused across dictations. Cold starts and CPU mode can still be slow. Finish meeting recording and local speech processing before starting dictation.

Dictation uses the default microphone and is limited to two minutes per session. It does not create a saved meeting. See the [dictation guide](docs/DICTATION.md) for input safeguards, model lifecycle and compatibility details.

## Notes and organisation

| Feature | What you can do |
| --- | --- |
| Projects and folders | Group meetings and notes, move them between projects, and browse your library |
| Tags and search | Tag notes and filter within a folder; search titles, note previews and tags |
| Rich notes | Use bold, italic, underline, strikethrough, highlighting, links, headings, lists, quotes and horizontal rules |
| Editable titles | Rename a meeting directly from its notes page, including after recording has finished |
| Project memory | Find source-linked excerpts from saved notes and project references |
| Optional project Vault | Keep verified names, terms, quantities and their supporting sources; entries do not silently rewrite transcripts |
| User / Dev views | Use the uncluttered User view or expose processing diagnostics in Dev view |
| Saved-audio recovery | Recover interrupted recordings, retry recognition, or explicitly delete recovery audio while keeping saved notes and text |

<details>
<summary>See the notes library</summary>

![oats notes library grouped by project](docs/assets/xx-library.png)

</details>

## Install and update

### First installation

Download **[Oats-Setup.exe](https://github.com/Ripplescale/Oats_Transcription_Platform/releases/latest/download/Oats-Setup.exe)**, open it and click **Install oats**. It installs the latest stable release directly and downloads the speech files from GitHub. No Python installation, terminal commands or account setup are needed for the core workflow.

| Requirement | Guidance |
| --- | --- |
| Operating system | Windows x64; Windows 11 recommended. The published installer does not support Windows ARM or macOS |
| Memory | At least 16 GB RAM; 32 GB recommended for live Trelis transcription |
| Free disk space | Keep at least 40 GB free for the download and installation |
| Initial download | About 15 GB, including the speech models and runtime |
| Live Trelis processing | A compatible Intel GPU and current driver; CPU mode works after meeting recording and can be slow for dictation |

Once setup is complete, recording and speech recognition can run without internet. To prepare another PC without internet, choose **Download for another PC** and transfer the whole download folder. See the [short installation guide](docs/COMPLETE_SETUP.md) for both cases.

### Already installed?

Use the app's update notification or **About → Check for updates**. You choose when to download and install. Updates keep your speech models and local work. Quit any other copies of oats first.

On Mac 0.9.4 or earlier, install the [first Mac release with in-app updates](docs/MACOS.md#update-oats) from its disk image once it's available. Future updates can run directly from oats.

If a download is interrupted, reopen setup and choose the same download folder. If a meeting says **Transcription needs attention**, update oats, open **Tools → Transcription & versions**, and retry the saved audio. [Setup and repair help](docs/COMPLETE_SETUP.md#if-transcription-says-needs-attention).

## Privacy and practical limits

- **Speech recognition runs locally.** Recordings are not automatically sent to a transcription or summary API. Setup and update checks/downloads use the network; any content you send through Claude or an exported file is your choice.
- **Local does not mean encrypted by oats.** Protection depends on Windows permissions, device encryption and your backup settings. Read the [privacy policy](PRIVACY_POLICY.md) for storage and retention details.
- **Review important details.** Names, numbers, units, overlap and quiet speech can be wrong. A completed transcript means processing finished, not that a person verified it.
- **Hardware affects timing.** Startup, model loading, retries and queued jobs add delay. Performance on one development laptop is not a guarantee for another PC or a long call. [Measurements and validation limits](docs/HOW_IT_WORKS.md#models-and-timing).
- **Other integrations.** Outlook calendar sync, automatic meeting recaps, voiceprint identification, screen video and shared workspaces are outside the current release.
- **Managed PCs have their own policies.** The app uses signed updater artifacts, but corporate endpoint-security acceptance is separate from download/signature verification.

## Documentation and development

| Guide | Contents |
| --- | --- |
| [Install oats](docs/COMPLETE_SETUP.md) | Download, requirements, offline transfer, updates and repair |
| [How it works](docs/HOW_IT_WORKS.md) | Capture, transcription windows, retries, versions, speakers and storage |
| [Dictation](docs/DICTATION.md) | Shortcuts, live delivery, focus rules and local model lifecycle |
| [Meeting detection](docs/MEETING_DETECTION.md) | Zoom/Teams prompts and detection limits |
| [Developer setup](docs/DEVELOPER_SETUP.md) | Building and running from source |
| [Contributing](CONTRIBUTING.md) | Contribution workflow and checks |
| [Speech runtime](stt_lab/README.md) | Local model and worker tooling |
| [Releases](https://github.com/Ripplescale/Oats_Transcription_Platform/releases) | Published installers, signatures and release notes |

oats uses **Tauri/Rust**, **Next.js/React**, **SQLite** and local **Python** speech workers. The app was previously named xx; its existing `com.sttapp.local` identity and `STTApp` data directory are retained for upgrade continuity. Private recordings, credentials and model weights are not committed to the source repository; redistributable model bundles are hosted as GitHub release assets.

## Attribution

Based on [Meetily Community](https://github.com/Zackriya-Solutions/meetily), pinned at `a2cb62e827da7ef59f65064c97233efb2313878e` (`v0.4.1`). The upstream **Copyright (c) 2024 Zackriya Solutions** and [MIT license](LICENSE.md) are preserved. This fork is independent of Meetily's commercial product. Model and runtime licenses are separate; see [third-party attribution](docs/ATTRIBUTION.md).
