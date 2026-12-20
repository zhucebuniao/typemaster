#!/usr/bin/env python3
"""Z-Image-Turbo + Google Drive LoRA service plugin for Colab."""

from __future__ import annotations

import gc
import hashlib
import os
import re
import shutil
import sys
import threading
import time
from typing import Any

from base import ColabService

DRIVE_ROOT = os.environ.get("DRIVE_ROOT", "/content/drive/MyDrive")
LORA_DIR = os.environ.get("LORA_DIR", "").strip()
LORA_FOLDER = os.environ.get("LORA_FOLDER", "my_zimage_lora").strip()
LORA_CACHE = "/tmp/lora_cache"
os.makedirs(LORA_CACHE, exist_ok=True)

_PIPE = None
_CUR_LORA = None
_GPU = "unknown"
_STAGE = "Starting"
_LOCK = threading.Lock()
_CACHED_LORA_DIRS: list[str] | None = None


def _read_trigger(dir_path: str) -> str:
    cfg = os.path.join(dir_path, "config.yaml")
    if not os.path.isfile(cfg):
        return ""
    try:
        txt = open(cfg, encoding="utf-8", errors="replace").read()
        m = re.search(r"trigger_word\s*:\s*['\"]?([^'\"\r\n#]+)", txt)
        return m.group(1).strip() if m else ""
    except Exception:
        return ""


def _resolve_lora_dirs() -> list[str]:
    global _CACHED_LORA_DIRS
    if LORA_DIR:
        return [LORA_DIR] if os.path.isdir(LORA_DIR) else []
    if _CACHED_LORA_DIRS and all(os.path.isdir(d) for d in _CACHED_LORA_DIRS):
        return _CACHED_LORA_DIRS
    if not os.path.isdir(DRIVE_ROOT):
        return []
    if not LORA_FOLDER:
        return [DRIVE_ROOT]

    direct = os.path.join(DRIVE_ROOT, LORA_FOLDER)
    if os.path.isdir(direct):
        _CACHED_LORA_DIRS = [direct]
        return _CACHED_LORA_DIRS

    # Breadth-first search under DRIVE_ROOT (max depth 4) for matching folder name
    target = LORA_FOLDER.lower()
    skip = {".git", "node_modules", ".Trash-0", "__pycache__"}
    found: list[str] = []
    seen: set[str] = {os.path.realpath(DRIVE_ROOT)}
    queue: list[tuple[str, int]] = [(DRIVE_ROOT, 0)]
    while queue:
        cur, depth = queue.pop(0)
        if depth >= 4:
            continue
        try:
            entries = list(os.scandir(cur))
        except OSError:
            continue
        for ent in entries:
            if ent.name in skip or ent.name.startswith("."):
                continue
            try:
                if not ent.is_dir(follow_symlinks=True):
                    continue
                real = os.path.realpath(ent.path)
            except OSError:
                continue
            if real in seen:
                continue
            seen.add(real)
            if ent.name.lower() == target:
                found.append(ent.path)
            else:
                queue.append((ent.path, depth + 1))
    if found:
        _CACHED_LORA_DIRS = found
    return found


def scan_loras() -> list[dict[str, Any]]:
    dirs_to_scan = _resolve_lora_dirs()
    if not dirs_to_scan:
        print(f"[zimage] scan_loras: folder '{LORA_FOLDER}' not found under {DRIVE_ROOT}", flush=True)
        return []
    out: list[dict[str, Any]] = []
    skip = {".git", "node_modules", ".Trash-0", "__pycache__"}
    for base in dirs_to_scan:
        for root, dirs, files in os.walk(base):
            dirs[:] = [d for d in dirs if d not in skip and not d.startswith(".")]
            tw: str | None = None
            for name in files:
                if not name.endswith(".safetensors"):
                    continue
                full = os.path.join(root, name)
                try:
                    sz = os.path.getsize(full)
                except OSError:
                    sz = 0
                if tw is None:
                    tw = _read_trigger(root)
                fid = hashlib.md5(full.encode("utf-8")).hexdigest()[:12]
                out.append({
                    "id": fid,
                    "name": name,
                    "size_mb": round(sz / (1024 * 1024), 1) if sz else None,
                    "trigger_word": tw,
                    "gdrive_uri": full,
                })
    print(f"[zimage] scan_loras: dirs={dirs_to_scan} count={len(out)}", flush=True)
    return sorted(out, key=lambda x: x["name"])


def fetch_lora(path: str, prog) -> str:
    if not os.path.isfile(path):
        raise FileNotFoundError(f"LoRA not found: {path}")
    fid = hashlib.md5(path.encode("utf-8")).hexdigest()[:10]
    cached = os.path.join(LORA_CACHE, f"{fid}_{os.path.basename(path)}")
    if os.path.isfile(cached):
        return cached
    prog("Caching LoRA", 0.15)
    tmp = f"{cached}.part.{os.getpid()}"
    try:
        shutil.copy2(path, tmp)
        os.replace(tmp, cached)
    except Exception:
        os.path.exists(tmp) and os.remove(tmp)
        raise
    return cached


def _watch_hf_download(stop_evt: threading.Event) -> None:
    global _STAGE
    cache = os.path.expanduser("~/.cache/huggingface/hub")
    while not stop_evt.is_set():
        total = 0
        if os.path.isdir(cache):
            for root, _, files in os.walk(cache):
                for fn in files:
                    try:
                        total += os.path.getsize(os.path.join(root, fn))
                    except OSError:
                        pass
        if total > 0:
            _STAGE = f"Downloading model ({total / (1024**3):.1f} GB)"
        stop_evt.wait(2.0)


