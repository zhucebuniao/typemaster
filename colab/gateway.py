#!/usr/bin/env python3
"""Decoupled GPU Gateway for Colab: owns the single Cloudflare Tunnel and hot-swaps isolated model workers."""

from __future__ import annotations

import atexit
import json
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
from pathlib import Path
from typing import Any

from base import BaseJSONHandler, ReusableHTTPServer, audit_log

GATEWAY_LOG = Path("/tmp/gateway_audit.log")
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
    "anima": {
        "name": "Anima",
        "script": "/content/anima.py",
        "venv": "/content/venvs/anima",
        "output_dir": "/content/anima_outputs",
        "pip": ["diffusers>=0.41.0", "transformers", "accelerate", "safetensors", "peft", "pillow", "sentencepiece"],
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


def detect_gpu() -> str:
    try:
        out = subprocess.check_output(
            ["nvidia-smi", "--query-gpu=name", "--format=csv,noheader"],
            text=True,
            timeout=5,
        ).strip()
        return out.splitlines()[0].strip() if out else "GPU"
    except Exception:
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

    def set_state(self, state: str, stage: str, *, model: str | None = None, error: str | None = None) -> None:
        with self.lock:
            self.state = state
            self.stage = stage
            self.error = error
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
        p, self.proc = self.proc, None
        if not p or p.poll() is not None:
            return
        p.terminate()
        try:
            p.wait(timeout=4)
        except subprocess.TimeoutExpired:
            p.kill()

    def _ensure_uv(self) -> str:
        uv = shutil.which("uv")
        if uv:
            return uv
        subprocess.check_call([sys.executable, "-m", "pip", "install", "-q", "uv"])
        return shutil.which("uv") or str(Path(sys.executable).parent / "uv")

    def _ensure_env(self, model_id: str) -> str:
        cfg = MODELS[model_id]
        venv = Path(cfg["venv"])
        py = venv / "bin" / "python"
        marker = venv / ".ready"
        if marker.is_file():
            return str(py)

        for pkg in cfg.get("system_uninstall", []):
            subprocess.call([sys.executable, "-m", "pip", "uninstall", "-y", pkg], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        self.set_state("preparing", f"Creating {model_id} env", model=model_id)
        uv = self._ensure_uv()
        if venv.exists():
            shutil.rmtree(venv)
        venv.parent.mkdir(parents=True, exist_ok=True)
        subprocess.check_call([uv, "venv", "--system-site-packages", str(venv)])

        if "repo" in cfg:
            repo_url, repo_dir = cfg["repo"]
            if not os.path.isdir(repo_dir):
                self.set_state("preparing", f"Cloning {cfg['name']}", model=model_id)
                subprocess.check_call(["git", "clone", "--depth", "1", repo_url, repo_dir])
            req = Path(repo_dir) / "requirements.txt"
            if req.is_file():
                self.set_state("preparing", f"Installing {cfg['name']} deps", model=model_id)
                subprocess.check_call([uv, "pip", "install", "--python", str(py), "-r", str(req)])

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
            alive = self.proc and self.proc.poll() is None
            if self.active_model == model_id and (self.state in ("preparing", "loading") or (self.state == "ready" and alive)):
                return
            self._switch_gen += 1
            gen = self._switch_gen

        def run() -> None:
            with self.switch_lock:
                if gen != self._switch_gen:
                    return
                try:
                    cfg = MODELS[model_id]
                    self.set_state("preparing", f"Switching to {cfg['name']}", model=model_id)
                    self.stop_worker()
                    py = self._ensure_env(model_id)
                    if gen != self._switch_gen:
                        return

                    env = os.environ | {"PORT": str(WORKER_PORT), "SERVICE_ID": model_id, "HUB_TOKEN": HUB_TOKEN}
                    log_path = Path(f"/tmp/worker_{model_id}.log")
                    self.set_state("loading", f"Starting {cfg['name']}", model=model_id)
                    with open(log_path, "wb") as logf:
                        proc = subprocess.Popen([py, cfg["script"]], env=env, stdout=logf, stderr=subprocess.STDOUT)
                    self.proc = proc

                    deadline = time.monotonic() + 600
                    hdrs = {"X-Hub-Secret": HUB_TOKEN} if HUB_TOKEN else {}
                    while time.monotonic() < deadline:
                        if gen != self._switch_gen:
                            return
                        if proc.poll() is not None:
                            tail = log_path.read_text("utf-8", errors="replace")[-2000:].strip()
                            audit_log("worker_exited", GATEWAY_LOG, model=model_id, code=proc.returncode, tail=tail)
                            raise RuntimeError(f"Model exited ({proc.returncode})")
                        try:
                            req = urllib.request.Request(f"http://127.0.0.1:{WORKER_PORT}/health", headers=hdrs)
                            with urllib.request.urlopen(req, timeout=3) as r:
                                data = json.loads(r.read().decode("utf-8"))
                            if data.get("model_loaded"):
                                self.set_state("ready", "Ready", model=model_id)
                                return
                            self.set_state("loading", str(data.get("stage") or f"Loading {cfg['name']}"), model=model_id)
                        except OSError:
                            pass
                        time.sleep(1.0)
                    raise RuntimeError("Model load timed out")
                except Exception as exc:
                    audit_log("activate_failed", GATEWAY_LOG, model=model_id, error=str(exc), traceback=traceback.format_exc())
                    if gen == self._switch_gen:
                        self.set_state("error", str(exc), model=model_id, error=str(exc))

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
            pat = re.compile(r"https://[a-zA-Z0-9-]+\.trycloudflare\.com")
            url = ""
            for line in proc.stdout:
                m = pat.search(line)
                if m:
                    url = m.group(0)
                    print(f"[gpu] tunnel ready: {url}", flush=True)
                    break
            if not url:
                raise RuntimeError("Failed to obtain trycloudflare.com URL")
            threading.Thread(target=lambda s=proc.stdout: [None for _ in s], daemon=True).start()
            return proc, url

        self.tunnel_proc, self.tunnel_url = start_cf()
        self.push_heartbeat(force=True)

        def hb_loop() -> None:
            while True:
                time.sleep(15)
                if self.tunnel_proc and self.tunnel_proc.poll() is not None:
                    print("[gpu] cloudflared exited, restarting...", file=sys.stderr, flush=True)
                    self.tunnel_proc, self.tunnel_url = start_cf()
                self.push_heartbeat(force=True)

        threading.Thread(target=hb_loop, daemon=True).start()

    def _make_handler(self):
        gw = self

        class Handler(BaseJSONHandler):
            log_prefix = "gpu"
            hub_token = HUB_TOKEN

            def _proxy_worker(self, method: str, sub_path: str, raw_body: bytes | None = None) -> None:
                qs = urllib.parse.urlparse(self.path).query
                target = f"http://127.0.0.1:{WORKER_PORT}{sub_path}" + (f"?{qs}" if qs else "")
                hdrs = {h: v for h in ("Content-Type", "Range", "Accept") if (v := self.headers.get(h))}
                if HUB_TOKEN:
                    hdrs["X-Hub-Secret"] = HUB_TOKEN
                req = urllib.request.Request(target, data=raw_body, headers=hdrs, method=method)
                try:
                    with urllib.request.urlopen(req, timeout=120) as resp:
                        data = resp.read()
                        self.send_response(resp.status)
                        for h in ("Content-Type", "Content-Range", "Accept-Ranges", "Cache-Control"):
                            if v := resp.headers.get(h):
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
                except OSError as exc:
                    audit_log("proxy_error", GATEWAY_LOG, sub_path=sub_path, error=str(exc))
                    self._json({"error": "Model service unavailable"}, 502)

            def _handle_model_route(self, method: str, model_id: str, sub_path: str, raw_body: bytes | None = None) -> None:
                if model_id not in MODELS:
                    return self._json({"error": f"Unknown model '{model_id}'"}, 404)
                out_dir = Path(MODELS[model_id]["output_dir"])
                if method == "GET" and sub_path == "/history":
                    hf = out_dir / "history.json"
                    items = json.loads(hf.read_text("utf-8")) if hf.is_file() else []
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
                raw = self._read_body()
                if path == "/models/activate":
                    try:
                        body = json.loads(raw.decode("utf-8"))
                    except json.JSONDecodeError:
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
