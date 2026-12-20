"""Shared Colab HTTP + async task queue + Range file streaming + cloudflared tunnel runtime."""

from __future__ import annotations

import atexit
import json
import mimetypes
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import traceback
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

AUDIT_LOG = Path("/tmp/worker_audit.log")


def audit_log(event: str, **fields: Any) -> None:
    try:
        entry = {"ts": datetime.now(timezone.utc).isoformat(), "event": event, **fields}
        with open(AUDIT_LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception:
        pass


class ReusableHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


class ColabService:
    def __init__(
        self,
        service_id: str,
        port: int,
        output_dir: str,
        run_task: Callable[[str, dict[str, Any], Callable[[str, float | None], None]], dict[str, Any]],
        extra_get: Callable[[str], tuple[int, Any] | None] | None = None,
        preload: Callable[[], None] | None = None,
        meta_fn: Callable[[], dict[str, Any]] | None = None,
    ) -> None:
        self.service_id = service_id
        self.port = port
        self.hub_url = os.environ.get("HUB_URL", "https://hybrid-hub.qxq-199212.workers.dev").rstrip("/")
        self.hub_token = os.environ.get("HUB_TOKEN", "").strip()
        self.output_dir = Path(output_dir)
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.history_file = self.output_dir / "history.json"
        self.run_task = run_task
        self.extra_get = extra_get
        self.preload = preload
        self.meta_fn = meta_fn or (lambda: {})
        self.tasks: dict[str, dict[str, Any]] = {}
        self.tasks_lock = threading.Lock()
        self.history_lock = threading.Lock()
        self.queue: queue.Queue[str] = queue.Queue()

    def load_history(self) -> list[dict[str, Any]]:
        try:
            return json.loads(self.history_file.read_text("utf-8")) if self.history_file.is_file() else []
        except Exception:
            return []

    def append_history(self, entry: dict[str, Any]) -> None:
        with self.history_lock:
            items = [entry, *self.load_history()][:50]
            self.history_file.write_text(json.dumps(items, ensure_ascii=False, indent=2), "utf-8")

    def _worker_loop(self) -> None:
        while True:
            tid = self.queue.get()
            with self.tasks_lock:
                task = self.tasks.get(tid)
                if not task:
                    continue
                task["status"], task["stage"] = "running", "Starting"
                params = task["params"]

            def on_prog(stage: str, progress: float | None = None) -> None:
                with self.tasks_lock:
                    t = self.tasks.get(tid)
                    if t:
                        t["stage"] = stage
                        if progress is not None:
                            t["progress"] = progress

            try:
                res = self.run_task(tid, params, on_prog)
                self.append_history(res)
                with self.tasks_lock:
                    task.update(status="completed", stage="Done", progress=1.0, result=res)
            except Exception as exc:
                audit_log("task_failed", service=self.service_id, task_id=tid, error=str(exc), traceback=traceback.format_exc())
                print(f"[{self.service_id}] task {tid} failed: {exc}", file=sys.stderr, flush=True)
                low = str(exc).lower()
                safe_err = (
                    "Out of GPU memory" if "out of memory" in low
                    else str(exc) if isinstance(exc, ValueError) and len(str(exc)) <= 60
                    else "Generation failed"
                )
                with self.tasks_lock:
                    task.update(status="failed", error=safe_err)

    def _make_handler(self):
        svc = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args: Any) -> None:
                print(f"[{svc.service_id}] {fmt % args}", flush=True)

            def _auth(self) -> bool:
                return not svc.hub_token or self.headers.get("X-Hub-Secret", "").strip() == svc.hub_token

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

            def do_GET(self) -> None:
                if not self._auth():
                    return self._json({"error": "Unauthorized"}, 401)
                path = urllib.parse.urlparse(self.path).path
                if path == "/health":
                    return self._json({"ok": True, "service": svc.service_id, **svc.meta_fn()})
                if path == "/history":
                    return self._json({"items": svc.load_history()})
                if path.startswith("/tasks/"):
                    tid = path[7:]
                    with svc.tasks_lock:
                        t = svc.tasks.get(tid)
                        if not t:
                            return self._json({"error": "Task not found"}, 404)
                        return self._json({k: t.get(k) for k in ("status", "stage", "progress", "result", "error")} | {"task_id": tid})
                if path.startswith(("/files/", "/images/")):
                    fname = os.path.basename(urllib.parse.unquote(path.split("/", 2)[2]))
                    full = svc.output_dir / fname
                    return self._serve_file(full) if full.is_file() else self._json({"error": "Not found"}, 404)
                if svc.extra_get:
                    res = svc.extra_get(path)
                    if res is not None:
                        return self._json(res[1], res[0])
                self._json({"error": "Not found"}, 404)

            def do_POST(self) -> None:
                if not self._auth():
                    return self._json({"error": "Unauthorized"}, 401)
                path = urllib.parse.urlparse(self.path).path
                raw = self.rfile.read(int(self.headers.get("Content-Length", "0"))) or b"{}"
                try:
                    body = json.loads(raw.decode("utf-8"))
                except Exception:
                    return self._json({"error": "Invalid JSON"}, 400)
                if path == "/tasks":
                    tid = uuid.uuid4().hex[:12]
                    with svc.tasks_lock:
                        svc.tasks[tid] = {"status": "queued", "stage": "Queued", "progress": 0.0, "params": body}
                    svc.queue.put(tid)
                    return self._json({"task_id": tid, "status": "queued"}, 202)
                self._json({"error": "Not found"}, 404)

        return Handler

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
                [cf_bin, "tunnel", "--no-autoupdate", "--url", f"http://127.0.0.1:{self.port}"],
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
                    print(f"[{self.service_id}] tunnel ready: {url}", flush=True)
                    break
            if not url:
                raise RuntimeError("Failed to obtain trycloudflare.com URL")
            threading.Thread(target=lambda s=proc.stdout: [None for _ in s], daemon=True).start()
            return proc, url

        state: dict[str, Any] = {}
        state["proc"], state["url"] = start_cf()

        def register_once() -> bool:
            body = json.dumps({"id": self.service_id, "url": state["url"], "meta": self.meta_fn()}).encode()
            hdrs = {"Content-Type": "application/json", "User-Agent": "colab-tunnel/2.0"}
            if self.hub_token:
                hdrs["Authorization"] = f"Bearer {self.hub_token}"
            urllib.request.urlopen(
                urllib.request.Request(f"{self.hub_url}/api/tunnel", data=body, headers=hdrs, method="POST"),
                timeout=15,
            ).read()
            return True

        # Register immediately so launch.py gets instant deterministic confirmation
        for _ in range(3):
            try:
                register_once()
                print(f"[{self.service_id}] tunnel registered", flush=True)
                break
            except Exception as exc:
                print(f"[{self.service_id}] initial register retry: {exc}", file=sys.stderr, flush=True)
                time.sleep(2)

        def heartbeat() -> None:
            while True:
                time.sleep(20)
                try:
                    if state["proc"].poll() is not None:
                        print(f"[{self.service_id}] cloudflared exited, restarting...", file=sys.stderr, flush=True)
                        state["proc"], state["url"] = start_cf()
                    register_once()
                except Exception as exc:
                    print(f"[{self.service_id}] heartbeat error: {exc}", file=sys.stderr, flush=True)

        threading.Thread(target=heartbeat, daemon=True).start()

    def serve(self) -> None:
        threading.Thread(target=self._worker_loop, daemon=True).start()
        srv = ReusableHTTPServer(("127.0.0.1", self.port), self._make_handler())
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        print(f"[{self.service_id}] listening on 127.0.0.1:{self.port}", flush=True)
        if os.environ.get("NO_TUNNEL") != "1":
            self._start_tunnel()
        if self.preload:
            try:
                self.preload()
            except Exception as exc:
                print(f"[{self.service_id}] preload error: {exc}", file=sys.stderr, flush=True)
        while True:
            time.sleep(60)
