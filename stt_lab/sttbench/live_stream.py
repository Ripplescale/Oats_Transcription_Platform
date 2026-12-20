"""Incremental offline inference. Each meeting has one model and two isolated streams.

Only closed utterances are durable transcript segments. A crash discards the
decoder state and replays the current utterance from its last committed cursor.
"""
from __future__ import annotations

from contextlib import contextmanager
from functools import lru_cache
import importlib.metadata
from pathlib import Path
import sys
import wave

from sttbench.manifest import file_digest
from sttbench.runtime.sherpa import VERSION, verify_assets

RATE = 16000
MAX_SECONDS = 20
# Wait for a short pause to avoid cutting through words. Bound a monologue,
# including the amount which would need replay after an interrupted job.
PAUSE_SECONDS = .72
FLUSH_SECONDS = .96


@lru_cache(maxsize=1)
def _filter_48k():
    import numpy as np
    # The 1:3 low-pass prototype used by resample_poly (61 taps, beta=5).
    # Avoid importing scipy.signal on the latency-sensitive first 48 kHz frame.
    kernel = np.sinc(np.arange(-30, 31) / 3) * np.kaiser(61, 5)
    return (kernel / kernel.sum()).astype(np.float32)


def decimate_48k(pcm):
    import numpy as np
    return np.convolve(pcm, _filter_48k(), mode="full")[30:30 + len(pcm):3]


@lru_cache(maxsize=1)
def _filter_44100():
    """160 phases of the same Kaiser low-pass filter used by resample_poly."""
    import numpy as np
    # 16000/44100 reduces to 160/441. A centered prototype extends ten
    # output samples either way. Normalize before converting to float32.
    radius = 10 * 441
    kernel = np.sinc(np.arange(-radius, radius + 1) / 441) * np.kaiser(2 * radius + 1, 5.)
    kernel = (kernel / kernel.sum()).astype(np.float32) * 160
    # For output i, the source center is i*441/160. The fractional
    # position repeats every 160 samples. At most 56 samples contribute.
    phase = (np.arange(160) * 441) % 160
    indices = radius + phase[:, None] - np.arange(-27, 29) * 160
    valid = (indices >= 0) & (indices < len(kernel))
    coefficients = np.zeros(indices.shape, np.float32)
    coefficients[valid] = kernel[indices[valid]]
    return coefficients


