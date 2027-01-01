#!/usr/bin/env python3
"""Anima (circlestone-labs/Anima-Base-v1.0-Diffusers) + Google Drive LoRA service plugin for Colab."""

from __future__ import annotations

import gc
import hashlib
import json
import os
import re
import shutil
import struct
import threading
import time
from pathlib import Path
from typing import Any

from base import ColabService

MODEL_ID = os.environ.get("ANIMA_MODEL_ID", "circlestone-labs/Anima-Base-v1.0-Diffusers")
LORA_DIR = Path(os.environ.get("ANIMA_LORA_DIR", "/content/drive/MyDrive/my_anima_lora"))
LORA_CACHE = Path("/tmp/anima_lora_cache")
OUTPUT_DIR = Path("/content/anima_outputs")
LORA_CACHE.mkdir(parents=True, exist_ok=True)

DEFAULT_NEGATIVE_PROMPT = (
    "worst quality, low quality, score_1, score_2, score_3, "
    "artist name, blurry, jpeg artifacts, chromatic aberration"
)

_PIPE = None
_CUR_LORA: Path | None = None
_GPU = "unknown"
_STAGE = "Starting"
_LOCK = threading.Lock()

# Longest/most-specific Kohya underscore module suffixes -> Cosmos/Anima dotted names
_KOHYA_SUBMOD_REPLACEMENTS: tuple[tuple[str, str], ...] = (
    ("final_layer_adaln_modulation_1", "final_layer.adaln_modulation.1"),
    ("final_layer_adaln_modulation_2", "final_layer.adaln_modulation.2"),
    ("final_layer_linear", "final_layer.linear"),
    ("adaln_modulation_self_attn_1", "adaln_modulation_self_attn.1"),
    ("adaln_modulation_self_attn_2", "adaln_modulation_self_attn.2"),
    ("adaln_modulation_cross_attn_1", "adaln_modulation_cross_attn.1"),
    ("adaln_modulation_cross_attn_2", "adaln_modulation_cross_attn.2"),
    ("adaln_modulation_mlp_1", "adaln_modulation_mlp.1"),
    ("adaln_modulation_mlp_2", "adaln_modulation_mlp.2"),
    ("self_attn_output_proj", "self_attn.output_proj"),
    ("self_attn_q_proj", "self_attn.q_proj"),
    ("self_attn_k_proj", "self_attn.k_proj"),
    ("self_attn_v_proj", "self_attn.v_proj"),
    ("cross_attn_output_proj", "cross_attn.output_proj"),
    ("cross_attn_q_proj", "cross_attn.q_proj"),
    ("cross_attn_k_proj", "cross_attn.k_proj"),
    ("cross_attn_v_proj", "cross_attn.v_proj"),
    ("mlp_layer1", "mlp.layer1"),
    ("mlp_layer2", "mlp.layer2"),
    ("t_embedder_1", "t_embedder.1"),
    ("x_embedder_proj_1", "x_embedder.proj.1"),
)


def _kohya_base_to_diffusion_model(base: str) -> str:
    """Convert Kohya/sd-scripts `lora_unet_*` base name to `diffusion_model.*` dotted format."""
    if base.startswith("model.diffusion_model."):
        return base.removeprefix("model.")
    if not base.startswith("lora_unet_"):
        return base

    rest = base.removeprefix("lora_unet_")
    rest = re.sub(r"^llm_adapter_blocks_(\d+)_", r"llm_adapter.blocks.\1.", rest)
    rest = re.sub(r"^llm_adapter_", "llm_adapter.", rest)
    rest = re.sub(r"^blocks_(\d+)_", r"blocks.\1.", rest)
    for src, dst in _KOHYA_SUBMOD_REPLACEMENTS:
        if src in rest:
            rest = rest.replace(src, dst)
    return f"diffusion_model.{rest}"


