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
import time
import urllib.request
from typing import Any

LAUNCH_PY = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "colab", "launch.py")


class Hub:
    def __init__(self, base: str, token: str) -> None:
        self.base = base.rstrip("/")
        self.token = token

    def call(self, method: str, path: str, body: dict[str, Any] | None = None) -> Any:
        data = json.dumps(body).encode("utf-8") if body is not None else None
        hdrs = {"User-Agent": "mac-switch/2.0"}
        if self.token:
            hdrs["Authorization"] = f"Bearer {self.token}"
        if data:
            hdrs["Content-Type"] = "application/json"
        req = urllib.request.Request(f"{self.base}{path}", data=data, headers=hdrs, method=method)
        with urllib.request.urlopen(req, timeout=30) as r:
            raw = r.read()
            return json.loads(raw.decode("utf-8")) if raw else {}


def run_stream(cmd: list[str], hub: Hub, job_id: str, timeout: int = 1200) -> tuple[int, str]:
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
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
    if kind in ("zimage_init", "tts_init"):
        svc = "zimage" if kind == "zimage_init" else "tts"
        gpu = str(payload.get("gpu") or "L4")
        sess = str(payload.get("session") or ("zimage" if svc == "zimage" else "breeze-tts"))
        cmd = ["python3", LAUNCH_PY, svc, "-s", sess, "--gpu", gpu, "--hub", hub.base, "--token", hub.token]
        code, log = run_stream(cmd, hub, job_id)
        if code != 0:
            raise RuntimeError(log[-1200:])
        return {"service": svc, "session": sess, "gpu": gpu, "ready": True}

    if kind in ("zimage_stop", "tts_stop"):
        tid = "colab" if kind == "zimage_stop" else "tts"
        sess = str(payload.get("session") or ("zimage" if tid == "colab" else "breeze-tts"))
        subprocess.run(["colab", "stop", "-s", sess], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=60)
        try:
            hub.call("DELETE", f"/api/tunnel?id={tid}")
        except Exception:
            pass
        return {"session": sess, "stopped": True}

    raise ValueError(f"Unsupported job: {kind}")


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--hub", default=os.environ.get("HUB_URL", "https://hybrid-hub.qxq-199212.workers.dev"))
    p.add_argument("--token", default=os.environ.get("HUB_TOKEN", ""))
    args = p.parse_args()

    hub, caps, node_id = Hub(args.hub, args.token), ["mac", "zimage"], "mac-zimage"
    alive = True
    signal.signal(signal.SIGINT, lambda *_: globals().__setitem__("_stop", True))
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: sys.exit(0))

    print(f"[mac-switch] online id={node_id} hub={args.hub}", flush=True)
    last_hb = 0.0

    while alive:
        now = time.monotonic()
        if now - last_hb >= 10:
            try:
                hub.call("POST", "/api/nodes/heartbeat", {
                    "id": node_id, "name": "Mac Switch", "kind": "mac", "capabilities": caps,
                    "meta": {"os": platform.system(), "arch": platform.machine()},
                })
                last_hb = now
            except Exception as exc:
                print(f"[mac-switch] heartbeat failed: {exc}", file=sys.stderr, flush=True)
                time.sleep(2)
                continue

        try:
            job = hub.call("POST", "/api/jobs/claim", {"worker_id": node_id, "capabilities": caps}).get("job")
        except Exception as exc:
            print(f"[mac-switch] poll failed: {exc}", file=sys.stderr, flush=True)
            time.sleep(2)
            continue

        if not job:
            time.sleep(1.5)
            continue

        jid, jtype = job["id"], job["type"]
        print(f"[mac-switch] claimed {jid} ({jtype})", flush=True)
        try:
            res = execute(jid, jtype, job.get("payload") or {}, hub)
            hub.call("POST", f"/api/jobs/{jid}/complete", {"status": "completed", "result": res})
            print(f"[mac-switch] completed {jid}", flush=True)
        except Exception as exc:
            print(f"[mac-switch] failed {jid}: {exc}", file=sys.stderr, flush=True)
            try:
                hub.call("POST", f"/api/jobs/{jid}/complete", {"status": "failed", "error": str(exc)})
            except Exception:
                pass


if __name__ == "__main__":
    main()
