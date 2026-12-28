# Oats memory use during a call

Oats keeps a local copy of the speech model in RAM while it turns speech into words. Smaller temporary buffers make room for other apps, particularly during long calls. They do little to change the size of that model.

**A 32 GB PC can still run low.** If Excel, PowerPoint and the calling app leave 5 GiB available when Oats opens, Oats skips background loading. When the call starts, Oats loads the model for live transcription. Loading then can delay the first words. Once the model is working, it needs the same space as it would on an otherwise empty desktop. That leaves roughly 1 GiB for everything else that needs more memory. If Windows has to keep moving data between RAM and disk, switching slides and editing cells can feel slow. CPU and graphics contention can also cause lag.

## What changed

- On Windows, Oats prepares the meeting model and dictation interface in advance only with more than 16 GiB installed and at least 8 GiB available. Setting `OATS_LOW_MEMORY=1` forces on-demand loading. These thresholds control advance loading only.
- Oats checks idle workers every 30 seconds. It releases them below 4 GiB available, or after 10 idle minutes even on a roomy PC. On small PCs, dictation releases its worker as soon as the session ends. Once a meeting owns the preloaded model, this cleanup cannot interrupt it.
- Oats processes smaller groups of audio frames, shares timing records across worker passes and streams checkpoints to disk. The same model, audio windows, decoder prompts, recording and recovery rules stay in place.
- Live rendering keeps review text and speaker labels. Completed, imported historical meetings can leave the workflow's memory. Opening an older note uses the locally saved workspace. Recovery, retries and incomplete imports keep their original job pointers.

## What we measured

Windows laptop with Intel Arc 140V graphics. The tests used synthetic data and local models. One MiB is 1,048,576 bytes and 1,024 MiB make one GiB.

| Measurement | Before | After |
| --- | ---: | ---: |
| Trelis worker after three 10-second windows | 4,126.9 MiB | 4,127.2 MiB |
| Highest working set sampled during decoding | 4,143.7 MiB | 4,135.9 MiB |
| Process peak private committed memory | 4,397.0 MiB | 4,372.5 MiB |
| Process startup peak working set | 5,036.1 MiB | 5,037.4 MiB |
| Temporary audio feature allocations | 31.81 MiB | 5.51 MiB |
| Three journal snapshots of a simulated 90-minute call | 40.80 MiB | 7.75 MiB |
| Writing one 2.28 MiB checkpoint | 15.08 MiB | 0.03 MiB |
| Assembling 10 seconds of mono audio at 48 kHz | 5.81 MiB | 3.52 MiB |

The first four rows describe the speech process. The rest are isolated allocation peaks during different steps. **Do not add the rows.** Process working set measures physical RAM mapped into a process. Private commit includes pages that may be on disk. Neither measures total system memory including graphics, the web view or other applications. Small differences can be measurement noise.

The sustained worker footprint remained about **4.03 GiB**. A separate startup measurement found an unused preloaded worker at 3,266 MiB. Skipping that preload can avoid about **3.19 GiB while idle**. Active use still has to pay for the model.

The paired GPU check used three 10-second synthetic sine waves capped at 24 tokens. The before and after runs produced the same feature bytes and token hashes. The long-call check used 10,800 journal entries across two tracks and 1,080 synthetic segment records. The saved JSON was byte-identical. No physical meeting or simultaneous Office workload was benchmarked. Mac memory still needs measurement.

## Reproduce

Use the private Python environment of a configured Windows install. Run each revision in a fresh process with the same cached models.

```powershell
$root = Join-Path $env:LOCALAPPDATA STTApp
$config = Join-Path $root runtime.json
$runtime = Get-Content $config -Raw | ConvertFrom-Json
$python = $runtime.python_executable
if ($runtime.models.trelis.python_executable) { $python = $runtime.models.trelis.python_executable }
& $python -B stt_lab/tools/profile_worker_memory.py --minutes 90
& $python -B stt_lab/tools/profile_direct_openvino.py --config $config
```

The GPU profiler also accepts `--lab-root` pointing to another trusted revision of `stt_lab`. Copy the metadata profiler to the baseline tools directory when comparing older code.

For a real laptop comparison, repeat the same call audio with the same presentations, spreadsheets and browser tabs open. Start from a closed app, then measure at idle, first words, steady speech, 30 and 90 minutes, and after stopping. Record available system RAM, private working set of each Oats process, shared GPU use, disk paging, transcript delay and any missing audio. Test both plugged in and on battery.

## A smaller model during live transcription

The largest sustained cost is the model. Think of it as the reference book Oats keeps open while listening. Oats needs space for the book even when there is only a short sentence to process. Shrinking the scratch space around it helps with sudden spikes. To make the book itself smaller, we also tested storing the model's numbers in eight bits each instead of sixteen.

| Intel GPU, one speech worker | Current FP16, cached | INT8, first run | INT8, cached |
| --- | ---: | ---: | ---: |
| Two weight files on disk | 2.87 GiB | 1.44 GiB | 1.44 GiB |
| RAM after the third synthetic window | 4,127.2 MiB | 2,863.9 MiB | 2,708.4 MiB |
| Processing time for each 10-second window | 4.40 / 2.93 / 3.19 s | 6.59 / 9.08 / 6.24 s | 6.02 / 10.67 / 4.35 s |

The smaller version used **1.23 to 1.39 GiB less RAM, about 31–34% of the speech worker**. Both INT8 tests ran on the same Windows laptop with a generated tone and a 24-token cap. The experimental version spent another 97 seconds compiling on its first run and 64 seconds in the compile call even when both components reported cache hits. Those seconds are excluded from the window times. Other work on the computer varied between runs, so these times are indicative only.

**The preview keeps the current model.** If both tracks have speech, Oats may have two pieces of audio to finish every ten seconds. Taking six seconds each could put the transcript two seconds further behind every ten seconds. Matching token hashes on a tone cannot tell us whether the smaller model gets names, numbers and mixed Hindi and English right. Test both versions on representative speech with matching caches and Office load, and check whether the delay grows over a call, before offering the smaller model for daily use.

To reproduce the experiment separately on a supported Windows Intel GPU, run the command below with the same Python environment as above, with OpenVINO and NNCF available. This can take several minutes. It requires at least 8 GiB free in the temporary directory and 7 GiB available RAM to start each stage. The benchmark stops its own child if available memory falls below 4 GiB. These safeguards apply only to experiments. An active Oats transcription is never put on hold by the memory policy.

```powershell
& $python -B stt_lab/tools/profile_int8_openvino.py --config $config
```

The experiment checks the original model, builds a temporary copy and runs with and without a cache. It never activates the copy. If Windows locks a GPU cache file during cleanup, the benchmark reports the leftover temporary folder on standard error.
