#!/usr/bin/env python3
"""Colab Breeze-TTS-2 async HTTP server + cloudflared Quick Tunnel + Hub registration.

Runs inside Google Colab (T4 15GB or L4 24GB):
  - Keeps BreezeBlue/Breeze-TTS-2 warm in GPU VRAM via official FastBreezeStreamingRuntime
  - Async task API: POST /tasks (202) -> GET /tasks/<id> (no 524 timeouts)
  - Full HTTP Range (206 Partial Content) streaming on GET /files/<name>.wav for Safari audio
  - Supports Plain TTS, Voice Design (instruction + cfg_scale), and Voice Clone (ref_audio + ref_text)
  - Registers tunnel as service id="tts" on Cloudflare Hybrid Hub
"""

from __future__ import annotations

import base64
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

REPO_DIR = Path(os.environ.get("BREEZE_REPO_DIR", "/content/breeze-tts"))
MODEL_DIR = Path(os.environ.get("BREEZE_MODEL_DIR", "/content/breeze-tts-2"))
HUB_URL = os.environ.get("HUB_URL", "https://hybrid-hub.qxq-199212.workers.dev").rstrip("/")
HUB_TOKEN = os.environ.get("HUB_TOKEN", "").strip()
SERVICE_ID = os.environ.get("SERVICE_ID", "tts")
PORT = int(os.environ.get("PORT", "7861"))

OUTPUT_DIR = Path("/content/tts_outputs")
REF_DIR = Path("/tmp/tts_refs")
HISTORY_FILE = OUTPUT_DIR / "history.json"

OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
REF_DIR.mkdir(parents=True, exist_ok=True)

if str(REPO_DIR) not in sys.path:
    sys.path.insert(0, str(REPO_DIR))

_RUNTIME = None
_TOKENIZER = None
_AUDIO_TOKENIZER = None
_MODEL = None
_GPU_NAME = "unknown"
_STAGE = "Starting"
_MODEL_LOCK = threading.Lock()
_HISTORY_LOCK = threading.Lock()
_TASKS_LOCK = threading.Lock()
_TASKS: dict[str, dict[str, Any]] = {}
_QUEUE: queue.Queue[str] = queue.Queue()


def load_history() -> list[dict[str, Any]]:
    if not HISTORY_FILE.is_file():
        return []
    try:
        return json.loads(HISTORY_FILE.read_text(encoding="utf-8"))
    except Exception:
        return []


def append_history(entry: dict[str, Any]) -> None:
    with _HISTORY_LOCK:
        items = load_history()
        items.insert(0, entry)
        items = items[:50]
        HISTORY_FILE.write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")


def ensure_runtime():
    global _RUNTIME, _TOKENIZER, _AUDIO_TOKENIZER, _MODEL, _GPU_NAME, _STAGE
    if _RUNTIME is not None:
        return _RUNTIME

    _STAGE = "Loading Breeze-TTS-2"
    import torch
    from breeze_infer.runtime import (
        load_runtime,
        resolve_device,
        update_generation_config_for_breeze,
    )
    from models.fast_streaming import FastBreezeStreamingRuntime, FastStreamingConfig

    if torch.cuda.is_available():
        _GPU_NAME = torch.cuda.get_device_name(0)
        vram_gib = torch.cuda.get_device_properties(0).total_memory / (1024**3)
    else:
        _GPU_NAME = "CPU"
        vram_gib = 0.0

    print(f"[breeze-tts] loading {MODEL_DIR} on {_GPU_NAME} ({vram_gib:.1f} GiB)...", flush=True)
    tokenizer, model, audio_tokenizer = load_runtime(
        MODEL_DIR,
        device=resolve_device(),
        attn_implementation="eager",
    )
    update_generation_config_for_breeze(model)

    config = FastStreamingConfig(
        max_new_tokens=1500,
        max_seq_len=2048,
        fast_all=False,
        repetition_penalty=1.1,
    )
    runtime = FastBreezeStreamingRuntime(model, audio_tokenizer, config, tokenizer=tokenizer)

    _TOKENIZER = tokenizer
    _MODEL = model
    _AUDIO_TOKENIZER = audio_tokenizer
    _RUNTIME = runtime
    _STAGE = "Ready"
    print("[breeze-tts] model ready.", flush=True)
    return _RUNTIME