def normalize_anima_lora_state_dict(state_dict: dict[str, Any]) -> dict[str, Any]:
    """Normalize Kohya (`lora_unet_*`), ComfyUI (`diffusion_model.*`), or Diffusers LoRA weights.

    `diffusers`'s `AnimaLoraLoaderMixin` natively remaps `diffusion_model.*` keys into
    `transformer.*` / `text_conditioner.*`, but:
      1. It does not parse Kohya underscore keys (`lora_unet_blocks_0_cross_attn_k_proj.*`).
      2. It asserts every key contains `'lora'` and passes `network_alphas=None`, so `.alpha`
         scalars must be folded into `lora_B.weight` as `alpha / rank`.
    """
    alphas: dict[str, float] = {}
    remapped: dict[str, Any] = {}

    for raw_key, tensor in state_dict.items():
        if "dora_scale" in raw_key:
            continue

        if raw_key.endswith(".alpha"):
            base = _kohya_base_to_diffusion_model(raw_key.removesuffix(".alpha"))
            alphas[base] = float(tensor.item() if hasattr(tensor, "item") else tensor)
            continue

        suffix = ""
        for old_sfx, new_sfx in (
            (".lora_down.weight", ".lora_A.weight"),
            (".lora_up.weight", ".lora_B.weight"),
            (".lora_A.weight", ".lora_A.weight"),
            (".lora_B.weight", ".lora_B.weight"),
        ):
            if raw_key.endswith(old_sfx):
                base = _kohya_base_to_diffusion_model(raw_key[: -len(old_sfx)])
                suffix = new_sfx
                break

        if suffix:
            remapped[f"{base}{suffix}"] = tensor
        else:
            remapped[raw_key] = tensor

    # Fold Kohya/ComfyUI alpha into lora_B so PEFT's default (alpha == rank => scale 1.0) is exact.
    if alphas:
        for base, alpha in alphas.items():
            b_key = f"{base}.lora_B.weight"
            b_tensor = remapped.get(b_key)
            if b_tensor is None:
                continue
            rank = int(b_tensor.shape[1]) if getattr(b_tensor, "ndim", 0) >= 2 else 0
            if rank > 0 and abs(alpha - rank) > 1e-6:
                scale = alpha / rank
                if hasattr(b_tensor, "float") and hasattr(b_tensor, "dtype"):
                    remapped[b_key] = (b_tensor.float() * scale).to(b_tensor.dtype)
                else:
                    remapped[b_key] = b_tensor * scale

    return remapped


def _read_trigger_from_yaml(dir_path: Path) -> str:
    cfg = dir_path / "config.yaml"
    if not cfg.is_file():
        return ""
    m = re.search(r"trigger_word\s*:\s*['\"]?([^'\"\r\n#]+)", cfg.read_text("utf-8", errors="replace"))
    return m.group(1).strip() if m else ""


def _read_trigger_from_safetensors(path: Path) -> str:
    """Fallback: infer an Anima `@artist` trigger tag from Kohya `ss_tag_frequency` header metadata."""
    try:
        with open(path, "rb") as f:
            hdr_len = struct.unpack("<Q", f.read(8))[0]
            if hdr_len <= 0 or hdr_len > 10 * 1024 * 1024:
                return ""
            hdr = json.loads(f.read(hdr_len).decode("utf-8"))
        meta = hdr.get("__metadata__") or {}
        raw_freq = meta.get("ss_tag_frequency")
        if not raw_freq:
            return ""
        freq_map = json.loads(raw_freq) if isinstance(raw_freq, str) else raw_freq
        if not isinstance(freq_map, dict):
            return ""
        best_tag, best_cnt = "", -1
        for bucket in freq_map.values():
            if not isinstance(bucket, dict):
                continue
            for tag, cnt in bucket.items():
                if isinstance(tag, str) and tag.startswith("@") and isinstance(cnt, (int, float)) and cnt > best_cnt:
                    best_tag, best_cnt = tag.strip(), cnt
        return best_tag
    except Exception:
        return ""


