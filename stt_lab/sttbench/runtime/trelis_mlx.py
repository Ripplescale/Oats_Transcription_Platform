"""Optional Metal implementation of the local Trelis checkpoint for Apple silicon.

The runtime verifies the weights before loading. Parameters are shared across
windows but each generation owns its audio and attention state. No downloads.
"""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import numpy as np

from sttbench.runtime.direct_openvino import _features, _slaney_filters


def memory() -> dict:
    """MLX unified allocations. These overlap process memory on Apple silicon."""
    import mlx.core as mx

    mx.synchronize()
    active = mx.get_active_memory()
    cache = mx.get_cache_memory()
    return {name + "_mib": round(value / 2**20, 2) for name, value in {
        "active": active, "cache": cache, "reserved": active + cache,
        "peak": mx.get_peak_memory(),
    }.items()}


def _prefix(tokens, generation, language):
    lang = {"english": "en", "hindi": "hi", "hinglish": "hi"}[language]
    labels = ["<|startoftranscript|>", f"<|{lang}|>", "<|transcribe|>", "<|notimestamps|>"]
    ids = [generation["decoder_start_token_id"], generation["lang_to_id"][labels[1]],
           generation["task_to_id"]["transcribe"], generation["no_timestamps_token_id"]]
    if language == "hinglish":
        labels.insert(2, "<|mixedcode|>")
        ids.insert(2, 51866)
    if [tokens[label] for label in labels] != ids:
        raise ValueError("Unexpected Trelis decoder prefix")
    return ids


def _weights(mx, root, mode, checkpoint):
    # Loading by path keeps safetensors lazy. Materialize each converted
    # tensor separately so the full float32 checkpoint never needs to fit.
    index = json.loads((root / "model.safetensors.index.json").read_bytes())["weight_map"]
    weights = {}
    for shard in sorted(set(index.values())):
        path = (root / shard).resolve(strict=True)
        if path.parent != root or path.suffix != ".safetensors":
            raise ValueError("Unexpected checkpoint shard path")
        arrays = mx.load(str(path))
        if set(arrays) != {key for key, file in index.items() if file == shard}:
            raise ValueError("Checkpoint and tensor index disagree")
        for key in sorted(arrays):
            checkpoint()
            value = arrays.pop(key).astype(mx.float16)
            name = key.removeprefix("model.")
            if value.ndim == 3:
                # Conv1d on MLX uses [output, kernel, input].
                value = mx.contiguous(value.transpose(0, 2, 1))
            if value.ndim == 2 and ".layers." in name and (
                    mode in ("q8", "pipeline", "compact") or (mode == "decoder_q8" and name.startswith("decoder."))):
                value = tuple(mx.quantize(value, group_size=64, bits=8))
            mx.eval(value)
            weights[name] = value
    return weights


