#!/usr/bin/env python3
"""Lightweight Mac remote power switch for Colab services (Z-Image & Breeze-TTS-2)."""

from __future__ import annotations

import argparse
import json
import os
import platform
import signal
import subprocess
import sys
import threading
import time
import traceback
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT_DIR = Path(__file__).resolve().parent.parent
LAUNCH_PY = str(ROOT_DIR / "colab" / "launch.py")
AUDIT_LOG = ROOT_DIR / "logs" / "mac_switch.log"


def audit_log(event: str, **fields: Any) -> None:
    try:
        AUDIT_LOG.parent.mkdir(parents=True, exist_ok=True)
        entry = {"ts": datetime.now(timezone.utc).isoformat(), "event": event, **fields}
        with open(AUDIT_LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception:
        pass


def classify_error(kind: str, raw: str) -> str:
    low = raw.lower()
    if "timed out" in low or "timeout" in low or "connection was lost" in low or "network" in low:
        return "Colab connection timeout"
    if "quota" in low or "cannot connect to gpu" in low or "no gpu" in low:
        return "GPU quota unavailable"
    if "tunnel" in low:
        return "Tunnel startup failed"
    return "GPU start failed" if kind == "gpu_start" else "GPU stop failed" if kind == "gpu_stop" else "Task failed"


class Hub:
    def __init__(self, base: str, token: str) -> None:
        self.base = base.rstrip("/")
        self.token = token

    def call(self, method: str, path: str, body: dict[str, Any] | None = None, timeout: int = 12) -> Any:
        data = json.dumps(body).encode("utf-8") if body is not None else None
        hdrs = {"User-Agent": "mac-switch/2.0"}
        if self.token:
            hdrs["Authorization"] = f"Bearer {self.token}"
        if data:
            hdrs["Content-Type"] = "application/json"
        req = urllib.request.Request(f"{self.base}{path}", data=data, headers=hdrs, method=method)
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
            return json.loads(raw.decode("utf-8")) if raw else {}


def clean_colab_env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if k.lower() not in ("http_proxy", "https_proxy", "all_proxy")}


def run_stream(cmd: list[str], hub: Hub, job_id: str, timeout: int = 1200) -> tuple[int, str]:
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1, env=clean_colab_env())
    out: list[str] = []
    assert proc.stdout is not None
    for line in proc.stdout:
        out.append(line)
        if "[stage]" in line:
            try:
                hub.call("POST", f"/api/jobs/{job_id}/progress", {"stage": line.split("[stage]", 1)[1].strip()[:60]})
            except Exception:
                pass
    proc.wait(timeout=timeout)
    return proc.returncode, "".join(out)


def execute(job_id: str, kind: str, payload: dict[str, Any], hub: Hub) -> dict[str, Any]:
    if kind == "gpu_start":
        gpu = str(payload.get("gpu") or "L4")
        sess = str(payload.get("session") or "gpu")
        model = str(payload.get("model") or "")
        cmd = ["python3", LAUNCH_PY, "-s", sess, "--gpu", gpu, "--hub", hub.base, "--token", hub.token]
        if model:
            cmd += ["--model", model]
        code, log = run_stream(cmd, hub, job_id)
        if code != 0:
            audit_log("job_failed", job_id=job_id, kind=kind, exit_code=code, gpu=gpu, session=sess, log=log[-4000:])
            raise RuntimeError(classify_error(kind, log))
        audit_log("job_completed", job_id=job_id, kind=kind, gpu=gpu, session=sess, model=model or None)
        return {"session": sess, "gpu": gpu, "model": model or None, "ready": True}

    if kind == "gpu_stop":
        sess = str(payload.get("session") or "gpu")
        r = subprocess.run(["colab", "stop", "-s", sess], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=60, env=clean_colab_env())
        try:
            hub.call("DELETE", "/api/tunnel?id=gpu")
        except Exception:
            pass
        audit_log("job_completed", job_id=job_id, kind=kind, session=sess, exit_code=r.returncode, output=(r.stdout or "")[-1000:])
        return {"session": sess, "stopped": True}

    raise ValueError(f"Unsupported job: {kind}")


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--hub", default=os.environ.get("HUB_URL", "https://hybrid-hub.qxq-199212.workers.dev"))
    p.add_argument("--token", default=os.environ.get("HUB_TOKEN", ""))
    args = p.parse_args()

    hub, caps, node_id = Hub(args.hub, args.token), ["mac", "zimage"], "mac-zimage"
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: sys.exit(0))

    print(f"[mac-switch] online id={node_id} hub={args.hub}", flush=True)

    def heartbeat_loop() -> None:
        while True:
            try:
                hub.call("POST", "/api/nodes/heartbeat", {
                    "id": node_id, "name": "Mac Switch", "kind": "mac", "capabilities": caps,
                    "meta": {"os": platform.system(), "arch": platform.machine()},
                }, timeout=10)
            except Exception as exc:
                print(f"[mac-switch] heartbeat failed: {exc}", file=sys.stderr, flush=True)
            time.sleep(10)

    threading.Thread(target=heartbeat_loop, daemon=True).start()

    while True:
        try:
            job = hub.call("POST", "/api/jobs/claim", {"worker_id": node_id, "capabilities": caps}, timeout=10).get("job")
        except Exception as exc:
            print(f"[mac-switch] poll failed: {exc}", file=sys.stderr, flush=True)
            time.sleep(2.5)
            continue

        if not job:
            time.sleep(2.5)
            continue

        jid, jtype = job["id"], job["type"]
        print(f"[mac-switch] claimed {jid} ({jtype})", flush=True)
        try:
            res = execute(jid, jtype, job.get("payload") or {}, hub)
            hub.call("POST", f"/api/jobs/{jid}/complete", {"status": "completed", "result": res})
            print(f"[mac-switch] completed {jid}", flush=True)
        except Exception as exc:
            audit_log("job_exception", job_id=jid, kind=jtype, error=str(exc), traceback=traceback.format_exc())
            print(f"[mac-switch] failed {jid}: {exc}", file=sys.stderr, flush=True)
            safe_msg = str(exc) if len(str(exc)) <= 60 and "\n" not in str(exc) and "Traceback" not in str(exc) else classify_error(jtype, str(exc))
            try:
                hub.call("POST", f"/api/jobs/{jid}/complete", {"status": "failed", "error": safe_msg})
            except Exception:
                pass


if __name__ == "__main__":
    main()
