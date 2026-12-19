#!/usr/bin/env python3
"""Colab L4 Z-Image-Turbo HTTP server + cloudflared Quick Tunnel + Hub registration.

Runs inside Google Colab L4:
  - Hosts /health, /loras, /generate, /history, /images/<name> on 127.0.0.1:7860
  - Validates X-Hub-Secret against HUB_TOKEN
  - Starts cloudflared tunnel and registers the HTTPS URL to Cloudflare Hybrid Hub
  - Loads Tongyi-MAI/Z-Image-Turbo once in VRAM and hot-swaps Google Drive LoRAs
"""

from __future__ import annotations

import base64
import gc
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable

HUB_URL = os.environ.get("HUB_URL", "https://hybrid-hub.qxq-199212.workers.dev").rstrip("/")
HUB_TOKEN = os.environ.get("HUB_TOKEN", "").strip()
PORT = int(os.environ.get("PORT", "7860"))
GDRIVE_SA_PATH = os.environ.get("GDRIVE_SA_PATH", "/tmp/gdrive-sa.json")
OUTPUT_DIR = "/content/outputs"
LORA_CACHE_DIR = "/tmp/lora_cache"
HISTORY_FILE = os.path.join(OUTPUT_DIR, "history.json")

os.makedirs(OUTPUT_DIR, exist_ok=True)
os.makedirs(LORA_CACHE_DIR, exist_ok=True)

_PIPE = None
_CURRENT_LORA = None
_GPU_NAME = "unknown"
_STAGE = "Starting"
_MODEL_LOCK = threading.Lock()
_HISTORY_LOCK = threading.Lock()
_TASKS_LOCK = threading.Lock()
_TASKS: dict[str, dict[str, Any]] = {}
_QUEUE: queue.Queue[str] = queue.Queue()


def mint_gdrive_token(sa_path: str = GDRIVE_SA_PATH) -> str:
    if not os.path.isfile(sa_path):
        raise FileNotFoundError(f"Service account JSON not found: {sa_path}")
    with open(sa_path, "r", encoding="utf-8") as f:
        sa = json.load(f)

    now = int(time.time())
    b64 = lambda b: base64.urlsafe_b64encode(b).rstrip(b"=").decode("ascii")
    header = b64(json.dumps({"alg": "RS256", "typ": "JWT"}).encode("utf-8"))
    claim = b64(
        json.dumps(
            {
                "iss": sa["client_email"],
                "scope": "https://www.googleapis.com/auth/drive.readonly",
                "aud": sa["token_uri"],
                "iat": now,
                "exp": now + 3600,
            }
        ).encode("utf-8")
    )
    signing_input = f"{header}.{claim}".encode("utf-8")

    with tempfile.NamedTemporaryFile("w", delete=False) as kf:
        kf.write(sa["private_key"])
        key_path = kf.name
    try:
        os.chmod(key_path, 0o600)
        sig = subprocess.check_output(
            ["openssl", "dgst", "-sha256", "-sign", key_path],
            input=signing_input,
        )
    finally:
        if os.path.exists(key_path):
            os.remove(key_path)

    jwt = f"{header}.{claim}.{b64(sig)}"
    data = urllib.parse.urlencode(
        {
            "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
            "assertion": jwt,
        }
    ).encode("utf-8")
    req = urllib.request.Request(sa["token_uri"], data=data, method="POST")
    with urllib.request.urlopen(req, timeout=20) as resp:
        return str(json.loads(resp.read().decode("utf-8"))["access_token"])


