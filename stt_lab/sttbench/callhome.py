"""Streaming frontend for the LS-EEND CALLHOME step graph. Input is mono 16 kHz."""
from pathlib import Path

import numpy as np
import onnxruntime as ort
from sttbench.manifest import file_digest


def mel_filters():
    # Slaney mel scale and area normalization used by the exported frontend.
    log_step = np.log(6.4) / 27
    mel = np.linspace(0, 15 + np.log(4) / log_step, 25)
    edges = np.where(mel < 15, mel * (200 / 3), 1000 * np.exp((mel - 15) * log_step))
    bins = np.fft.rfftfreq(256, 1 / 8000)
    rising = (bins - edges[:-2, None]) / np.diff(edges)[:-1, None]
    falling = (edges[2:, None] - bins) / np.diff(edges)[1:, None]
    return (np.maximum(0, np.minimum(rising, falling)) * (2 / (edges[2:] - edges[:-2]))[:, None]).astype(np.float32)


def _window_and_taps():
    # Periodic Hann and a unity-gain 33-tap low-pass with a symmetric
    # Hamming window. This small filter needs no SciPy import during a call.
    window = np.pad(np.hanning(201)[:-1], (28, 28))
    taps = .48 * np.sinc(.48 * np.arange(-16, 17)) * np.hamming(33)
    return window, taps / taps.sum()


def _filtered(samples, taps, history):
    # Save just the overlap. An odd input length can straddle a packet.
    source = np.concatenate((history, samples))
    return np.convolve(source, taps, mode='valid'), source[-32:].copy()


class CallhomeStream:
    """Emit one byte per 100 ms. Set bits identify simultaneously active slots."""

    def __init__(self, model: Path):
        if file_digest(Path(model)) != 'b79b1b1cb2a070bfb92543d90af5530681af0e45da8bf5771e515e9c644b6604':
            raise ValueError('Bundled CALLHOME model differs from the expected release.')
        options = ort.SessionOptions()
        options.inter_op_num_threads = options.intra_op_num_threads = 1
        options.add_session_config_entry('session.intra_op.allow_spinning', '0')
        self.net = ort.InferenceSession(str(model), options, providers=['CPUExecutionProvider'])
        self.output_names = [item.name for item in self.net.get_outputs()]
        self.state = {item.name: np.zeros(item.shape, np.float32) for item in self.net.get_inputs()
                      if item.name not in ('frame', 'ingest', 'decode')}
        self.window, self.fir = _window_and_taps()
        self.filters = mel_filters()
        self.filter_state = np.zeros(32)
        self.input_parity = 0
        self.audio = np.empty(0, np.float32)
        self.audio_start = self.base_start = self.base_count = 0
        self.base = np.empty((0, 23), np.float32)
        self.mel_sum = np.zeros(23)
        self.ingested = self.decoded = 0
        self.closed = False

    def _step(self, frame, ingest, decode, activity):
        inputs = dict(self.state, frame=frame.reshape(1, 1, 345),
                      ingest=np.array([ingest], np.float32), decode=np.array([decode], np.float32))
        outputs = dict(zip(self.output_names, self.net.run(None, inputs)))
        self.state = {key: outputs[key + '_out'] for key in self.state}
        if decode:
            slots = outputs['full_logits'].reshape(-1)[1:-1] >= 0
            activity.append(int(np.packbits(slots, bitorder='little')[0]))
            self.decoded += 1

    def push(self, samples, final=False):
        if self.closed:
            raise ValueError('CALLHOME stream already finalized')
        if len(samples):
            filtered, self.filter_state = _filtered(samples, self.fir, self.filter_state)
            self.audio = np.concatenate((self.audio, filtered[self.input_parity::2].astype(np.float32)))
            self.input_parity = (self.input_parity + len(samples)) % 2
        end = self.audio_start + len(self.audio)
        limit = end // 80 - 1 if final else (end - 128) // 80 + 1
        indices = np.arange(self.base_count, limit)
        if len(indices):
            positions = indices[:, None] * 80 + np.arange(-128, 128)
            frames = self.audio[np.clip(positions - self.audio_start, 0, len(self.audio) - 1)]
            frames *= (positions >= 0) & (positions < end)
            spectra = np.fft.rfft(frames * self.window, axis=1).astype(np.complex64)
            # A tiny projection (23 x 129) should not wake a whole BLAS
            # thread pool for every second of computer audio.
            power = np.einsum('ij,kj->ik', np.abs(spectra) ** 2, self.filters)
            logmel = np.log10(np.maximum(power, 1e-10))
            sums = np.cumsum(logmel, axis=0, dtype=np.float64) + self.mel_sum
            self.base = np.concatenate((self.base, (logmel - sums / (indices[:, None] + 1)).astype(np.float32)))
            self.mel_sum = sums[-1]
            self.base_count = limit
        keep_audio = min(end, max(0, self.base_count * 80 - 128))
        self.audio = self.audio[keep_audio - self.audio_start:].copy()
        self.audio_start = keep_audio
        activity = bytearray()
        while self.ingested * 10 + (0 if final else 7) < self.base_count:
            left = self.ingested * 10 - 7
            start, stop = max(0, left), min(left + 15, self.base_count)
            frame = np.zeros((15, 23), np.float32)
            frame[start-left:stop-left] = self.base[start-self.base_start:stop-self.base_start]
            self._step(frame, True, self.ingested >= 9, activity)
            self.ingested += 1
        keep_base = min(self.base_count, max(0, self.ingested * 10 - 7))
        self.base = self.base[keep_base - self.base_start:].copy()
        self.base_start = keep_base
        if final:
            while self.decoded < self.ingested:
                self._step(np.zeros(345, np.float32), False, True, activity)
            self.closed = True
        return activity