def resample_44100(pcm):
    """Convert mono 44.1 kHz live packets without loading SciPy during a call."""
    import numpy as np
    count = (len(pcm) * 160 + 440) // 441
    result = np.empty(count, np.float32)
    if count == 0:
        return result
    coefficients = _filter_44100()
    frames = np.lib.stride_tricks.sliding_window_view(np.pad(pcm, (27, 28)), 56)
    # Block size is a multiple of the phase count. Bound the scratch buffer
    # even on a long packet and accumulate taps in input order.
    for start in range(0, count, 1600):
        stop = min(start + 1600, count)
        block = frames[np.arange(start, stop) * 441 // 160]
        full = len(block) // 160 * 160
        if full:
            block[:full].reshape(-1, 160, 56)[:] *= coefficients
        if full < len(block):
            block[full:] *= coefficients[:len(block) - full]
        np.cumsum(block, axis=1, out=block)
        result[start:stop] = block[:, -1]
    return result


def _windows_call_thread():
    """Return a priority setter for this thread only, when at least two CPUs are allowed."""
    if sys.platform != "win32":
        return None
    import ctypes as ct
    kernel = ct.windll.kernel32
    process = ct.c_void_p(kernel.GetCurrentProcess())
    thread = ct.c_void_p(kernel.GetCurrentThread())
    allowed, system = ct.c_size_t(0), ct.c_size_t(0)
    if (kernel.GetPriorityClass(process) != 0x20 or kernel.GetThreadPriority(thread) != 0
            or not kernel.GetProcessAffinityMask(process, ct.byref(allowed), ct.byref(system))
            or allowed.value.bit_count() < 2):
        return None
    return lambda level: kernel.SetThreadPriority(thread, level)


@contextmanager
def catch_up(late):
    """Temporarily favor one live decoding step. Leave all other work at normal priority."""
    setter = None
    if late:
        try:
            candidate = _windows_call_thread()
            if candidate is not None and candidate(1):  # THREAD_PRIORITY_ABOVE_NORMAL
                setter = candidate
        except (AttributeError, OSError):
            # A host may disallow scheduling hints. Always transcribe.
            pass
    try:
        yield
    finally:
        if setter is not None:
            try:
                if not setter(0):  # THREAD_PRIORITY_NORMAL, including cancellation
                    setter(0)
            except OSError:
                print("Could not restore the worker thread priority", file=sys.stderr, flush=True)


class QuietSpeech:
    """Raise only verified quiet speech on the decoder's copy, up to twentyfold."""

    def __init__(self, receipt):
        self.receipt = receipt or {}
        self.detector = None
        self.disabled = not self.receipt.get("model_path")

    def speech(self, samples):
        if self.disabled:
            return False
        try:
            if self.detector is None:
                import sherpa_onnx
                path = Path(self.receipt["model_path"])
                digest = self.receipt["model_sha256"]
                if (digest != "1a153a22f4509e292a94e67d6f9b85e8deb25b4988682b7e174c65279d8788e3"
                        or not path.is_absolute() or file_digest(path) != digest):
                    self.disabled = True
                    return False
                settings = sherpa_onnx.VadModelConfig()
                settings.silero_vad.model = str(path)
                settings.silero_vad.min_speech_duration = .096
                settings.silero_vad.min_silence_duration = .1
                settings.silero_vad.threshold = .35
                settings.sample_rate = RATE
                settings.num_threads = 1
                if not settings.validate():
                    self.disabled = True
                    return False
                self.detector = sherpa_onnx.VoiceActivityDetector(settings, buffer_size_in_seconds=4)
            # A shared detector must never carry context from one track into another.
            self.detector.reset()
            for offset in range(0, len(samples), 512):
                self.detector.accept_waveform(samples[offset:offset + 512])
            self.detector.flush()
            found = not self.detector.empty()
            while not self.detector.empty():
                self.detector.pop()
            return found
        except (ImportError, AttributeError, KeyError, OSError, RuntimeError, TypeError, ValueError):
            # An unavailable speech check cannot delay or block transcription.
            self.disabled = True
            return False

    def boost(self, samples):
        import numpy as np
        if self.disabled or not len(samples):
            return samples, 1.
        rms = float(np.sqrt(np.mean(samples ** 2)))
        if not .00015 <= rms < .015:
            return samples, 1.
        peak = float(np.max(np.abs(samples)))
        if peak < .0015:
            return samples, 1.
        gain = min(20., .015 / rms, .95 / peak)
        if gain <= 1:
            return samples, 1.
        candidate = samples * gain
        return (candidate, gain) if self.speech(candidate) else (samples, 1.)


class Decoder:
    """The model is loaded exactly once. Stream state is never shared across tracks."""

    def __init__(self, spec, config):
        self.quiet = QuietSpeech(config.get("speech_gate"))
        self.engine = spec["id"]
        if (self.engine not in ("nemotron", "zipformer") or config["backend"] != "sherpa_onnx"
                or config.get("device", "cpu") != "cpu"):
            raise ValueError("Live transcription needs a supported local CPU model")
        if importlib.metadata.version("sherpa-onnx") != VERSION:
            raise ValueError(f"Live transcription requires sherpa-onnx=={VERSION}")
        import sherpa_onnx
        if self.engine == "zipformer":
            from sttbench.live_english import verify
            verified = verify(config["artifact_path"])
        else:
            verified = verify_assets("nemotron", config)
        self.language = spec["decoding"]["language"]
        self.prompt = spec["language_prompts"][self.language]
        self.recognizer = sherpa_onnx.OnlineRecognizer.from_transducer(
            **verified["files"], provider="cpu", num_threads=config["threads"],
            # The pinned Nemotron export supports the native transducer loader.
            # Avoid reopening the large graph to auto-detect its type at startup.
            model_type="zipformer" if self.engine == "zipformer" else "nemo_transducer",
            # Keep a few candidate phrases for names and overlapping speech.
            decoding_method=spec["decoding"].get("method", "greedy_search"),
            max_active_paths=spec["decoding"].get("max_active_paths", 4),
            enable_endpoint_detection=False)

    def create_stream(self):
        stream = self.recognizer.create_stream()
        if self.engine == "nemotron":
            stream.set_option("language", self.prompt)
        return stream

    def decode(self, tracks, keep_running):
        model = self.recognizer
        streams = [track.stream for track in tracks if track.stream is not None]
        while ready := [s for s in streams if model.is_ready(s)]:
            if not keep_running():
                return False
            if len(ready) == 1:
                model.decode_stream(ready[0])
            else:
                model.decode_streams(ready)
        for track in tracks:
            if track.stream is not None:
                track.text = model.get_result(track.stream).strip()
                if self.engine == "zipformer" and track.text:
                    # The English tokens are upper-case. Use sentence case on
                    # screen without fabricating punctuation or new words.
                    track.text = track.text.capitalize()
        return True


class Track:
    def __init__(self, name, start):
        self.name = name
        self.start = self.end = start
        self.stream = None
        self.text = ""
        self.source = {}
        self.pcm = bytearray()
        self.uncovered = self.overlaps = self.active = self.trailing = 0
        self.closing = False
        self.nonzero = False
        self.inference_seconds = 0.0
        self.max_gain = 1.

    def feed(self, decoder, end, block):
        """Accept at most one second of already verified and resampled mono audio."""
        import numpy as np
        values, covered, bindings, overlaps = block
        pcm = np.clip(np.rint(values * 32768), -32768, 32767).astype("<i2")
        self.pcm.extend(pcm.tobytes())
        self.uncovered += int((~covered).sum())
        self.overlaps += overlaps
        for row in bindings:
            if self.source.setdefault(row["sequence"], row) != row:
                raise ValueError("A committed audio chunk changed during live transcription")
        inference, gain = decoder.quiet.boost(pcm.astype(np.float32) / 32768)
        self.max_gain = max(self.max_gain, gain)
        # A distant speaker may still fall below the fixed level after the
        # gain cap. Apply a relative floor only to detector-confirmed speech.
        floor = min(.006, .5 * float(np.sqrt(np.mean(inference ** 2)))) if gain > 1 else .006
        for offset in range(0, len(inference), 320):
            frame = inference[offset:offset + 320]
            if float(np.sqrt(np.mean(frame ** 2))) > floor:
                self.active += 1
                self.trailing = 0
            else:
                self.trailing += len(frame)
        self.end = end
        signal = bool(pcm.any())
        self.nonzero |= signal
        # An all-zero leading interval carries no speaker information. Always
        # deliver silence after speech so that the decoder can finish its words.
        if self.stream is None and signal:
            self.stream = decoder.create_stream()
        if self.stream is not None:
            self.stream.accept_waveform(RATE, inference)
        if (self.end - self.start >= MAX_SECONDS - .5 / RATE
                or (self.active and self.trailing >= PAUSE_SECONDS * RATE and self.end - self.start >= 2)):
            self.close()

    def close(self):
        if self.closing:
            return
        self.closing = True
        if self.stream is not None:
            import numpy as np
            # Supply the remaining lookahead exactly once, even on a short tail.
            count = max(0, round(FLUSH_SECONDS * RATE) - self.trailing)
            if count:
                self.stream.accept_waveform(RATE, np.zeros(count, dtype=np.float32))
            self.stream.input_finished()

    def visible_text(self):
        return "" if self.name == "microphone" and not self.active else self.text

    def partial(self, job_id):
        return {"id": f"{job_id}-{self.name}-{round(self.start * RATE)}",
                "source_track": self.name, "start_seconds": self.start, "end_seconds": self.end,
                "text": self.visible_text(), "provisional": True}

    def finish(self, decoder, job):
        """Write only the normalized human audio. Decoder padding is not saved."""
        if not self.closing or self.end <= self.start:
            raise ValueError("A live segment needs a complete positive time range")
        target = Path(job) / "windows" / f"{self.name}-{round(self.start * RATE)}.wav"
        target.parent.mkdir(parents=True, exist_ok=True)
        with wave.open(str(target), "wb") as out:
            out.setparams((1, 2, RATE, 0, "NONE", ""))
            out.writeframes(self.pcm)
        audio = {"audio_sha256": file_digest(target), "source_chunks": list(self.source.values()),
                 "uncovered_seconds": self.uncovered / RATE, "overlap_seconds": self.overlaps / RATE,
                 "active_energy_seconds": self.active * .02, "digital_silence": not self.nonzero,
                 "resampler": "44.1/48 kHz Kaiser FIR or scipy.signal.resample_poly"}
        if self.max_gain > 1:
            audio["recognition_gain"] = {"maximum": self.max_gain, "source_audio_preserved": True,
                                         "method": "silero_speech_only"}
        if self.name == "microphone" and self.nonzero and not self.active:
            audio["volume_gate"] = {"decision": "omit", "reason": "whole_microphone_window_below_volume_cutoff",
                                    "threshold_rms": .006, "frame_seconds": .02, "source_audio_preserved": True}
        result = {"status": "ok", "text": self.visible_text(), "segments": [], "warnings": [],
                  "audio_seconds": self.end - self.start,
                  "timing": {"inference_seconds": self.inference_seconds},
                  "provenance": {"backend": "sherpa_onnx", "model_id": decoder.engine, "device": "cpu",
                                 "mode": "streaming", "offline": True, "sherpa_onnx_version": VERSION,
                                 "language": decoder.language, "language_prompt": decoder.prompt}}
        return result, audio