def scan_gdrive_loras() -> list[dict[str, Any]]:
    if not os.path.isfile(GDRIVE_SA_PATH):
        return []
    token = mint_gdrive_token()
    q = urllib.parse.quote(
        "trashed = false and (name contains '.safetensors' or name = 'config.yaml')"
    )
    url = (
        f"https://www.googleapis.com/drive/v3/files?q={q}"
        "&fields=files(id,name,parents,size)&pageSize=100"
        "&supportsAllDrives=true&includeItemsFromAllDrives=true"
    )
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        files = json.loads(resp.read().decode("utf-8")).get("files", [])

    folder_triggers: dict[str, str] = {}
    for f in files:
        if f.get("name") == "config.yaml":
            dl_url = f"https://www.googleapis.com/drive/v3/files/{f['id']}?alt=media&supportsAllDrives=true"
            try:
                dl_req = urllib.request.Request(
                    dl_url, headers={"Authorization": f"Bearer {token}"}
                )
                with urllib.request.urlopen(dl_req, timeout=15) as r:
                    text = r.read().decode("utf-8", errors="replace")
                m = re.search(r"trigger_word\s*:\s*['\"]?([^'\"\r\n#]+)", text)
                if m:
                    tw = m.group(1).strip()
                    for parent in f.get("parents") or []:
                        folder_triggers[parent] = tw
            except Exception:
                pass

    loras: list[dict[str, Any]] = []
    for f in files:
        name = str(f.get("name", ""))
        if not name.endswith(".safetensors"):
            continue
        parents = f.get("parents") or []
        trigger = next((folder_triggers[p] for p in parents if p in folder_triggers), "")
        size_bytes = int(f.get("size") or 0)
        loras.append(
            {
                "id": f["id"],
                "name": name,
                "size_mb": round(size_bytes / (1024 * 1024), 1) if size_bytes else None,
                "trigger_word": trigger,
                "gdrive_uri": f"gdrive://{f['id']}/{name}",
            }
        )
    loras.sort(key=lambda x: x["name"])
    return loras


def ensure_lora_local(
    lora_uri: str, on_progress: Callable[[str, float | None], None] | None = None
) -> str:
    if not lora_uri.startswith("gdrive://"):
        return lora_uri
    file_id, _, fname = lora_uri[9:].partition("/")
    safe_name = os.path.basename(fname) or f"{file_id}.safetensors"
    cached = os.path.join(LORA_CACHE_DIR, f"{file_id}_{safe_name}")
    if os.path.isfile(cached):
        return cached
    if on_progress:
        on_progress("Downloading LoRA", 0.05)
    token = mint_gdrive_token()
    url = f"https://www.googleapis.com/drive/v3/files/{file_id}?alt=media&supportsAllDrives=true"
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
    tmp = f"{cached}.part.{os.getpid()}"
    print(f"[colab-server] downloading Drive LoRA {safe_name}...", flush=True)
    try:
        with urllib.request.urlopen(req, timeout=300) as r, open(tmp, "wb") as f:
            total = int(r.headers.get("Content-Length") or 0)
            done = 0
            while True:
                chunk = r.read(1024 * 1024)
                if not chunk:
                    break
                f.write(chunk)
                done += len(chunk)
                if on_progress:
                    if total > 0:
                        pct = min(100, int(done * 100 / total))
                        on_progress(
                            f"LoRA {pct}% ({done // (1024*1024)}/{max(1, total // (1024*1024))} MB)",
                            round(0.05 + 0.30 * (done / total), 2),
                        )
                    else:
                        on_progress(f"LoRA {done // (1024*1024)} MB", None)
        os.replace(tmp, cached)
    except Exception:
        if os.path.exists(tmp):
            os.remove(tmp)
        raise
    return cached


def ensure_pipeline():
    global _PIPE, _GPU_NAME, _STAGE
    if _PIPE is not None:
        return _PIPE

    _STAGE = "Loading Z-Image-Turbo"
    import torch
    from diffusers import ZImagePipeline

    if torch.cuda.is_available():
        _GPU_NAME = torch.cuda.get_device_name(0)
        vram_gib = torch.cuda.get_device_properties(0).total_memory / (1024**3)
    else:
        _GPU_NAME = "CPU"
        vram_gib = 0.0

    print(f"[colab-server] loading Tongyi-MAI/Z-Image-Turbo on {_GPU_NAME} ({vram_gib:.1f} GiB)...", flush=True)
    pipe = ZImagePipeline.from_pretrained("Tongyi-MAI/Z-Image-Turbo", torch_dtype=torch.bfloat16)
    _STAGE = "Moving model to GPU"
    if vram_gib >= 22:
        pipe.to("cuda")
    elif torch.cuda.is_available():
        pipe.enable_model_cpu_offload()
    pipe.vae.enable_tiling()
    _PIPE = pipe
    _STAGE = "Ready"
    print("[colab-server] Z-Image-Turbo ready.", flush=True)
    return _PIPE