def synthesize(task_id: str, params: dict[str, Any], on_progress=None) -> dict[str, Any]:
    import soundfile as sf
    from breeze_infer.runtime import set_all_seeds
    from breeze_infer.templates import get_template, prepare_inputs, select_template_name

    def report(stage: str) -> None:
        if on_progress:
            on_progress(stage)

    text = str(params.get("text") or "").strip()
    if not text:
        raise ValueError("text is required")

    instruction = str(params.get("instruction") or "").strip() or None
    cfg_scale = float(params.get("cfg_scale") if params.get("cfg_scale") is not None else (4.0 if instruction else 1.0))
    if cfg_scale <= 0:
        cfg_scale = 1.0
    seed_raw = params.get("seed")
    seed = int(seed_raw) if seed_raw is not None and str(seed_raw).strip() != "" else int(time.time() * 1000) % (2**31 - 1)

    ref_audio_b64 = params.get("ref_audio_b64")
    ref_text = str(params.get("ref_text") or "").strip()
    ref_path: Path | None = None
    if ref_audio_b64:
        if not ref_text:
            raise ValueError("ref_text is required when ref_audio is provided")
        ext = str(params.get("ref_audio_ext") or ".wav").strip()
        if not ext.startswith("."):
            ext = "." + ext
        raw_ref = base64.b64decode(ref_audio_b64)
        ref_path = REF_DIR / f"ref_{task_id}{ext}"
        ref_path.write_bytes(raw_ref)

    with _MODEL_LOCK:
        if _RUNTIME is None:
            report("Loading model")
        runtime = ensure_runtime()
        t0 = time.perf_counter()
        report("Preparing inputs")

        req: dict[str, Any] = {
            "id": task_id,
            "text": text,
            "speaker": "S0",
        }
        if instruction:
            req["instruction"] = instruction
        if ref_path is not None:
            req["ref_audio_path"] = str(ref_path)
            req["ref_text"] = ref_text

        template_name = select_template_name(req)
        effective_cfg = 1.0 if template_name == "tts_plain" else cfg_scale
        set_all_seeds(seed)
        inputs = prepare_inputs(
            _TOKENIZER,
            _AUDIO_TOKENIZER,
            _MODEL,
            [req],
            get_template(template_name),
            guidance_scale=effective_cfg,
            guidance_scale_ref=None,
            guidance_scale_ins=None,
        )

        filename = f"tts_{int(time.time() * 1000)}_{task_id[:6]}.wav"
        out_path = OUTPUT_DIR / filename
        total_frames = 0
        last_report = 0.0
        report("Synthesizing 0.0s")
        with sf.SoundFile(
            out_path,
            mode="w",
            samplerate=runtime.sample_rate,
            channels=1,
            subtype="PCM_16",
        ) as wav_file:
            for chunk in runtime.iter_audio_chunks(inputs, request_id=task_id, seed=seed):
                wav_file.write(chunk.audio)
                total_frames += len(chunk.audio)
                now = time.monotonic()
                if now - last_report >= 0.25:
                    cur_s = total_frames / max(1, runtime.sample_rate)
                    report(f"Synthesizing {cur_s:.1f}s")
                    last_report = now

        elapsed_s = round(time.perf_counter() - t0, 2)
        duration_s = round(total_frames / max(1, runtime.sample_rate), 2)

    if ref_path and ref_path.exists():
        try:
            ref_path.unlink()
        except Exception:
            pass

    entry = {
        "id": task_id,
        "filename": filename,
        "audio_path": f"/api/service/{SERVICE_ID}/files/{filename}",
        "text": text,
        "instruction": instruction,
        "cloned": bool(ref_audio_b64),
        "cfg_scale": cfg_scale,
        "seed": seed,
        "duration_s": duration_s,
        "gpu_elapsed_s": elapsed_s,
        "created_at": int(time.time() * 1000),
    }
    append_history(entry)
    return entry


