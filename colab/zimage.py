#!/usr/bin/env python3
"""Z-Image-Turbo + Google Drive LoRA service plugin for Colab."""

from __future__ import annotations

import base64
import gc
import json
import os
import re
import subprocess
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from typing import Any

from base import ColabService

GDRIVE_SA = os.environ.get("GDRIVE_SA_PATH", "/tmp/gdrive-sa.json")
LORA_CACHE = "/tmp/lora_cache"
os.makedirs(LORA_CACHE, exist_ok=True)

_PIPE = None
_CUR_LORA = None
_GPU = "unknown"
_STAGE = "Starting"
_LOCK = threading.Lock()


def mint_gdrive_token() -> str:
    sa = json.loads(open(GDRIVE_SA, encoding="utf-8").read())
    now = int(time.time())
    b64 = lambda b: base64.urlsafe_b64encode(b).rstrip(b"=").decode("ascii")
    hdr = b64(json.dumps({"alg": "RS256", "typ": "JWT"}).encode())
    clm = b64(json.dumps({
        "iss": sa["client_email"],
        "scope": "https://www.googleapis.com/auth/drive.readonly",
        "aud": sa["token_uri"],
        "iat": now,
        "exp": now + 3600,
    }).encode())
    with tempfile.NamedTemporaryFile("w", delete=False) as kf:
        kf.write(sa["private_key"])
        kpath = kf.name
    try:
        os.chmod(kpath, 0o600)
        sig = subprocess.check_output(["openssl", "dgst", "-sha256", "-sign", kpath], input=f"{hdr}.{clm}".encode())
    finally:
        os.path.exists(kpath) and os.remove(kpath)
    data = urllib.parse.urlencode({
        "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
        "assertion": f"{hdr}.{clm}.{b64(sig)}",
    }).encode()
    with urllib.request.urlopen(urllib.request.Request(sa["token_uri"], data=data, method="POST"), timeout=20) as r:
        return str(json.loads(r.read())["access_token"])


def scan_loras() -> list[dict[str, Any]]:
    if not os.path.isfile(GDRIVE_SA):
        return []
    tok = mint_gdrive_token()
    q = urllib.parse.quote("trashed = false and (name contains '.safetensors' or name = 'config.yaml')")
    url = f"https://www.googleapis.com/drive/v3/files?q={q}&fields=files(id,name,parents,size)&pageSize=100&supportsAllDrives=true&includeItemsFromAllDrives=true"
    files = json.loads(urllib.request.urlopen(urllib.request.Request(url, headers={"Authorization": f"Bearer {tok}"}), timeout=20).read()).get("files", [])
    triggers: dict[str, str] = {}
    for f in files:
        if f.get("name") == "config.yaml":
            try:
                txt = urllib.request.urlopen(
                    urllib.request.Request(f"https://www.googleapis.com/drive/v3/files/{f['id']}?alt=media&supportsAllDrives=true", headers={"Authorization": f"Bearer {tok}"}),
                    timeout=15,
                ).read().decode("utf-8", "replace")
                m = re.search(r"trigger_word\s*:\s*['\"]?([^'\"\r\n#]+)", txt)
                if m:
                    for p in f.get("parents") or []:
                        triggers[p] = m.group(1).strip()
            except Exception:
                pass
    out = []
    for f in files:
        name = str(f.get("name", ""))
        if not name.endswith(".safetensors"):
            continue
        tw = next((triggers[p] for p in (f.get("parents") or []) if p in triggers), "")
        sz = int(f.get("size") or 0)
        out.append({"id": f["id"], "name": name, "size_mb": round(sz / (1024 * 1024), 1) if sz else None, "trigger_word": tw, "gdrive_uri": f"gdrive://{f['id']}/{name}"})
    return sorted(out, key=lambda x: x["name"])


def fetch_lora(uri: str, prog) -> str:
    if not uri.startswith("gdrive://"):
        return uri
    fid, _, fname = uri[9:].partition("/")
    cached = os.path.join(LORA_CACHE, f"{fid}_{os.path.basename(fname) or fid + '.safetensors'}")
    if os.path.isfile(cached):
        return cached
    prog("Downloading LoRA", 0.05)
    tok = mint_gdrive_token()
    tmp = f"{cached}.part.{os.getpid()}"
    try:
        req = urllib.request.Request(f"https://www.googleapis.com/drive/v3/files/{fid}?alt=media&supportsAllDrives=true", headers={"Authorization": f"Bearer {tok}"})
        with urllib.request.urlopen(req, timeout=300) as r, open(tmp, "wb") as f:
            total, done = int(r.headers.get("Content-Length") or 0), 0
            while chunk := r.read(1024 * 1024):
                f.write(chunk)
                done += len(chunk)
                if total > 0:
                    prog(f"LoRA {min(100, int(done * 100 / total))}% ({done // 1048576}/{max(1, total // 1048576)} MB)", round(0.05 + 0.30 * done / total, 2))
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