def load_history() -> list[dict[str, Any]]:
    if not os.path.isfile(HISTORY_FILE):
        return []
    try:
        with open(HISTORY_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return []


def append_history(entry: dict[str, Any]) -> None:
    with _HISTORY_LOCK:
        items = load_history()
        items.insert(0, entry)
        items = items[:50]
        with open(HISTORY_FILE, "w", encoding="utf-8") as f:
            json.dump(items, f, ensure_ascii=False, indent=2)


def run_generate(
    body: dict[str, Any], on_progress: Callable[[str, float | None], None] | None = None
) -> dict[str, Any]:
    global _CURRENT_LORA
    import torch

    def report(stage: str, progress: float | None = None) -> None:
        if on_progress:
            on_progress(stage, progress)

    prompt = str(body.get("prompt") or "").strip()
    if not prompt:
        raise ValueError("prompt is required")
    width = int(body.get("width") or 1024)
    height = int(body.get("height") or 1024)
    steps = int(body.get("steps") or 9)
    seed_raw = body.get("seed")
    seed = int(seed_raw) if seed_raw is not None and str(seed_raw).strip() != "" else int(time.time() * 1000) % (2**31 - 1)
    lora_uri = str(body.get("lora") or "").strip()
    lora_scale = float(body.get("lora_scale") if body.get("lora_scale") is not None else 0.8)

    with _MODEL_LOCK:
        if _PIPE is None:
            report("Loading model", 0.05)
        pipe = ensure_pipeline()
        t0 = time.perf_counter()

        if lora_uri and lora_scale > 0.0:
            local_lora = ensure_lora_local(lora_uri, on_progress=on_progress)
            if _CURRENT_LORA != local_lora:
                report("Applying LoRA", 0.38)
                if _CURRENT_LORA is not None:
                    try:
                        pipe.unload_lora_weights()
                    except Exception:
                        pass
                    gc.collect()
                    if torch.cuda.is_available():
                        torch.cuda.empty_cache()
                if os.path.isfile(local_lora):
                    pipe.load_lora_weights(
                        os.path.dirname(local_lora),
                        weight_name=os.path.basename(local_lora),
                        adapter_name="default",
                    )
                else:
                    pipe.load_lora_weights(local_lora, adapter_name="default")
                _CURRENT_LORA = local_lora
            pipe.set_adapters(["default"], adapter_weights=[lora_scale])
        elif _CURRENT_LORA is not None:
            try:
                pipe.unload_lora_weights()
            except Exception:
                pass
            _CURRENT_LORA = None

        gen_device = "cuda" if torch.cuda.is_available() else "cpu"
        generator = torch.Generator(gen_device).manual_seed(seed)
        report(f"Step 0/{steps}", 0.42)

        def step_cb(_pipe: Any, step_idx: int, _ts: Any, cb_kwargs: dict[str, Any]) -> dict[str, Any]:
            done = step_idx + 1
            pct = 0.42 + 0.54 * (done / max(1, steps))
            report(f"Step {done}/{steps}", round(min(0.96, pct), 2))
            return cb_kwargs

        kwargs: dict[str, Any] = {
            "prompt": prompt,
            "height": height,
            "width": width,
            "num_inference_steps": steps,
            "guidance_scale": 0.0,
            "generator": generator,
        }
        try:
            image = pipe(**kwargs, callback_on_step_end=step_cb).images[0]
        except TypeError:
            image = pipe(**kwargs).images[0]

        report("Saving PNG", 0.98)
        elapsed_s = round(time.perf_counter() - t0, 2)
        filename = f"zimage_{int(time.time() * 1000)}.png"
        out_path = os.path.join(OUTPUT_DIR, filename)
        image.save(out_path)

    entry = {
        "id": filename[:-4],
        "filename": filename,
        "image_path": f"/api/colab/images/{filename}",
        "prompt": prompt,
        "width": width,
        "height": height,
        "steps": steps,
        "seed": seed,
        "lora": lora_uri or None,
        "lora_scale": lora_scale if lora_uri else None,
        "gpu_elapsed_s": elapsed_s,
        "created_at": int(time.time() * 1000),
    }
    append_history(entry)
    return entry


def worker_loop() -> None:
    while True:
        tid = _QUEUE.get()
        with _TASKS_LOCK:
            task = _TASKS.get(tid)
            if not task:
                continue
            task["status"] = "running"
            task["stage"] = "Starting"
            params = task["params"]

        def on_prog(stage: str, progress: float | None) -> None:
            with _TASKS_LOCK:
                t = _TASKS.get(tid)
                if t:
                    t["stage"] = stage
                    if progress is not None:
                        t["progress"] = progress

        try:
            result = run_generate(params, on_progress=on_prog)
            with _TASKS_LOCK:
                task["status"] = "completed"
                task["stage"] = "Done"
                task["progress"] = 1.0
                task["result"] = result
        except Exception as exc:
            print(f"[colab-server] task {tid} failed: {exc}", file=sys.stderr, flush=True)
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

    def do_GET(self) -> None:
        if not self._authorized():
            self._send_json({"error": "Unauthorized"}, 401)
            return

        path = urllib.parse.urlparse(self.path).path
        if path == "/health":
            self._send_json(
                {
                    "ok": True,
                    "gpu": _GPU_NAME,
                    "model_loaded": _PIPE is not None,
                    "stage": _STAGE,
                    "current_lora": os.path.basename(_CURRENT_LORA) if _CURRENT_LORA else None,
                }
            )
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
                        "progress": t.get("progress"),
                        "result": t.get("result"),
                        "error": t.get("error"),
                    }
                )
            return

        if path == "/loras":
            try:
                loras = scan_gdrive_loras()
                self._send_json({"loras": loras, "count": len(loras)})
            except Exception as exc:
                self._send_json({"error": str(exc)}, 500)
            return

        if path == "/history":
            self._send_json({"items": load_history()})
            return

        if path.startswith("/images/"):
            fname = os.path.basename(urllib.parse.unquote(path[len("/images/"):]))
            full = os.path.join(OUTPUT_DIR, fname)
            if not os.path.isfile(full):
                self._send_json({"error": "Image not found"}, 404)
                return
            with open(full, "rb") as f:
                data = f.read()
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "public, max-age=3600")
            self.end_headers()
            self.wfile.write(data)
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
            if not str(body.get("prompt") or "").strip():
                self._send_json({"error": "prompt is required"}, 400)
                return
            tid = uuid.uuid4().hex[:12]
            with _TASKS_LOCK:
                _TASKS[tid] = {
                    "status": "queued",
                    "stage": "Queued",
                    "progress": 0.0,
                    "params": body,
                }
            _QUEUE.put(tid)
            self._send_json({"task_id": tid, "status": "queued"}, 202)
            return

        if path == "/generate":
            try:
                result = run_generate(body)
                self._send_json(result)
            except Exception as exc:
                self._send_json({"error": str(exc)}, 500)
            return

        self._send_json({"error": "Not found"}, 404)