def ensure_pipe():
    global _PIPE, _GPU, _STAGE
    if _PIPE is not None:
        return _PIPE
    _STAGE = "Loading Z-Image-Turbo"
    import torch
    from diffusers import ZImagePipeline

    _GPU = torch.cuda.get_device_name(0) if torch.cuda.is_available() else "CPU"
    vram = torch.cuda.get_device_properties(0).total_memory / (1024**3) if torch.cuda.is_available() else 0.0
    stop_evt = threading.Event()
    threading.Thread(target=_watch_hf_download, args=(stop_evt,), daemon=True).start()
    try:
        pipe = ZImagePipeline.from_pretrained("Tongyi-MAI/Z-Image-Turbo", torch_dtype=torch.bfloat16)
    finally:
        stop_evt.set()
    _STAGE = "Moving to GPU"
    pipe.to("cuda") if vram >= 22 else (pipe.enable_model_cpu_offload() if torch.cuda.is_available() else None)
    pipe.vae.enable_tiling()
    _PIPE, _STAGE = pipe, "Ready"
    return _PIPE


def run_zimage(tid: str, body: dict[str, Any], prog) -> dict[str, Any]:
    global _CUR_LORA
    import torch

    prompt = str(body.get("prompt") or "").strip()
    if not prompt:
        raise ValueError("prompt is required")
    w, h, steps = int(body.get("width") or 768), int(body.get("height") or 1344), int(body.get("steps") or 9)
    seed_raw = body.get("seed")
    seed = int(seed_raw) if seed_raw is not None and str(seed_raw).strip() != "" else int(time.time() * 1000) % (2**31 - 1)
    lora_uri = str(body.get("lora") or "").strip()
    lora_scale = float(body.get("lora_scale") if body.get("lora_scale") is not None else 0.8)

    with _LOCK:
        if _PIPE is None:
            prog(_STAGE if _STAGE != "Starting" else "Loading Z-Image-Turbo", 0.05)
        pipe = ensure_pipe()
        t0 = time.perf_counter()
        if lora_uri and lora_scale > 0:
            local = fetch_lora(lora_uri, prog)
            if _CUR_LORA != local:
                prog("Applying LoRA", 0.38)
                if _CUR_LORA:
                    try:
                        pipe.unload_lora_weights()
                    except Exception:
                        pass
                    gc.collect()
                    torch.cuda.is_available() and torch.cuda.empty_cache()
                if os.path.isfile(local):
                    pipe.load_lora_weights(os.path.dirname(local), weight_name=os.path.basename(local), adapter_name="default")
                else:
                    pipe.load_lora_weights(local, adapter_name="default")
                _CUR_LORA = local
            pipe.set_adapters(["default"], adapter_weights=[lora_scale])
        elif _CUR_LORA:
            try:
                pipe.unload_lora_weights()
            except Exception:
                pass
            _CUR_LORA = None

        gen = torch.Generator("cuda" if torch.cuda.is_available() else "cpu").manual_seed(seed)
        prog(f"Step 0/{steps}", 0.42)

        def cb(_p, idx, _t, kw):
            prog(f"Step {idx + 1}/{steps}", round(min(0.96, 0.42 + 0.54 * (idx + 1) / max(1, steps)), 2))
            return kw

        kw = dict(prompt=prompt, height=h, width=w, num_inference_steps=steps, guidance_scale=0.0, generator=gen)
        try:
            img = pipe(**kw, callback_on_step_end=cb).images[0]
        except TypeError:
            img = pipe(**kw).images[0]

        prog("Saving WebP", 0.98)
        stem = f"zimage_{int(time.time() * 1000)}_{tid[:6]}"
        fname, tname = f"{stem}.webp", f"{stem}_thumb.webp"
        img.save(os.path.join("/content/outputs", fname), format="WEBP", quality=90, method=4)
        thumb = img.copy()
        thumb.thumbnail((256, 256))
        thumb.save(os.path.join("/content/outputs", tname), format="WEBP", quality=80, method=4)
        elapsed = round(time.perf_counter() - t0, 2)

    return {
        "id": tid, "filename": fname, "image_path": f"/api/gpu/m/zimage/images/{fname}",
        "thumb_path": f"/api/gpu/m/zimage/images/{tname}",
        "prompt": prompt, "width": w, "height": h, "steps": steps, "seed": seed,
        "lora": lora_uri or None, "lora_scale": lora_scale if lora_uri else None,
        "gpu_elapsed_s": elapsed, "created_at": int(time.time() * 1000),
    }


def extra_get(path: str):
    if path == "/loras":
        try:
            items = scan_loras()
            return 200, {"loras": items, "count": len(items)}
        except Exception as exc:
            print(f"[zimage] scan_loras failed: {exc}", file=sys.stderr, flush=True)
            return 500, {"error": "Failed to load LoRAs"}
    return None


def preload_pipe() -> None:
    with _LOCK:
        ensure_pipe()


if __name__ == "__main__":
    ColabService(
        service_id="colab",
        port=int(os.environ.get("PORT", "7860")),
        output_dir="/content/outputs",
        run_task=run_zimage,
        extra_get=extra_get,
        preload=preload_pipe,
        meta_fn=lambda: {"gpu": _GPU, "model_loaded": _PIPE is not None, "stage": _STAGE, "current_lora": os.path.basename(_CUR_LORA) if _CUR_LORA else None},
    ).serve()