def worker_loop() -> None:
    while True:
        task_id = _QUEUE.get()
        with _TASKS_LOCK:
            task = _TASKS.get(task_id)
            if not task:
                continue
            task["status"] = "running"
            task["stage"] = "Starting"
            params = task["params"]

        def on_prog(stage: str) -> None:
            with _TASKS_LOCK:
                t = _TASKS.get(task_id)
                if t:
                    t["stage"] = stage

        try:
            result = synthesize(task_id, params, on_progress=on_prog)
            with _TASKS_LOCK:
                task["status"] = "completed"
                task["stage"] = "Done"
                task["result"] = result
        except Exception as exc:
            print(f"[breeze-tts] task {task_id} failed: {exc}", file=sys.stderr, flush=True)
            with _TASKS_LOCK:
                task["status"] = "failed"
                task["error"] = str(exc)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt: str, *args: Any) -> None:
        print(f"[http] {self.address_string()} {fmt % args}", flush=True)

    def _send_json(self, data: Any, status: int = 200) -> None:
        raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _authorized(self) -> bool:
        if not HUB_TOKEN:
            return True
        return self.headers.get("X-Hub-Secret", "").strip() == HUB_TOKEN

    def _serve_file_range(self, full: Path) -> None:
        size = full.stat().st_size
        range_hdr = self.headers.get("Range")
        start = 0
        end = size - 1
        status = 200

        if range_hdr and range_hdr.startswith("bytes="):
            spec = range_hdr[6:].split(",")[0].strip()
            s_str, _, e_str = spec.partition("-")
            if s_str:
                start = int(s_str)
                end = int(e_str) if e_str else size - 1
            elif e_str:
                start = max(0, size - int(e_str))
            start = max(0, min(start, size - 1))
            end = max(start, min(end, size - 1))
            status = 206

        length = end - start + 1
        self.send_response(status)
        self.send_header("Content-Type", "audio/wav")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.send_header("Cache-Control", "public, max-age=3600")
        self.end_headers()

        with open(full, "rb") as f:
            f.seek(start)
            remaining = length
            while remaining > 0:
                chunk = f.read(min(65536, remaining))
                if not chunk:
                    break
                self.wfile.write(chunk)
                remaining -= len(chunk)

    def do_GET(self) -> None:
        if not self._authorized():
            self._send_json({"error": "Unauthorized"}, 401)
            return

        path = urllib.parse.urlparse(self.path).path
        if path == "/health":
            self._send_json(
                {
                    "ok": True,
                    "service": SERVICE_ID,
                    "gpu": _GPU_NAME,
                    "model_loaded": _RUNTIME is not None,
                    "stage": _STAGE,
                }
            )
            return

        if path == "/history":
            self._send_json({"items": load_history()})
            return

        if path.startswith("/tasks/"):
            tid = path[len("/tasks/"):]
            with _TASKS_LOCK:
                t = _TASKS.get(tid)
                if not t:
                    self._send_json({"error": "Task not found"}, 404)
                    return
                self._send_json(
                    {
                        "task_id": tid,
                        "status": t["status"],
                        "stage": t.get("stage"),
                        "result": t.get("result"),
                        "error": t.get("error"),
                    }
                )
            return

        if path.startswith("/files/"):
            fname = os.path.basename(urllib.parse.unquote(path[len("/files/"):]))
            full = OUTPUT_DIR / fname
            if not full.is_file():
                self._send_json({"error": "File not found"}, 404)
                return
            self._serve_file_range(full)
            return

        self._send_json({"error": "Not found"}, 404)

    def do_POST(self) -> None:
        if not self._authorized():
            self._send_json({"error": "Unauthorized"}, 401)
            return

        path = urllib.parse.urlparse(self.path).path
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length) if length > 0 else b"{}"
        try:
            body = json.loads(raw.decode("utf-8"))
        except Exception:
            self._send_json({"error": "Invalid JSON"}, 400)
            return

        if path == "/tasks":
            if not str(body.get("text") or "").strip():
                self._send_json({"error": "text is required"}, 400)
                return
            tid = uuid.uuid4().hex[:12]
            with _TASKS_LOCK:
                _TASKS[tid] = {
                    "status": "queued",
                    "params": body,
                    "created_at": int(time.time() * 1000),
                }
            _QUEUE.put(tid)
            self._send_json({"task_id": tid, "status": "queued"}, 202)
            return

        self._send_json({"error": "Not found"}, 404)


def ensure_cloudflared() -> str:
    existing = shutil.which("cloudflared")
    if existing:
        return existing
    target = "/usr/local/bin/cloudflared"
    if os.path.isfile(target):
        return target
    print("[breeze-tts] downloading cloudflared...", flush=True)
    urllib.request.urlretrieve(
        "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-amd64",
        target,
    )
    os.chmod(target, 0o755)
    return target


def start_tunnel_and_heartbeat() -> None:
    cf_bin = ensure_cloudflared()
    proc = subprocess.Popen(
        [cf_bin, "tunnel", "--no-autoupdate", "--url", f"http://127.0.0.1:{PORT}"],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
    )
    tunnel_url = ""
    pattern = re.compile(r"https://[a-zA-Z0-9-]+\.trycloudflare\.com")
    assert proc.stdout is not None
    for line in proc.stdout:
        m = pattern.search(line)
        if m:
            tunnel_url = m.group(0)
            print(f"[breeze-tts] tunnel ready: {tunnel_url}", flush=True)
            break

    if not tunnel_url:
        raise RuntimeError("Failed to obtain trycloudflare.com URL")

    def heartbeat_loop() -> None:
        while True:
            try:
                payload = json.dumps(
                    {
                        "id": SERVICE_ID,
                        "url": tunnel_url,
                        "meta": {
                            "model": "Breeze-TTS-2",
                            "gpu": _GPU_NAME,
                            "model_loaded": _RUNTIME is not None,
                            "stage": _STAGE,
                        },
                    }
                ).encode("utf-8")
                headers = {"Content-Type": "application/json", "User-Agent": "breeze-tts-tunnel/1.0"}
                if HUB_TOKEN:
                    headers["Authorization"] = f"Bearer {HUB_TOKEN}"
                req = urllib.request.Request(
                    f"{HUB_URL}/api/tunnel", data=payload, headers=headers, method="POST"
                )
                with urllib.request.urlopen(req, timeout=15) as r:
                    r.read()
            except Exception as exc:
                print(f"[breeze-tts] heartbeat error: {exc}", file=sys.stderr, flush=True)
            time.sleep(20)

    threading.Thread(target=heartbeat_loop, daemon=True).start()


def main() -> None:
    threading.Thread(target=worker_loop, daemon=True).start()
    server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    print(f"[breeze-tts] listening on 127.0.0.1:{PORT}", flush=True)

    start_tunnel_and_heartbeat()

    try:
        with _MODEL_LOCK:
            ensure_runtime()
    except Exception as exc:
        print(f"[breeze-tts] preload error: {exc}", file=sys.stderr, flush=True)

    while True:
        time.sleep(60)


if __name__ == "__main__":
    main()