def ensure_cloudflared() -> str:
    existing = shutil.which("cloudflared")
    if existing:
        return existing
    target = "/usr/local/bin/cloudflared"
    if os.path.isfile(target):
        return target
    print("[colab-server] downloading cloudflared...", flush=True)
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
            print(f"[colab-server] tunnel ready: {tunnel_url}", flush=True)
            break

    if not tunnel_url:
        raise RuntimeError("Failed to obtain trycloudflare.com URL")

    def heartbeat_loop() -> None:
        while True:
            try:
                payload = json.dumps(
                    {
                        "url": tunnel_url,
                        "meta": {
                            "gpu": _GPU_NAME,
                            "model_loaded": _PIPE is not None,
                            "stage": _STAGE,
                        },
                    }
                ).encode("utf-8")
                headers = {"Content-Type": "application/json", "User-Agent": "colab-tunnel/1.0"}
                if HUB_TOKEN:
                    headers["Authorization"] = f"Bearer {HUB_TOKEN}"
                req = urllib.request.Request(
                    f"{HUB_URL}/api/tunnel", data=payload, headers=headers, method="POST"
                )
                with urllib.request.urlopen(req, timeout=15) as r:
                    r.read()
            except Exception as exc:
                print(f"[colab-server] heartbeat error: {exc}", file=sys.stderr, flush=True)
            time.sleep(20)

    t = threading.Thread(target=heartbeat_loop, daemon=True)
    t.start()


def main() -> None:
    threading.Thread(target=worker_loop, daemon=True).start()
    # Start HTTP server first so cloudflared can connect immediately
    server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    print(f"[colab-server] listening on 127.0.0.1:{PORT}", flush=True)

    # Bring up tunnel & register immediately (so UI shows Colab online while model loads)
    start_tunnel_and_heartbeat()

    # Preload Z-Image-Turbo into L4 VRAM
    try:
        with _MODEL_LOCK:
            ensure_pipeline()
    except Exception as exc:
        print(f"[colab-server] preload error: {exc}", file=sys.stderr, flush=True)

    # Keep process alive
    while True:
        time.sleep(60)


if __name__ == "__main__":
    main()