def load(model_path: Path, mode: str, checkpoint=lambda: None):
    """Load directly from the local HF-format Trelis model and return a decoder."""
    if mode not in ("fp16", "q8", "decoder_q8", "pipeline", "compact"):
        raise ValueError("Unknown Trelis precision or scheduling mode")
    import mlx.core as mx
    import mlx.nn as nn

    root = Path(model_path).resolve(strict=True)
    config, processor, generation, tokens = [
        json.loads((root / f"{name}.json").read_bytes())
        for name in ("config", "preprocessor_config", "generation_config", "added_tokens")]
    dims = {"model_type": "whisper", "num_mel_bins": 128, "d_model": 1280,
            "encoder_layers": 32, "decoder_layers": 32, "encoder_attention_heads": 20,
            "decoder_attention_heads": 20, "vocab_size": 51867, "max_target_positions": 448,
            "max_source_positions": 1500, "scale_embedding": False}
    if any(config.get(key) != value for key, value in dims.items()):
        raise ValueError("Expected the Oats Trelis architecture")
    prompts = {name: _prefix(tokens, generation, name) for name in ("english", "hindi", "hinglish")}
    frontend = SimpleNamespace(np=np, processor=processor,
                               hann=np.hanning(processor["n_fft"] + 1)[:-1].astype(np.float32),
                               mel_filters=_slaney_filters(np, processor["sampling_rate"],
                                                           processor["n_fft"], processor["feature_size"]))
    if not mx.metal.is_available():
        raise RuntimeError("Trelis MLX requires Apple Metal")
    mx.set_default_device(mx.gpu)
    pipeline = mode in ("pipeline", "compact")
    mx.set_cache_limit((32 if mode == "compact" else 96) * 2**20)
    weights = _weights(mx, root, mode, checkpoint)
    mx.clear_cache()
    if generation["eos_token_id"] != 50257:
        raise ValueError("Unexpected Trelis end token")
    blocked = np.zeros(config["vocab_size"], dtype=np.float32)
    blocked[generation["suppress_tokens"]] = -np.inf
    mask = mx.array(blocked.copy())
    blocked[generation["begin_suppress_tokens"]] = -np.inf
    first_mask = mx.array(blocked)
    embedding = weights["decoder.embed_tokens.weight"]

    def norm(x, name):
        return mx.fast.layer_norm(x, weights[name + ".weight"], weights[name + ".bias"], 1e-5)

    def linear(x, name):
        w = weights[name + ".weight"]
        if isinstance(w, tuple):
            out = mx.quantized_matmul(x, *w, transpose=True, group_size=64, bits=8)
        else:
            out = x @ w.T
        return out if name.endswith(".k_proj") else out + weights[name + ".bias"]

    def attention(x, name, source, cache=None, cross=False):
        def heads(tensor):
            return tensor.reshape(tensor.shape[0], -1, 20, 64).transpose(0, 2, 1, 3)

        q = heads(linear(x, name + ".q_proj"))
        if cross and name in cache:
            k, v = cache[name]
        else:
            k = heads(linear(source, name + ".k_proj"))
            v = heads(linear(source, name + ".v_proj"))
            if cache is not None:
                if name in cache:
                    old_k, old_v = cache[name]
                    k = mx.concatenate((old_k, k), axis=2)
                    v = mx.concatenate((old_v, v), axis=2)
                cache[name] = k, v
        causal = cache is not None and not cross and q.shape[2] > 1
        y = mx.fast.scaled_dot_product_attention(q, k, v, scale=0.125,
                                                mask="causal" if causal else None)
        return linear(y.transpose(0, 2, 1, 3).reshape(x.shape[0], -1, 1280), name + ".out_proj")

    def stack(x, side, audio=None, cache=None):
        for i in range(config[side + "_layers"]):
            layer = f"{side}.layers.{i}."
            state = norm(x, layer + "self_attn_layer_norm")
            x = x + attention(state, layer + "self_attn", state, cache)
            if audio is not None:
                state = norm(x, layer + "encoder_attn_layer_norm")
                x = x + attention(state, layer + "encoder_attn", audio, cache, cross=True)
            state = norm(x, layer + "final_layer_norm")
            x = x + linear(nn.gelu(linear(state, layer + "fc1")), layer + "fc2")
        return norm(x, side + ".layer_norm")

    def batch(windows, language, max_tokens=440, checkpoint=lambda: None, on_tokens=None):
        """Two tracks may share the weight reads, never their attention state."""
        if not 1 <= len(windows) <= 2:
            raise ValueError("Expected a single window or a two-track pair")
        prompt = prompts[language]
        if not 1 <= max_tokens <= config["max_target_positions"] - len(prompt):
            raise ValueError("Invalid generation limit")
        mel = np.concatenate([_features(frontend, raw) for raw in windows]).transpose(0, 2, 1)
        x = mx.array(np.ascontiguousarray(mel), dtype=mx.float16)
        for stride in (1, 2):
            base = f"encoder.conv{stride}"
            x = mx.conv1d(x, weights[base + ".weight"], stride=stride, padding=1)
            x = nn.gelu(x + weights[base + ".bias"])
        audio = stack(x + weights["encoder.embed_positions.weight"], "encoder")
        if mode == "compact":
            # Finish the encoder before allocating each track’s decoder state.
            mx.eval(audio)
        cache = {}
        generated = [[] for _ in windows]
        eos = generation["eos_token_id"]
        ids = mx.array([prompt] * len(windows), dtype=mx.int32)
        offset = 0
        indices = list(range(len(windows)))
        pending = None

        def consume(ready):
            ids_ready, is_finite, order = ready
            for index, row, valid in zip(order, ids_ready.tolist(), is_finite.tolist()):
                seq = generated[index]
                if seq and seq[-1] == eos:
                    continue
                if not valid:
                    raise RuntimeError("Non-finite Trelis token score")
                seq.append(row[0])
            if on_tokens is not None:
                on_tokens(generated)

        for step in range(max_tokens):
            checkpoint()
            width = ids.shape[1]
            position = weights["decoder.embed_positions.weight"][offset:offset + width]
            state = stack(embedding[ids] + position, "decoder", audio, cache)
            scores = (state[:, -1, :] @ embedding.T).astype(mx.float32)
            scores = scores + (mask if step else first_mask)
            ids = mx.argmax(scores, axis=1, keepdims=True)
            finite = mx.isfinite(mx.max(scores, axis=1))
            offset += width
            current = ids, finite, indices
            if pipeline:
                # Enqueue one more greedy step while the host reads the previous
                # token. Never publish tokens past EOS or reuse the other track.
                mx.async_eval(ids, finite)
                if pending is None:
                    pending = current
                    continue
                consume(pending)
                pending = current
            else:
                mx.eval(ids, finite)
                consume(current)
            if all(seq[-1] == eos for seq in generated):
                break
            if pipeline and len(indices) == 2 and any(seq[-1] == eos for seq in generated):
                keep = 1 if generated[0][-1] == eos else 0
                indices = [keep]
                ids = ids[keep:keep+1]
                audio = audio[keep:keep+1]
                cache = {name: tuple(t[keep:keep+1] for t in pair) for name, pair in cache.items()}
        if pending is not None:
            consume(pending)
        return generated

    def decode(raw_pcm_16k_bytes: bytes, language: str, max_tokens: int = 440, checkpoint=lambda: None, on_tokens=None) -> list[int]:
        return batch([raw_pcm_16k_bytes], language, max_tokens, checkpoint, on_tokens)[0]

    decode.batch = batch
    return decode


