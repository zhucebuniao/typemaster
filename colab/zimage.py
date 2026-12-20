#!/usr/bin/env python3
"""Z-Image-Turbo + Google Drive LoRA service plugin for Colab."""

from __future__ import annotations

import gc
import hashlib
import os
import re
import shutil
import threading
import time
from pathlib import Path
from typing import Any

from base import ColabService

LORA_DIR = Path(os.environ.get("LORA_DIR", "/content/drive/MyDrive/my_zimage_lora"))
LORA_CACHE = Path("/tmp/lora_cache")
OUTPUT_DIR = Path("/content/outputs")
LORA_CACHE.mkdir(parents=True, exist_ok=True)

_PIPE = None
_CUR_LORA: Path | None = None
_GPU = "unknown"
_STAGE = "Starting"
_LOCK = threading.Lock()


def _read_trigger(dir_path: Path) -> str:
    cfg = dir_path / "config.yaml"
    if not cfg.is_file():
        return ""
    m = re.search(r"trigger_word\s*:\s*['\"]?([^'\"\r\n#]+)", cfg.read_text("utf-8", errors="replace"))
    return m.group(1).strip() if m else ""


def scan_loras() -> list[dict[str, Any]]:
    if not LORA_DIR.is_dir():
        print(f"[zimage] LORA_DIR not found: {LORA_DIR}", flush=True)
        return []
    triggers: dict[Path, str] = {}
    items: list[dict[str, Any]] = []
    for p in sorted(LORA_DIR.rglob("*.safetensors"), key=lambda x: x.name):
        if p.parent not in triggers:
            triggers[p.parent] = _read_trigger(p.parent)
        full = str(p)
        items.append({
            "id": hashlib.md5(full.encode("utf-8")).hexdigest()[:12],
            "name": p.name,
            "size_mb": round(p.stat().st_size / (1024 * 1024), 1),
            "trigger_word": triggers[p.parent],
            "gdrive_uri": full,
        })
    print(f"[zimage] scan_loras: dir={LORA_DIR} count={len(items)}", flush=True)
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
    _STAGE = "Loading Z-Image-Turbo"
    import torch
    from diffusers import ZImagePipeline

    has_cuda = torch.cuda.is_available()
    _GPU = torch.cuda.get_device_name(0) if has_cuda else "CPU"
    vram_gb = torch.cuda.get_device_properties(0).total_memory / (1024**3) if has_cuda else 0.0

    pipe = ZImagePipeline.from_pretrained("Tongyi-MAI/Z-Image-Turbo", torch_dtype=torch.bfloat16)
    _STAGE = "Moving to GPU"
    if vram_gb >= 22:
        pipe.to("cuda")
    elif has_cuda:
        pipe.enable_model_cpu_offload()
    pipe.vae.enable_tiling()
    _PIPE, _STAGE = pipe, "Ready"
    return _PIPE


def run_zimage(tid: str, body: dict[str, Any], prog) -> dict[str, Any]:
    global _CUR_LORA
    import torch

    prompt = str(body.get("prompt") or "").strip()
    if not prompt:
        raise ValueError("prompt is required")
    w = int(body.get("width") or 768)
    h = int(body.get("height") or 1344)
    steps = int(body.get("steps") or 9)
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
                prog("Applying LoRA", 0.38)
                _unload_lora(pipe)
                pipe.load_lora_weights(str(local.parent), weight_name=local.name, adapter_name="default")
                _CUR_LORA = local
            pipe.set_adapters(["default"], adapter_weights=[lora_scale])
        else:
            _unload_lora(pipe)

        gen = torch.Generator("cuda" if torch.cuda.is_available() else "cpu").manual_seed(seed)
        prog(f"Step 0/{steps}", 0.42)

        def on_step(_p, idx, _t, kw):
            prog(f"Step {idx + 1}/{steps}", round(min(0.96, 0.42 + 0.54 * (idx + 1) / max(1, steps)), 2))
            return kw

        img = pipe(
            prompt=prompt,
            height=h,
            width=w,
            num_inference_steps=steps,
            guidance_scale=0.0,
            generator=gen,
            callback_on_step_end=on_step,
        ).images[0]

        prog("Saving WebP", 0.98)
        stem = f"zimage_{int(time.time() * 1000)}_{tid[:6]}"
        fname, tname = f"{stem}.webp", f"{stem}_thumb.webp"
        img.save(OUTPUT_DIR / fname, format="WEBP", quality=90, method=4)
        thumb = img.copy()
        thumb.thumbnail((256, 256))
        thumb.save(OUTPUT_DIR / tname, format="WEBP", quality=80, method=4)
        elapsed = round(time.perf_counter() - t0, 2)

    return {
        "id": tid,
        "filename": fname,
        "image_path": f"/api/gpu/m/zimage/images/{fname}",
        "thumb_path": f"/api/gpu/m/zimage/images/{tname}",
        "prompt": prompt,
        "width": w,
        "height": h,
        "steps": steps,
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
        service_id="colab",
        port=int(os.environ.get("PORT", "7860")),
        output_dir=str(OUTPUT_DIR),
        run_task=run_zimage,
        extra_get=extra_get,
        preload=preload_pipe,
        meta_fn=lambda: {
            "gpu": _GPU,
            "model_loaded": _PIPE is not None,
            "stage": _STAGE,
            "current_lora": _CUR_LORA.name if _CUR_LORA else None,
        },
    ).serve()
