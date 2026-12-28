# Live Auto language return check

Auto starts on Trelis. Once another language is active, a 98% or stronger Hindi or English result after a low-confidence window can trigger a second pass if the following audio is inconclusive. The detector looks for a one-second pause, then checks two adjacent five-second clips ending at that pause. The trigger is discarded if both replacement clips qualify. Each must have at least 2.5 seconds of voiced speech, 95% confidence and a 25 percentage point margin. A different detected language or competing speech tracks block this retry. Urdu and Punjabi remain distinct routes.

## Paired public-audio evaluation

The comparison used the same audio and polling schedule before and after the pause check. Silero and AmberNet ran locally. Identical audio windows reused their raw detection results. A replay of the native decision rules tracked switches on the audio clock. Times exclude compute time and interface updates.

| Test | Prior adaptive policy | With pause check |
|---|---:|---:|
| First Gujarati to Hinglish return, simulated desktop polling | 70.6 s | 19.6 s |
| First Gujarati to Hinglish return, five-second polling | 72.6 s | 17.6 s |
| Second Gujarati to Hinglish return, simulated desktop polling | 35.88 s | 35.88 s |
| Returns after Spanish, French and Tamil, same excerpt | Missed | 19 s each |
| Original Tamil to Hinglish replay, five-second polling | 13 s | 13 s |
| Confirmed target blocks in nine constructed sequences | 18 of 23 | 21 of 23 |
| Matching confirmations on 132 supported source clips | 69 | 70 |

Across 170 scenarios, no previously correct confirmation was lost or delayed. Neither policy changed away from Hinglish on the 12 original conversational clips starting on Trelis, silence or three brief Gujarati insertions. Both chose Gujarati in the two-track overlap control. The short Spanish to French to Spanish sequence still missed the French transition.

The 505-second montage joins [FLEURS](https://huggingface.co/datasets/google/fleurs) Gujarati test speech and [CoSHE-500](https://huggingface.co/datasets/Trelis/CoSHE-500) conversational Hindi-English clips. In the first return, the speech changed at 107.4 seconds. The first strong result arrived at 124 and expired after 30 seconds. The 94.77% result at 154 was below threshold. Two later strong checks at 172 and 178 caused the delay. Rechecking the pause at 124 yielded 96.78% and 95.68% on separate audio, confirmed at 127. The revised correction starts at 114, leaving 6.6 seconds before the first verified boundary.

In 23 additional stress cases, the revised check confirmed five of six time-shifted returns versus one before, and the same four of eleven additional short Hinglish passages. It added no switches on six steady-language controls. These are development cases. The improved examples reuse one conversational passage with different preceding languages and timing. Short clips can end before a confident pair is available. These counts measure routing and provide no word error rate estimate.

## Running a local check

Use a mono 16 kHz PCM16 WAV and the Oats Python environment with verified local Silero and AmberNet assets. The cursor is the end of a possible first strong check when another language is active. The tool reads only the relevant excerpt and prints evidence without changing a transcript.

```powershell
python -B stt_lab/tools/audit_hinglish_return.py sample.wav --runtime "$env:LOCALAPPDATA\STTApp\runtime.json" --cursor 124
```

For the five-second schedule, use `--window 5 --followup 5 --cursor 120`. The check assumes an eligible live route and shows a single decision. Audio and model files are not included.
