"""Direct OpenVINO inference for the authenticated Trelis meeting export."""

from __future__ import annotations

from dataclasses import dataclass
import importlib.metadata
import json
from pathlib import Path
import time


@dataclass
class CompiledTrelis:
    np: object
    tokenizer: object
    models: dict
    input_dtypes: dict
    processor: dict
    generation: dict
    max_target_positions: int
    hann: object
    mel_filters: object
    packages: dict
    disk_cache_hits: dict


def _read_json(path):
    return json.loads(path.read_bytes())


def _slaney_filters(np, sample_rate, fft_size, bins):
    """Slaney triangular mel filters with area normalization."""
    log_step = np.log(6.4) / 27.0
    max_mel = 15.0 + np.log((sample_rate / 2) / 1000.0) / log_step
    mel_edges = np.linspace(0, max_mel, bins + 2)
    hz_edges = np.where(mel_edges < 15.0, 200.0 * mel_edges / 3.0,
                        1000.0 * np.exp(log_step * (mel_edges - 15.0)))
    fft_hz = np.linspace(0, sample_rate / 2, fft_size // 2 + 1)
    widths = np.diff(hz_edges)
    rising = (fft_hz[:, None] - hz_edges[:-2]) / widths[:-1]
    falling = (hz_edges[2:] - fft_hz[:, None]) / widths[1:]
    weights = np.maximum(0.0, np.minimum(rising, falling))
    weights *= 2.0 / (hz_edges[2:] - hz_edges[:-2])
    return weights.astype(np.float32)


def _features(model, raw):
    np = model.np
    fft_size = model.processor["n_fft"]
    hop = model.processor["hop_length"]
    count = model.processor["n_samples"]
    samples = np.frombuffer(raw, dtype="<i2")
    if not 0 < samples.size <= count:
        raise ValueError("Direct Trelis expects one nonempty PCM window of at most 30 seconds.")
    # Whisper pads the sample batch before reflect-centering its STFT and
    # dropping the last frame. The authenticated IR accepts only features.
    padded = np.zeros(count, dtype=np.float32)
    np.multiply(samples, np.float32(1.0 / 32768.0), out=padded[:samples.size])
    centered = np.pad(padded, (fft_size // 2, fft_size // 2), mode="reflect")
    del padded
    frames = np.lib.stride_tricks.sliding_window_view(centered, fft_size)[::hop][:-1]
    # Each FFT is independent. Bound its scratch buffers without changing
    # frame boundaries, precision or the full-window normalization below.
    power = np.empty((len(frames), fft_size // 2 + 1), dtype=np.float32)
    batch = 128
    for start in range(0, len(frames), batch):
        section = slice(start, start + batch)
        spectrum = np.fft.rfft(frames[section] * model.hann, axis=1).astype(np.complex64, copy=False)
        np.abs(spectrum, out=power[section])
    del frames, centered
    np.square(power, out=power)
    mel = model.mel_filters.T @ power.T
    del power
    np.maximum(mel, np.float32(1.0e-10), out=mel)
    np.log10(mel, out=mel)
    np.maximum(mel, mel.max() - np.float32(8.0), out=mel)
    mel += np.float32(4.0)
    mel /= np.float32(4.0)
    return np.ascontiguousarray(mel[None, :, :])


def _reshape_like_optimum(model, component):
    names = {port.get_any_name() for port in model.inputs}
    expected = {"input_features"} if component == "encoder" else {
        "input_ids", "encoder_hidden_states", "beam_idx",
    }
    if names != expected:
        raise ValueError(f"Unexpected Trelis {component} graph inputs: {sorted(names)}")
    shapes = {}
    for port in model.inputs:
        shape = port.get_partial_shape()
        shape[0] = -1
        if port.get_any_name() in {"input_features", "input_ids"}:
            shape[1] = -1
        shapes[port] = shape
    # Preserve the pinned Optimum's dynamic shapes and the existing GPU cache keys.
    model.reshape(shapes)


def load(source, conversion, device, ov_config, timing, checkpoint):
    """Prepare both pinned graphs and the shared feature/tokenizer configuration."""
    pins = conversion["metadata"]["converter"]["packages"]
    packages = {}
    for name in ("openvino", "numpy", "tokenizers"):
        checkpoint()
        packages[name] = importlib.metadata.version(name)
        if packages[name] != pins[name]:
            raise ValueError(f"Direct OpenVINO requires {name}=={pins[name]}; installed {packages[name]}.")
    import numpy as np
    import openvino as ov
    from tokenizers import Tokenizer

    checkpoint()
    started = time.perf_counter()
    export = Path(conversion["export_path"])
    processor = _read_json(Path(source) / "preprocessor_config.json")
    generation = _read_json(export / "generation_config.json")
    model_config = _read_json(export / "config.json")
    tokenizer = Tokenizer.from_file(str(export / "tokenizer.json"))
    fft_size = processor["n_fft"]
    hann = np.hanning(fft_size + 1)[:-1].astype(np.float32)
    filters = _slaney_filters(np, processor["sampling_rate"], fft_size, processor["feature_size"])
    core = ov.Core()
    timing["load_seconds"] = time.perf_counter() - started
    timing["compile_seconds"] = 0.0
    models = {}
    input_dtypes = {}
    disk_cache_hits = {}
    for component in ("encoder", "decoder"):
        checkpoint()
        started = time.perf_counter()
        graph = core.read_model(str(export / f"openvino_{component}_model.xml"))
        _reshape_like_optimum(graph, component)
        timing["load_seconds"] += time.perf_counter() - started
        checkpoint()
        started = time.perf_counter()
        try:
            compiled = core.compile_model(graph, device, ov_config)
        finally:
            # Release this graph's mapping before opening the next IR.
            del graph
            timing["compile_seconds"] += time.perf_counter() - started
        checkpoint()
        models[component] = compiled
        input_dtypes[component] = {port.get_any_name(): port.get_element_type().to_dtype()
                                   for port in compiled.inputs}
        try:
            disk_cache_hits[component] = bool(compiled.get_property("LOADED_FROM_CACHE"))
        except (RuntimeError, TypeError, AttributeError):
            disk_cache_hits[component] = None
    return CompiledTrelis(np, tokenizer, models, input_dtypes, processor, generation,
                         model_config["max_target_positions"], hann, filters, packages, disk_cache_hits)


def decoder_prompt(model, decoding):
    generation = model.generation
    language_token = f"<|{decoding['language']}|>"
    pairs = [
        ("<|startoftranscript|>", generation["decoder_start_token_id"]),
        (language_token, generation["lang_to_id"][language_token]),
        ("<|transcribe|>", generation["task_to_id"]["transcribe"]),
        ("<|notimestamps|>", generation["no_timestamps_token_id"]),
    ]
    if any(model.tokenizer.token_to_id(token) != ident for token, ident in pairs):
        raise ValueError("Signed Trelis tokenizer and generation configuration disagree.")
    labels, prefix = map(list, zip(*pairs))
    if decoding["mixed_code"]:
        marker = "<|mixedcode|>"
        mixed = model.tokenizer.encode(marker, add_special_tokens=False).ids
        if mixed != [51866]:
            raise ValueError("Signed Trelis mixed-code token does not match its qualified ID.")
        labels.insert(2, marker)
        prefix[2:2] = mixed
    return labels, prefix


def _feed(model, component, values):
    return {name: model.np.ascontiguousarray(value, dtype=model.input_dtypes[component][name])
            for name, value in values.items()}


def generate(model, raw, prefix, maximum, checkpoint, *, on_words=None):
    """Generate one text-only window with the authenticated stateful decoder."""
    np = model.np
    checkpoint()
    features = _features(model, raw)
    checkpoint()
    encoder = model.models["encoder"].create_infer_request()
    # The request owns the output tensors. Avoid extra copies for infer()'s
    # discarded return value and keep the encoder alive until decoding ends.
    encoder.infer(_feed(model, "encoder", {"input_features": features}), share_inputs=True, share_outputs=True)
    checkpoint()
    hidden = encoder.get_tensor("last_hidden_state").data
    decoder = model.models["decoder"].create_infer_request()
    if not decoder.query_state():
        raise ValueError("The direct Trelis decoder requires state variables.")
    decoder.reset_state()
    generated = []
    previous = ""
    next_input = prefix
    eos = model.generation["eos_token_id"]
    suppress = model.generation["suppress_tokens"]
    suppress_begin = model.generation["begin_suppress_tokens"]
    for _ in range(maximum):
        checkpoint()
        decoder.infer(_feed(model, "decoder", {
            "input_ids": [next_input], "encoder_hidden_states": hidden, "beam_idx": [0],
        }), share_inputs=True, share_outputs=True)
        checkpoint()
        logits = decoder.get_tensor("logits").data[0, -1].astype(np.float32, copy=True)
        logits[suppress] = -np.inf
        if not generated:
            logits[suppress_begin] = -np.inf
        token = int(np.argmax(logits))
        if not np.isfinite(logits[token]):
            raise RuntimeError("The direct Trelis decoder returned invalid logits.")
        generated.append(token)
        if token == eos:
            break
        if on_words is not None:
            # Observe only the IDs already chosen by this decode. Hold the
            # incomplete word (which may still be a byte fragment) until later.
            try:
                text = model.tokenizer.decode(generated, skip_special_tokens=True).strip()
                words = text.rpartition(" ")[0].strip()
                if words != previous and "\ufffd" not in words and any(c.isalnum() for c in words):
                    on_words([words])
                    previous = words
            except Exception:
                # A display failure must never select the stock fallback or
                # change the final decode. Cancellation is checked separately.
                on_words = None
        next_input = [token]
    return generated, model.tokenizer.decode(generated, skip_special_tokens=True).strip()