def scan_loras() -> list[dict[str, Any]]:
    if not LORA_DIR.is_dir():
        print(f"[anima] LORA_DIR not found: {LORA_DIR}", flush=True)
        return []
    dir_triggers: dict[Path, str] = {}
    items: list[dict[str, Any]] = []
    for p in sorted(LORA_DIR.rglob("*.safetensors"), key=lambda x: x.name):
        if p.parent not in dir_triggers:
            dir_triggers[p.parent] = _read_trigger_from_yaml(p.parent)
        trigger = dir_triggers[p.parent] or _read_trigger_from_safetensors(p)
        full = str(p)
        items.append({
            "id": hashlib.md5(full.encode("utf-8")).hexdigest()[:12],
            "name": p.name,
            "size_mb": round(p.stat().st_size / (1024 * 1024), 1),
            "trigger_word": trigger,
            "gdrive_uri": full,
        })
    print(f"[anima] scan_loras: dir={LORA_DIR} count={len(items)}", flush=True)
    return items


def cache_lora(src: Path, prog) -> Path:
    if not src.is_file():
        raise FileNotFoundError(f"LoRA not found: {src}")
    fid = hashlib.md5(str(src).encode("utf-8")).hexdigest()[:10]
    cached = LORA_CACHE / f"{fid}_{src.name}"
    if cached.is_file():
        return cached
    prog("Caching LoRA", 0.15)
    tmp = LORA_CACHE / f"{cached.name}.part"
    shutil.copy2(src, tmp)
    tmp.replace(cached)
    return cached


def _unload_lora(pipe) -> None:
    global _CUR_LORA
    if not _CUR_LORA:
        return
    import torch

    pipe.unload_lora_weights()
    _CUR_LORA = None
    gc.collect()
    if torch.cuda.is_available():
        torch.cuda.empty_cache()


def ensure_pipe():
    global _PIPE, _GPU, _STAGE
    if _PIPE is not None:
        return _PIPE
    _STAGE = "Loading Anima Base v1.0"
    import torch
    from diffusers import AnimaModularPipeline

    has_cuda = torch.cuda.is_available()
    _GPU = torch.cuda.get_device_name(0) if has_cuda else "CPU"
    vram_gb = torch.cuda.get_device_properties(0).total_memory / (1024**3) if has_cuda else 0.0

    pipe = AnimaModularPipeline.from_pretrained(MODEL_ID)
    pipe.load_components(dtype=torch.bfloat16)
    _STAGE = "Moving to GPU"
    if vram_gb >= 16:
        pipe.to("cuda")
    elif has_cuda:
        pipe.enable_model_cpu_offload()
    if hasattr(pipe, "vae") and hasattr(pipe.vae, "enable_tiling"):
        pipe.vae.enable_tiling()
    _PIPE, _STAGE = pipe, "Ready"
    return _PIPE


