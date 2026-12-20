"""Offline Apple silicon benchmark of the installed Trelis checkpoint.

Run each mode in a fresh process (MLX 0.33.0 plus NumPy, stt_lab on sys.path).
The caller verifies the pinned source before timing. No model downloads,
runtime activation or transcript postprocessing. Output IDs include EOS.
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


def _weights(mx, root, mode):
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
            value = arrays.pop(key).astype(mx.float16)
            name = key.removeprefix("model.")
            if value.ndim == 3:
                # Conv1d on MLX uses [output, kernel, input].
                value = mx.contiguous(value.transpose(0, 2, 1))
            if value.ndim == 2 and ".layers." in name and (
                    mode == "q8" or (mode == "decoder_q8" and name.startswith("decoder."))):
                value = mx.quantize(value, group_size=64, bits=8)
            mx.eval(value)
            weights[name] = value
    return weights


def load(model_path: Path, mode: str):
    """Load directly from the local HF-format Trelis model and return a decoder."""
    if mode not in ("fp16", "q8", "decoder_q8"):
        raise ValueError("Expected fp16, q8 or decoder_q8")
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
        raise RuntimeError("This benchmark requires Apple Metal")
    mx.set_default_device(mx.gpu)
    mx.set_cache_limit(96 * 2**20)
    mx.reset_peak_memory()
    weights = _weights(mx, root, mode)
    mx.clear_cache()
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
            return tensor.reshape(1, -1, 20, 64).transpose(0, 2, 1, 3)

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
        return linear(y.transpose(0, 2, 1, 3).reshape(1, -1, 1280), name + ".out_proj")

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

    def decode(raw_pcm_16k_bytes: bytes, language: str, max_tokens: int = 440) -> list[int]:
        prompt = prompts[language]
        if not 1 <= max_tokens <= config["max_target_positions"] - len(prompt):
            raise ValueError("Invalid generation limit")
        mel = _features(frontend, raw_pcm_16k_bytes).transpose(0, 2, 1)
        x = mx.array(np.ascontiguousarray(mel), dtype=mx.float16)
        for stride in (1, 2):
            base = f"encoder.conv{stride}"
            x = mx.conv1d(x, weights[base + ".weight"], stride=stride, padding=1)
            x = nn.gelu(x + weights[base + ".bias"])
        audio = stack(x + weights["encoder.embed_positions.weight"], "encoder")
        # Each window gets a new per-layer self and cross attention cache.
        generated, cache = [], {}
        next_ids, offset = prompt, 0
        for _ in range(max_tokens):
            position = weights["decoder.embed_positions.weight"][offset:offset + len(next_ids)]
            hidden = embedding[mx.array([next_ids], dtype=mx.int32)] + position
            state = stack(hidden, "decoder", audio, cache)
            scores = (state[0, -1:] @ embedding.T)[0].astype(mx.float32)
            scores = scores + (mask if generated else first_mask)
            token = mx.argmax(scores)
            selected = scores[token]
            mx.eval(token, selected)
            if not np.isfinite(selected.item()):
                raise RuntimeError("Non-finite Trelis token score")
            generated.append(int(token.item()))
            if generated[-1] == generation["eos_token_id"]:
                break
            offset += len(next_ids)
            next_ids = generated[-1:]
        return generated

    return decode
