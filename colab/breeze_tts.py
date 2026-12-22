#!/usr/bin/env python3
"""Breeze-TTS-2 service plugin for Colab (L4 / T4)."""

from __future__ import annotations

import base64
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

from base import ColabService

REPO_DIR = Path(os.environ.get("BREEZE_REPO_DIR", "/content/breeze-tts"))
MODEL_DIR = Path(os.environ.get("BREEZE_MODEL_DIR", "/content/breeze-tts-2"))
OUTPUT_DIR = Path("/content/tts_outputs")
REF_DIR = Path("/tmp/tts_refs")
REF_DIR.mkdir(parents=True, exist_ok=True)
if str(REPO_DIR) not in sys.path:
    sys.path.insert(0, str(REPO_DIR))

_RT = _TOK = _ATOK = _MODEL = None
_GPU = "unknown"
_STAGE = "Starting"
_LOCK = threading.Lock()


def ensure_rt():
    global _RT, _TOK, _ATOK, _MODEL, _GPU, _STAGE
    if _RT is not None:
        return _RT
    _STAGE = "Loading Breeze-TTS-2"
    import torch
    from breeze_infer.runtime import load_runtime, resolve_device, update_generation_config_for_breeze
    from models.fast_streaming import FastBreezeStreamingRuntime, FastStreamingConfig

    _GPU = torch.cuda.get_device_name(0) if torch.cuda.is_available() else "CPU"
    tok, model, atok = load_runtime(MODEL_DIR, device=resolve_device(), attn_implementation="eager")
    update_generation_config_for_breeze(model)
    cfg = FastStreamingConfig(max_new_tokens=1500, max_seq_len=2048, fast_all=False, repetition_penalty=1.1)
    _TOK, _MODEL, _ATOK = tok, model, atok
    _RT = FastBreezeStreamingRuntime(model, atok, cfg, tokenizer=tok)
    _STAGE = "Ready"
    return _RT


def normalize_audio(audio, target_dbfs: float = -16.0, peak_limit: float = 0.94):
    import numpy as np

    arr = np.asarray(audio, dtype=np.float32).reshape(-1)
    if arr.size == 0:
        return arr
    arr = arr - float(np.mean(arr))
    abs_arr = np.abs(arr)
    active = arr[abs_arr > 0.0056]
    rms = float(np.sqrt(np.mean(active * active))) if active.size > 0 else float(np.sqrt(np.mean(arr * arr)))
    if rms > 1e-6:
        target_rms = 10.0 ** (target_dbfs / 20.0)
        gain = min(target_rms / rms, 10.0)
        arr = arr * gain
    peak = float(np.max(np.abs(arr)))
    if peak > peak_limit:
        arr = arr * (peak_limit / peak)
    return np.clip(arr, -1.0, 1.0)


def run_tts(tid: str, body: dict[str, Any], prog) -> dict[str, Any]:
    import soundfile as sf
    from breeze_infer.runtime import set_all_seeds
    from breeze_infer.templates import get_template, prepare_inputs, select_template_name

    text = str(body.get("text") or "").strip()
    if not text:
        raise ValueError("text is required")
    inst = str(body.get("instruction") or "").strip() or None
    cfg_scale = float(body["cfg_scale"]) if body.get("cfg_scale") is not None else (4.0 if inst else 1.0)
    seed_raw = body.get("seed")
    seed = int(seed_raw) if seed_raw not in (None, "") else int(time.time() * 1000) % (2**31 - 1)

    ref_b64, ref_text = body.get("ref_audio_b64"), str(body.get("ref_text") or "").strip()
    ref_path: Path | None = None
    ref_cleanup: list[Path] = []
    if ref_b64:
        if not ref_text:
            raise ValueError("ref_text is required with ref_audio")
        REF_DIR.mkdir(parents=True, exist_ok=True)
        ext = str(body.get("ref_audio_ext") or ".wav").lower()
        if not ext.startswith("."):
            ext = "." + ext
        raw_path = REF_DIR / f"ref_{tid}{ext}"
        raw_path.write_bytes(base64.b64decode(ref_b64))
        ref_cleanup.append(raw_path)
        if ext != ".wav":
            wav_path = REF_DIR / f"ref_{tid}.wav"
            proc = subprocess.run(
                ["ffmpeg", "-y", "-i", str(raw_path), "-ac", "1", "-ar", "24000", "-c:a", "pcm_s16le", str(wav_path)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
            )
            if proc.returncode != 0 or not wav_path.is_file():
                raise ValueError(f"Unsupported reference audio format ({ext}): {proc.stderr.strip()[-200:]}")
            ref_cleanup.append(wav_path)
            ref_path = wav_path
        else:
            ref_path = raw_path

    try:
        with _LOCK:
            if _RT is None:
                prog("Loading model", None)
            rt = ensure_rt()
            t0 = time.perf_counter()
            prog("Preparing inputs", None)
            req: dict[str, Any] = {"id": tid, "text": text, "speaker": "S0"}
            if inst:
                req["instruction"] = inst
            if ref_path:
                req.update(ref_audio_path=str(ref_path), ref_text=ref_text)

            tpl = select_template_name(req)
            eff_cfg = max(0.1, cfg_scale) if inst else 1.0
            set_all_seeds(seed)
            inputs = prepare_inputs(
                _TOK, _ATOK, _MODEL, [req], get_template(tpl),
                guidance_scale=eff_cfg, guidance_scale_ref=None, guidance_scale_ins=None,
            )

            fname = f"tts_{int(time.time() * 1000)}_{tid[:6]}.wav"
            chunks = []
            frames, last_t = 0, 0.0
            prog("Synthesizing 0.0s", None)
            for chunk in rt.iter_audio_chunks(inputs, request_id=tid, seed=seed):
                chunks.append(chunk.audio)
                frames += len(chunk.audio)
                if time.monotonic() - last_t >= 0.25:
                    prog(f"Synthesizing {frames / rt.sample_rate:.1f}s", None)
                    last_t = time.monotonic()

            import numpy as np
            full_audio = np.concatenate(chunks) if chunks else np.zeros(0, dtype=np.float32)
            full_audio = normalize_audio(full_audio, target_dbfs=-16.0, peak_limit=0.94)
            sf.write(OUTPUT_DIR / fname, full_audio, rt.sample_rate, subtype="PCM_16")

            elapsed = round(time.perf_counter() - t0, 2)
            dur = round(frames / rt.sample_rate, 2)
    finally:
        for p in ref_cleanup:
            p.unlink(missing_ok=True)

    return {
        "id": tid,
        "filename": fname,
        "audio_path": f"/api/gpu/m/tts/files/{fname}",
        "text": text,
        "instruction": inst,
        "cloned": bool(ref_b64),
        "cfg_scale": eff_cfg,
        "seed": seed,
        "duration_s": dur,
        "gpu_elapsed_s": elapsed,
        "created_at": int(time.time() * 1000),
    }


def preload_rt() -> None:
    with _LOCK:
        ensure_rt()


if __name__ == "__main__":
    ColabService(
        service_id=os.environ.get("SERVICE_ID", "tts"),
        port=int(os.environ.get("PORT", "7861")),
        output_dir=str(OUTPUT_DIR),
        run_task=run_tts,
        preload=preload_rt,
        meta_fn=lambda: {"model": "Breeze-TTS-2", "gpu": _GPU, "model_loaded": _RT is not None, "stage": _STAGE},
    ).serve()
