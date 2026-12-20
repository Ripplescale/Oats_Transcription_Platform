# Oats on a busy laptop

The goal is for Oats to transcribe both sides of a call as it happens, keep the whole app below 3,000,000,000 bytes of RAM and preserve the words that Trelis recognizes. These are test results. They do not certify that goal on every laptop.

## Why a 32 GB laptop can still lag

If PowerPoint, Excel, your browser and the operating system are using 30 GB, all the other apps share the remaining 2 GB. If Oats needs 4 GB, the system has to free memory. Moving data out of RAM and bringing it back can make both the call and Office feel slow. Even an app under 3 GB can cause pressure on a laptop with only 2 GB left.

The largest expense is keeping the speech model ready. Ten seconds of mono 16 kHz 16-bit audio takes 320,000 bytes. Two tracks take 640,000 bytes. Removing that audio would save less than a megabyte. The original Windows model weights alone occupy 3,086,983,942 bytes on disk.

## What changed

We kept [the same Trelis model](https://huggingface.co/Trelis/whisper-hinglish-preview/tree/eab1188fd2d0e91f2584229b32b3bfe1901c896c), its vocabulary and language settings. The Apple silicon worker represents large rows of model numbers with eight bits per value plus a scale and offset for each small group. This approximation is called quantization. It changes some numbers slightly, so comparing the words is essential.

The Mac GPU can start the next calculation while the CPU reads the previous result. When both tracks are ready, they can share the same model in one pass while keeping their own words and context. A completed track stops consuming extra decoding steps. A single ready speaker starts right away. There is no memory-triggered deferral or model switch.

## What the numbers mean

A pair has ten seconds of audio from each side at the same time. It must finish in less than ten seconds to keep up. A four-second result means four seconds of processing after enough audio arrives. The live profile starts with two five-second windows and then uses ten seconds per window. Model startup, audio collection and screen updates also affect when the first words appear.

| Test | English pair A | English pair B | Hindi pair | Peak worker RAM |
| --- | ---: | ---: | ---: | ---: |
| Apple GPU, half precision | 4.50 s | 4.57 s | 14.59 s | 3.99 GB |
| Apple GPU, eight bits, first implementation | 4.78 s | 4.83 s | 12.15 s | 2.66 GB |
| Intel Mac CPU, eight bits | 35.57 s | 32.72 s | 31.55 s | 3.18 GB |
| Windows hosted CPU, eight bits | 24.28 s | 24.43 s | 31.51 s | 2.71 GB |
| Apple GPU, eight bits, overlapping calculations | 4.32 s | 4.21 s | 9.17 s | 2.64 GB |
| Apple GPU, smaller temporary cache | 4.76 s | 4.92 s | 8.87 s | 2.60 GB |
| Apple GPU, worker API with overlapping calculations, sequential tracks | 3.81 s | 3.86 s | 8.27 s | 2.61 GB |

[First four rows](https://github.com/Ripplescale/Oats_Transcription_Platform/actions/runs/50658603547) · [Apple scheduling experiment](https://github.com/Ripplescale/Oats_Transcription_Platform/actions/runs/50659677031) · [Worker API check](https://github.com/Ripplescale/Oats_Transcription_Platform/actions/runs/50660241980)

The experiments used separate hosted machines. In the scheduling experiment, both voices on the Hindi pair took 13.66 s with the ordinary eight-bit implementation on that same Mac. The scheduling changes cut that to 9.17 s with the standard cache or 8.87 s with a smaller cache. Only the final row includes the Oats worker API. That run took 15.33 s to load, then 3.82 s to decode the first clip. It reused the same model across all three language modes. The median processing time for a single ten-second clip was 2.13 s.

## How we checked the words

We compared matching audio hashes and prompts with the original full-precision Trelis output. The test has nine public recordings, with 40 Indian English, 73 American English and 36 Hindi words in the human reference. An extra 19-word sample joined two of the recordings to exercise the Hinglish prompt. It is artificial and shares words with the other samples.

All ten normalized transcripts matched in the optimized Apple trials. One Indian English clip differed in the raw text. The original and optimized transcriptions each had 18 word edits against 149 words on the nine separate recordings. Each also had nine edits on the joined sample. All six paired outputs matched the original text exactly in the scheduling and worker API trials. Matching the reference engine does not mean the transcript is error-free. Natural Hinglish, names, numbers, room noise, back-to-back speakers and long meetings still need broader coverage.

## Windows findings

The earlier Windows laptop test used an Intel GPU, generated audio and a short token cap. The eight-bit copy reduced the worker from 4.33 GB to 2.84 GB after the third synthetic window, but one ten-second input took 10.67 seconds. Its measurements cannot establish a Windows speed baseline for real speech. [Windows measurements](../../docs/MEMORY.md) cover why the previous compact version was rejected.

With synthetic speech, fixing the input shape on a small part of the Windows encoder reduced the measured warm peak from 584.3 to 527.3 MiB but increased median processing time from 34 to 213 ms. Releasing scratch space every time brought the peak down to 507.8 MiB but took 1,667 ms. Both variants changed the intermediate tensor. These figures cover the audio front end and one of 32 encoder blocks. They cannot predict how much memory the entire app would save or how many words would change. The installed Windows paths remain unchanged. The laptop had too little free memory for the full Windows comparison. The test harness declined to start a second GPU worker. This guard applies only to a benchmark process and cannot pause a live transcript.

## Limits and release checks

RAM is reported in decimal GB. For a Mac the worker comparison uses the largest of the physical footprint, resident process memory and MLX allocation peak. Adding them would double-count the same memory. The result includes the model and temporary buffers. The desktop app, audio capture, WebKit helpers and other processes also use memory.

Before making any option the default, compare the identical two-track recordings on the Windows Intel GPU and physical Macs with Office open. Check first words, steadily growing lag, complete transcripts and total memory across the app and helpers over a full meeting. Keep the tested language prompts and token limits unchanged. A fast average does not excuse dropped words or a growing queue.

## Repeating the test

The test branch workflow `trelis-native.yml` runs the pinned checkpoint on public audio. Download and extract the report artifacts from one full run to a single folder. Run `python scripts/trelis_native/compare.py <folder>` from the repository root. The comparison rejects a different revision, prompt or audio. The reports exclude the speech files and transcript text. The Windows GPU probe at `stt_lab/tools/profile_live_openvino.py` is separate and opt-in.

For the installed Windows Intel GPU, prepare the same verified public speech in a separate directory using `scripts/trelis_native/prepare.py fixtures` with `RUNNER_TEMP` set to a test directory. The resulting `trelis-probe` folder holds only public fixtures. On an idle machine run the Oats Python with `stt_lab/tools/profile_live_openvino.py --config <runtime.json> --full --fixtures <trelis-probe> --report <new-report.json>`. Add `--watch-pid` for an idle worker if present. The probe verifies the original graphs, runs each side sequentially and creates a report compatible with the same comparison tool. The 9 GiB free-memory startup guard allows for compiling a separate copy. No test input comes from a personal meeting. This separate process does not alter the active installation or its cache.
