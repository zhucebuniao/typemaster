#!/usr/bin/env python3
"""Decoupled GPU Gateway for Colab: owns the single Cloudflare Tunnel and hot-swaps isolated model workers."""

from __future__ import annotations

import atexit
import json
import mimetypes
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

AUDIT_LOG = Path("/tmp/gateway_audit.log")


def audit_log(event: str, **fields: Any) -> None:
    try:
        entry = {"ts": datetime.now(timezone.utc).isoformat(), "event": event, **fields}
        with open(AUDIT_LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception:
        pass

HUB_URL = os.environ.get("HUB_URL", "https://hybrid-hub.qxq-199212.workers.dev").rstrip("/")
HUB_TOKEN = os.environ.get("HUB_TOKEN", "").strip()
GATEWAY_PORT = int(os.environ.get("PORT", "7860"))
WORKER_PORT = int(os.environ.get("WORKER_PORT", "7861"))
AUTO_MODEL = os.environ.get("AUTO_MODEL", "").strip()

MODELS: dict[str, dict[str, Any]] = {
    "zimage": {
        "name": "Z-Image",
        "script": "/content/zimage.py",
        "venv": "/content/venvs/zimage",
        "output_dir": "/content/outputs",
        "pip": ["diffusers>=0.41.0", "transformers", "accelerate", "safetensors", "peft", "pillow"],
        "system_uninstall": ["torchao"],
    },
    "tts": {
        "name": "Breeze-TTS-2",
        "script": "/content/breeze_tts.py",
        "venv": "/content/venvs/tts",
        "output_dir": "/content/tts_outputs",
        "repo": ("https://github.com/breezeblue-ai/breeze-tts.git", "/content/breeze-tts"),
        "hf_model": ("BreezeBlue/Breeze-TTS-2", "/content/breeze-tts-2"),
        "pip": ["soundfile"],
        "system_uninstall": ["torchvision"],
    },
}


class ReusableHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


def detect_gpu() -> str:
    try:
        out = subprocess.check_output(
            ["nvidia-smi", "--query-gpu=name", "--format=csv,noheader"],
            text=True,
            timeout=5,
        ).strip()
        if out:
            return out.splitlines()[0].strip()
    except Exception:
        pass
    return "GPU"


class Gateway:
    def __init__(self) -> None:
        self.gpu = detect_gpu()
        self.lock = threading.Lock()
        self.switch_lock = threading.Lock()
        self.active_model: str | None = None
        self.state = "idle"  # idle | preparing | loading | ready | error
        self.stage = "Idle"
        self.error: str | None = None
        self.proc: subprocess.Popen | None = None
        self.tunnel_url = ""
        self.tunnel_proc: subprocess.Popen | None = None
        self._last_hb_push = 0.0
        self._switch_gen = 0
        atexit.register(self.stop_worker)

    def meta(self) -> dict[str, Any]:
        with self.lock:
            return {
                "gpu": self.gpu,
                "active_model": self.active_model,
                "state": self.state,
                "stage": self.stage,
                "error": self.error,
                "model_loaded": self.state == "ready" and self.active_model is not None,
                "models": sorted(MODELS.keys()),
            }

    def set_state(self, state: str, stage: str, *, model: str | None = None, error: str | None = None, keep_model: bool = False) -> None:
        with self.lock:
            self.state = state
            self.stage = stage
            self.error = error
            if not keep_model:
                self.active_model = model
        print(f"[gpu] state={state} model={self.active_model} stage={stage}", flush=True)
        self.push_heartbeat(force=False)

    def push_heartbeat(self, force: bool = True) -> None:
        if not self.tunnel_url:
            return
        now = time.monotonic()
        if not force and now - self._last_hb_push < 1.2:
            return
        self._last_hb_push = now
        try:
            body = json.dumps({"id": "gpu", "url": self.tunnel_url, "meta": self.meta()}).encode()
            hdrs = {"Content-Type": "application/json", "User-Agent": "colab-gateway/1.0"}
            if HUB_TOKEN:
                hdrs["Authorization"] = f"Bearer {HUB_TOKEN}"
            urllib.request.urlopen(
                urllib.request.Request(f"{HUB_URL}/api/tunnel", data=body, headers=hdrs, method="POST"),
                timeout=12,
            ).read()
        except Exception as exc:
            print(f"[gpu] heartbeat push failed: {exc}", file=sys.stderr, flush=True)

    def stop_worker(self) -> None:
        p = self.proc
        self.proc = None
        if p and p.poll() is None:
            try:
                p.terminate()
                p.wait(timeout=4)
            except Exception:
                try:
                    p.kill()
                except Exception:
                    pass
        subprocess.call(["pkill", "-9", "-f", "/content/zimage.py"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        subprocess.call(["pkill", "-9", "-f", "/content/breeze_tts.py"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def _ensure_uv(self) -> str:
        uv = shutil.which("uv")
        if uv:
            return uv
        subprocess.check_call([sys.executable, "-m", "pip", "install", "-q", "uv"])
        uv = shutil.which("uv") or str(Path(sys.executable).parent / "uv")
        if not os.path.isfile(uv):
            raise RuntimeError("Failed to install uv")
        return uv

    def _ensure_env(self, model_id: str) -> str:
        cfg = MODELS[model_id]
        venv = Path(cfg["venv"])
        py = venv / "bin" / "python"
        marker = venv / ".ready"

        if not marker.is_file():
            for pkg in cfg.get("system_uninstall", []):
                subprocess.call([sys.executable, "-m", "pip", "uninstall", "-y", pkg], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

            self.set_state("preparing", f"Creating {model_id} env", model=model_id)
            uv = self._ensure_uv()
            if venv.exists():
                shutil.rmtree(venv, ignore_errors=True)
            venv.parent.mkdir(parents=True, exist_ok=True)
            subprocess.check_call([uv, "venv", "--system-site-packages", str(venv)])
            if not py.is_file():
                raise RuntimeError(f"venv python missing at {py}")

            if "repo" in cfg:
                repo_url, repo_dir = cfg["repo"]
                if not os.path.isdir(repo_dir):
                    self.set_state("preparing", f"Cloning {cfg['name']}", model=model_id)
                    subprocess.check_call(["git", "clone", "--depth", "1", repo_url, repo_dir])
                req = os.path.join(repo_dir, "requirements.txt")
                if os.path.isfile(req):
                    self.set_state("preparing", f"Installing {cfg['name']} deps", model=model_id)
                    subprocess.check_call([uv, "pip", "install", "--python", str(py), "-r", req])

            if cfg.get("pip"):
                self.set_state("preparing", f"Installing {cfg['name']} deps", model=model_id)
                subprocess.check_call([uv, "pip", "install", "--python", str(py), *cfg["pip"]])

            if "hf_model" in cfg:
                repo_id, local_dir = cfg["hf_model"]
                if not os.path.isdir(local_dir) or not os.listdir(local_dir):
                    self.set_state("preparing", f"Downloading {cfg['name']}", model=model_id)
                    subprocess.check_call([
                        str(py), "-c",
                        f"from huggingface_hub import snapshot_download; snapshot_download({repo_id!r}, local_dir={local_dir!r})",
                    ])

            marker.write_text("ok", encoding="utf-8")

        return str(py)

    def activate_async(self, model_id: str) -> None:
        if model_id not in MODELS:
            raise ValueError(f"Unknown model: {model_id}")
        with self.lock:
            if self.active_model == model_id and self.state in ("preparing", "loading", "ready") and (
                self.state != "ready" or (self.proc and self.proc.poll() is None)
            ):
                return
            self._switch_gen += 1
            gen = self._switch_gen

        def run() -> None:
            with self.switch_lock:
                if gen != self._switch_gen:
                    return
                try:
                    self.set_state("preparing", f"Switching to {MODELS[model_id]['name']}", model=model_id)
                    self.stop_worker()
                    time.sleep(0.5)
                    if gen != self._switch_gen:
                        return
                    py = self._ensure_env(model_id)
                    if gen != self._switch_gen:
                        return

                    cfg = MODELS[model_id]
                    env = os.environ.copy()
                    env["NO_TUNNEL"] = "1"
                    env["PORT"] = str(WORKER_PORT)
                    env["SERVICE_ID"] = model_id
                    env["HUB_TOKEN"] = HUB_TOKEN
                    log_path = f"/tmp/worker_{model_id}.log"
                    logf = open(log_path, "wb")
                    self.set_state("loading", f"Starting {cfg['name']}", model=model_id)
                    proc = subprocess.Popen([py, cfg["script"]], env=env, stdout=logf, stderr=subprocess.STDOUT)
                    self.proc = proc

                    t0 = time.monotonic()
                    while time.monotonic() - t0 < 600:
                        if gen != self._switch_gen:
                            return
                        if proc.poll() is not None:
                            tail = Path(log_path).read_text("utf-8", errors="replace")[-2000:].strip()
                            audit_log("worker_exited", model=model_id, code=proc.returncode, tail=tail)
                            raise RuntimeError("Model failed to start")
                        try:
                            req = urllib.request.Request(
                                f"http://127.0.0.1:{WORKER_PORT}/health",
                                headers={"X-Hub-Secret": HUB_TOKEN} if HUB_TOKEN else {},
                            )
                            with urllib.request.urlopen(req, timeout=3) as r:
                                data = json.loads(r.read().decode("utf-8"))
                            stage = str(data.get("stage") or f"Loading {cfg['name']}")
                            if data.get("model_loaded"):
                                self.set_state("ready", "Ready", model=model_id)
                                return
                            self.set_state("loading", stage, model=model_id)
                        except Exception:
                            pass
                        time.sleep(1.0)
                    raise RuntimeError("Model load timed out")
                except Exception as exc:
                    audit_log("activate_failed", model=model_id, error=str(exc), traceback=traceback.format_exc())
                    if gen == self._switch_gen:
                        msg = str(exc) if str(exc) in ("Model failed to start", "Model load timed out") else "Model load failed"
                        self.set_state("error", msg, model=model_id, error=msg)

        threading.Thread(target=run, daemon=True).start()

    def unload(self) -> None:
        with self.lock:
            self._switch_gen += 1
        with self.switch_lock:
            self.stop_worker()
            self.set_state("idle", "Idle", model=None, error=None)

    def _start_tunnel(self) -> None:
        cf_bin = shutil.which("cloudflared") or "/usr/local/bin/cloudflared"
        if not os.path.isfile(cf_bin):
            urllib.request.urlretrieve(
                "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-amd64",
                cf_bin,
            )
            os.chmod(cf_bin, 0o755)

        def start_cf() -> tuple[subprocess.Popen, str]:
            proc = subprocess.Popen(
                [cf_bin, "tunnel", "--no-autoupdate", "--url", f"http://127.0.0.1:{GATEWAY_PORT}"],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
            )
            atexit.register(lambda p=proc: p.poll() is None and p.terminate())
            assert proc.stdout is not None
            url = ""
            pat = re.compile(r"https://[a-zA-Z0-9-]+\.trycloudflare\.com")
            for line in proc.stdout:
                m = pat.search(line)
                if m:
                    url = m.group(0)
                    print(f"[gpu] tunnel ready: {url}", flush=True)
                    break
            if not url:
                raise RuntimeError("Failed to obtain trycloudflare.com URL")
            threading.Thread(target=lambda s=proc.stdout: [None for _ in s], daemon=True).start()
            # Wait for Cloudflare edge routing to propagate before advertising the URL
            hdrs = {"X-Hub-Secret": HUB_TOKEN} if HUB_TOKEN else {}
            for _ in range(15):
                try:
                    with urllib.request.urlopen(urllib.request.Request(f"{url}/health", headers=hdrs), timeout=3) as r:
                        if r.status == 200:
                            break
                except Exception:
                    pass
                time.sleep(1)
            return proc, url

        self.tunnel_proc, self.tunnel_url = start_cf()
        for _ in range(3):
            try:
                self.push_heartbeat(force=True)
                print("[gpu] tunnel registered", flush=True)
                break
            except Exception:
                time.sleep(2)

        def hb_loop() -> None:
            while True:
                time.sleep(15)
                try:
                    if self.tunnel_proc and self.tunnel_proc.poll() is not None:
                        print("[gpu] cloudflared exited, restarting...", file=sys.stderr, flush=True)
                        self.tunnel_proc, self.tunnel_url = start_cf()
                    self.push_heartbeat(force=True)
                except Exception as exc:
                    print(f"[gpu] heartbeat error: {exc}", file=sys.stderr, flush=True)

        threading.Thread(target=hb_loop, daemon=True).start()

    def _make_handler(self):
        gw = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args: Any) -> None:
                print(f"[gpu] {fmt % args}", flush=True)

            def _auth(self) -> bool:
                return not HUB_TOKEN or self.headers.get("X-Hub-Secret", "").strip() == HUB_TOKEN

            def _json(self, data: Any, status: int = 200) -> None:
                raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _serve_file(self, full: Path) -> None:
                size = full.stat().st_size
                ext = full.suffix.lower()
                ctype = {".webp": "image/webp", ".png": "image/png", ".wav": "audio/wav"}.get(ext) or mimetypes.guess_type(full.name)[0] or "application/octet-stream"
                start, end, status = 0, size - 1, 200
                rng = self.headers.get("Range")
                if rng and rng.startswith("bytes="):
                    s_str, _, e_str = rng[6:].split(",")[0].strip().partition("-")
                    if s_str:
                        start, end = int(s_str), int(e_str) if e_str else size - 1
                    elif e_str:
                        start = max(0, size - int(e_str))
                    start, end, status = max(0, min(start, size - 1)), max(start, min(end, size - 1)), 206
                length = end - start + 1
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Length", str(length))
                if status == 206:
                    self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
                self.send_header("Cache-Control", "public, max-age=3600")
                self.end_headers()
                with open(full, "rb") as f:
                    f.seek(start)
                    rem = length
                    while rem > 0:
                        buf = f.read(min(65536, rem))
                        if not buf:
                            break
                        self.wfile.write(buf)
                        rem -= len(buf)

            def _proxy_worker(self, method: str, sub_path: str, raw_body: bytes | None = None) -> None:
                qs = urllib.parse.urlparse(self.path).query
                target = f"http://127.0.0.1:{WORKER_PORT}{sub_path}" + (f"?{qs}" if qs else "")
                hdrs: dict[str, str] = {}
                for h in ("Content-Type", "Range", "Accept"):
                    v = self.headers.get(h)
                    if v:
                        hdrs[h] = v
                if HUB_TOKEN:
                    hdrs["X-Hub-Secret"] = HUB_TOKEN
                req = urllib.request.Request(target, data=raw_body, headers=hdrs, method=method)
                try:
                    with urllib.request.urlopen(req, timeout=120) as resp:
                        data = resp.read()
                        self.send_response(resp.status)
                        for h in ("Content-Type", "Content-Range", "Accept-Ranges", "Cache-Control"):
                            v = resp.headers.get(h)
                            if v:
                                self.send_header(h, v)
                        self.send_header("Content-Length", str(len(data)))
                        self.end_headers()
                        self.wfile.write(data)
                except urllib.error.HTTPError as e:
                    data = e.read()
                    self.send_response(e.code)
                    self.send_header("Content-Type", e.headers.get("Content-Type", "application/json"))
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                except Exception as exc:
                    audit_log("proxy_error", sub_path=sub_path, error=str(exc))
                    self._json({"error": "Model service unavailable"}, 502)

            def _handle_model_route(self, method: str, model_id: str, sub_path: str, raw_body: bytes | None = None) -> None:
                if model_id not in MODELS:
                    return self._json({"error": f"Unknown model '{model_id}'"}, 404)
                out_dir = Path(MODELS[model_id]["output_dir"])
                # Serve history & output files directly from disk even when another model is active
                if method == "GET" and sub_path == "/history":
                    hf = out_dir / "history.json"
                    try:
                        items = json.loads(hf.read_text("utf-8")) if hf.is_file() else []
                    except Exception:
                        items = []
                    return self._json({"items": items})
                if method == "GET" and sub_path.startswith(("/files/", "/images/")):
                    fname = os.path.basename(urllib.parse.unquote(sub_path.split("/", 2)[2]))
                    full = out_dir / fname
                    return self._serve_file(full) if full.is_file() else self._json({"error": "Not found"}, 404)

                with gw.lock:
                    cur, st = gw.active_model, gw.state
                if cur != model_id or st not in ("loading", "ready"):
                    return self._json({"error": f"Model '{model_id}' is not active (current: {cur or 'none'})"}, 409)
                self._proxy_worker(method, sub_path, raw_body)

            def do_GET(self) -> None:
                if not self._auth():
                    return self._json({"error": "Unauthorized"}, 401)
                path = urllib.parse.urlparse(self.path).path
                if path in ("/health", "/status"):
                    return self._json({"ok": True, **gw.meta()})
                m = re.match(r"^/m/([a-zA-Z0-9_-]+)(/.*)?$", path)
                if m:
                    return self._handle_model_route("GET", m.group(1), m.group(2) or "/")
                self._json({"error": "Not found"}, 404)

            def do_POST(self) -> None:
                if not self._auth():
                    return self._json({"error": "Unauthorized"}, 401)
                path = urllib.parse.urlparse(self.path).path
                raw = self.rfile.read(int(self.headers.get("Content-Length", "0"))) or b"{}"
                if path == "/models/activate":
                    try:
                        body = json.loads(raw.decode("utf-8"))
                    except Exception:
                        return self._json({"error": "Invalid JSON"}, 400)
                    model_id = str(body.get("model") or "").strip()
                    if model_id not in MODELS:
                        return self._json({"error": f"Unknown model '{model_id}'"}, 400)
                    gw.activate_async(model_id)
                    return self._json({"ok": True, **gw.meta()}, 202)
                if path == "/models/unload":
                    gw.unload()
                    return self._json({"ok": True, **gw.meta()})
                m = re.match(r"^/m/([a-zA-Z0-9_-]+)(/.*)?$", path)
                if m:
                    return self._handle_model_route("POST", m.group(1), m.group(2) or "/", raw)
                self._json({"error": "Not found"}, 404)

        return Handler

    def serve(self) -> None:
        srv = ReusableHTTPServer(("127.0.0.1", GATEWAY_PORT), self._make_handler())
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        print(f"[gpu] gateway listening on 127.0.0.1:{GATEWAY_PORT} ({self.gpu})", flush=True)
        self._start_tunnel()
        if AUTO_MODEL in MODELS:
            self.activate_async(AUTO_MODEL)
        while True:
            time.sleep(60)


if __name__ == "__main__":
    Gateway().serve()