def run_anima(tid: str, body: dict[str, Any], prog) -> dict[str, Any]:
    global _CUR_LORA
    import torch
    from safetensors.torch import load_file

    prompt = str(body.get("prompt") or "").strip()
    if not prompt:
        raise ValueError("prompt is required")

    neg_raw = body.get("negative_prompt")
    negative_prompt = DEFAULT_NEGATIVE_PROMPT if neg_raw is None else str(neg_raw).strip()
    w = max(512, (int(body.get("width") or 768) // 16) * 16)
    h = max(512, (int(body.get("height") or 1024) // 16) * 16)
    steps = max(1, min(80, int(body.get("steps") or 30)))
    guidance_scale = float(body["guidance_scale"]) if body.get("guidance_scale") is not None else 4.5
    seed_raw = body.get("seed")
    seed = int(seed_raw) if seed_raw not in (None, "") else int(time.time() * 1000) % (2**31 - 1)
    lora_uri = str(body.get("lora") or "").strip()
    lora_scale = float(body["lora_scale"]) if body.get("lora_scale") is not None else 0.8

    with _LOCK:
        if _PIPE is None:
            prog(_STAGE, 0.05)
        pipe = ensure_pipe()
        t0 = time.perf_counter()

        if lora_uri and lora_scale > 0:
            local = cache_lora(Path(lora_uri), prog)
            if _CUR_LORA != local:
                prog("Applying LoRA", 0.25)
                _unload_lora(pipe)
                raw_sd = load_file(str(local))
                norm_sd = normalize_anima_lora_state_dict(raw_sd)
                pipe.load_lora_weights(norm_sd, adapter_name="default")
                _CUR_LORA = local
            pipe.set_adapters(["default"], adapter_weights=[lora_scale])
        else:
            _unload_lora(pipe)

        if getattr(pipe, "guider", None) is not None:
            cur_cfg = getattr(pipe.guider, "guidance_scale", None)
            if cur_cfg is None or abs(float(cur_cfg) - guidance_scale) > 1e-4:
                pipe.update_components(guider=pipe.guider.new(guidance_scale=guidance_scale))

        gen = torch.Generator("cuda" if torch.cuda.is_available() else "cpu").manual_seed(seed)
        prog(f"Step 0/{steps}", 0.30)

        # AnimaDenoiseLoopWrapper does not expose callback_on_step_end; hook scheduler.step cleanly.
        orig_step = pipe.scheduler.step
        step_counter = [0]

        def tracked_step(*args, **kwargs):
            out = orig_step(*args, **kwargs)
            step_counter[0] += 1
            cur = min(step_counter[0], steps)
            prog(f"Step {cur}/{steps}", round(min(0.95, 0.30 + 0.65 * cur / max(1, steps)), 2))
            return out

        pipe.scheduler.step = tracked_step
        try:
            images = pipe(
                prompt=prompt,
                negative_prompt=negative_prompt,
                height=h,
                width=w,
                num_inference_steps=steps,
                generator=gen,
                output="images",
            )
        finally:
            pipe.scheduler.step = orig_step

        img = images[0]
        prog("Saving WebP", 0.98)
        stem = f"anima_{int(time.time() * 1000)}_{tid[:6]}"
        fname, tname = f"{stem}.webp", f"{stem}_thumb.webp"
        img.save(OUTPUT_DIR / fname, format="WEBP", quality=90, method=4)
        thumb = img.copy()
        thumb.thumbnail((256, 256))
        thumb.save(OUTPUT_DIR / tname, format="WEBP", quality=80, method=4)
        elapsed = round(time.perf_counter() - t0, 2)

    return {
        "id": tid,
        "filename": fname,
        "image_path": f"/api/gpu/m/anima/images/{fname}",
        "thumb_path": f"/api/gpu/m/anima/images/{tname}",
        "prompt": prompt,
        "negative_prompt": negative_prompt,
        "width": w,
        "height": h,
        "steps": steps,
        "guidance_scale": guidance_scale,
        "seed": seed,
        "lora": lora_uri or None,
        "lora_scale": lora_scale if lora_uri else None,
        "gpu_elapsed_s": elapsed,
        "created_at": int(time.time() * 1000),
    }


def extra_get(path: str):
    if path == "/loras":
        items = scan_loras()
        return 200, {"loras": items, "count": len(items)}
    return None


def preload_pipe() -> None:
    with _LOCK:
        ensure_pipe()


if __name__ == "__main__":
    ColabService(
        service_id="anima",
        port=int(os.environ.get("PORT", "7860")),
        output_dir=str(OUTPUT_DIR),
        run_task=run_anima,
        extra_get=extra_get,
        preload=preload_pipe,
        meta_fn=lambda: {
            "gpu": _GPU,
            "model_loaded": _PIPE is not None,
            "stage": _STAGE,
            "current_lora": _CUR_LORA.name if _CUR_LORA else None,
        },
    ).serve()