class Engine:
    """Decode the same byte vocabulary and special tokens as the Trelis trial."""

    def __init__(self, path, mode, checkpoint):
        from tokenizers.decoders import ByteLevel
        self.tokens = {v: k for k, v in json.loads((path / "vocab.json").read_bytes()).items()}
        self.decoder = ByteLevel()
        self.decode = load(path, mode, checkpoint)

    def _observer(self, callback):
        if callback is None:
            return None
        previous = None

        def observe(sequences):
            nonlocal previous
            # MLX has already materialized these IDs for EOS detection. The
            # observer never reads GPU state, changes logits or feeds text back.
            words = []
            for sequence in sequences:
                text = self._text(sequence)[1]
                # Withhold the unfinished word and incomplete UTF-8 bytes.
                prefix = text if sequence and sequence[-1] == 50257 else text.rpartition(" ")[0]
                prefix = prefix.strip()
                words.append(prefix if "\ufffd" not in prefix and any(c.isalnum() for c in prefix) else "")
            if any(words) and words != previous:
                previous = words
                callback(words)

        return observe

    def generate(self, raw, language, maximum, checkpoint, on_words=None):
        return self._text(self.decode(raw, language, maximum, checkpoint, self._observer(on_words)))

    def pair(self, windows, language, maximum, checkpoint, on_words=None):
        sequences = self.decode.batch(windows, language, maximum, checkpoint, self._observer(on_words))
        return [self._text(ids) for ids in sequences]

    def _text(self, ids):
        text = self.decoder.decode([self.tokens[i] for i in ids if i < 50257]).strip()
        return ids, text
