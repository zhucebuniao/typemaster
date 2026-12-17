#!/usr/bin/env python3
"""Universal outbound-polling worker for Mac and Google Colab.

Zero external dependencies (Python 3 stdlib only). Works identically on:
  - Local Mac:   python3 worker/worker.py --hub http://127.0.0.1:8787
  - Google Colab: python3 worker.py --hub https://<your-hub>.workers.dev --token <TOKEN>
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import signal
import socket
import sys
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from handlers import REGISTRY, WorkerContext, detect_hardware


def detect_defaults() -> tuple[str, list[str], str]:
    hw = detect_hardware()
    is_colab = bool(os.environ.get("COLAB_RELEASE_TAG") or os.path.exists("/content"))
    is_mac = platform.system() == "Darwin"

    if is_colab:
        kind = "colab"
        caps = ["colab", "python"]
        if hw.get("gpu"):
            caps.append("gpu")
        name = f"colab-{socket.gethostname()[:8]}"
    elif is_mac:
        kind = "mac"
        caps = ["mac", "local", "python"]
        name = socket.gethostname().replace(".local", "")
    else:
        kind = "linux"
        caps = ["linux", "python"]
        if hw.get("gpu"):
            caps.append("gpu")
        name = socket.gethostname()

    return kind, caps, name


class HubClient:
    def __init__(self, base_url: str, token: str = "") -> None:
        self.base_url = base_url.rstrip("/")
        self.token = token

    def _headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        headers = {"User-Agent": "hybrid-cloud-worker/1.0"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        if extra:
            headers.update(extra)
        return headers

    def request_json(
        self, method: str, path: str, body: dict[str, Any] | None = None
    ) -> Any:
        url = f"{self.base_url}{path}"
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = self._headers({"Content-Type": "application/json"} if data else None)
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read()
            return json.loads(raw.decode("utf-8")) if raw else {}

    def download_file(self, key: str) -> tuple[bytes, str]:
        encoded = urllib.parse.quote(key, safe="/")
        url = f"{self.base_url}/api/files/{encoded}"
        req = urllib.request.Request(url, headers=self._headers(), method="GET")
        with urllib.request.urlopen(req, timeout=60) as resp:
            return resp.read(), resp.headers.get("Content-Type", "application/octet-stream")

    def upload_file(self, filename: str, data: bytes, content_type: str) -> str:
        encoded = urllib.parse.quote(filename)
        url = f"{self.base_url}/api/files?filename={encoded}"
        req = urllib.request.Request(
            url,
            data=data,
            headers=self._headers({"Content-Type": content_type}),
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=60) as resp:
            res = json.loads(resp.read().decode("utf-8"))
            return str(res["key"])


def main() -> None:
    default_kind, default_caps, default_name = detect_defaults()

    parser = argparse.ArgumentParser(description="Hybrid Cloud Worker (Mac / Colab)")
    parser.add_argument(
        "--hub",
        default=os.environ.get("HUB_URL", "http://127.0.0.1:8787"),
        help="Cloudflare Hub base URL",
    )
    parser.add_argument(
        "--token",
        default=os.environ.get("HUB_TOKEN", ""),
        help="Bearer API token (if configured on Hub)",
    )
    parser.add_argument("--id", default="", help="Stable node ID (defaults to kind-name)")
    parser.add_argument("--name", default=default_name, help="Display name of this node")
    parser.add_argument("--kind", default=default_kind, help="Node kind (mac|colab|linux)")
    parser.add_argument(
        "--tags",
        default=",".join(default_caps),
        help="Comma-separated capabilities (e.g. colab,gpu)",
    )
    parser.add_argument("--poll-interval", type=float, default=1.5, help="Poll interval (s)")
    parser.add_argument(
        "--heartbeat-interval", type=float, default=10.0, help="Heartbeat interval (s)"
    )
    args = parser.parse_args()

    capabilities = [t.strip() for t in args.tags.split(",") if t.strip()]
    node_id = args.id or f"{args.kind}-{args.name}".lower().replace(" ", "-")
    hardware = detect_hardware()

    client = HubClient(args.hub, args.token)
    ctx = WorkerContext(
        node_id=node_id,
        node_name=args.name,
        kind=args.kind,
        capabilities=capabilities,
        download_file=client.download_file,
        upload_file=client.upload_file,
    )

    running = True

    def _stop(_sig: int, _frame: Any) -> None:
        nonlocal running
        running = False
        print("\n[worker] shutting down...", flush=True)

    signal.signal(signal.SIGINT, _stop)
    signal.signal(signal.SIGTERM, _stop)

    print(
        f"[worker] starting id={node_id} kind={args.kind} caps={capabilities} "
        f"handlers={sorted(REGISTRY.keys())} hub={args.hub}",
        flush=True,
    )

    last_heartbeat = 0.0

    while running:
        now = time.monotonic()
        if now - last_heartbeat >= args.heartbeat_interval:
            try:
                client.request_json(
                    "POST",
                    "/api/nodes/heartbeat",
                    {
                        "id": node_id,
                        "name": args.name,
                        "kind": args.kind,
                        "capabilities": capabilities,
                        "meta": {**hardware, "handlers": sorted(REGISTRY.keys())},
                    },
                )
                last_heartbeat = now
            except Exception as exc:
                print(f"[worker] heartbeat failed: {exc}", file=sys.stderr, flush=True)
                time.sleep(args.poll_interval)
                continue

        try:
            claim = client.request_json(
                "POST",
                "/api/jobs/claim",
                {"worker_id": node_id, "capabilities": capabilities},
            )
            job = claim.get("job")
        except Exception as exc:
            print(f"[worker] poll failed: {exc}", file=sys.stderr, flush=True)
            time.sleep(args.poll_interval)
            continue

        if not job:
            time.sleep(args.poll_interval)
            continue

        job_id = job["id"]
        job_type = job["type"]
        payload = job.get("payload") or {}
        print(f"[worker] claimed job={job_id} type={job_type}", flush=True)

        fn = REGISTRY.get(job_type)
        if not fn:
            client.request_json(
                "POST",
                f"/api/jobs/{job_id}/complete",
                {
                    "worker_id": node_id,
                    "status": "failed",
                    "error": f"Unknown handler '{job_type}'. Available: {sorted(REGISTRY.keys())}",
                },
            )
            continue

        t0 = time.perf_counter()
        try:
            result = fn(payload, ctx)
            duration_ms = round((time.perf_counter() - t0) * 1000, 1)
            artifact_key = result.get("artifact_key") if isinstance(result, dict) else None
            client.request_json(
                "POST",
                f"/api/jobs/{job_id}/complete",
                {
                    "worker_id": node_id,
                    "status": "completed",
                    "result": {**result, "_duration_ms": duration_ms},
                    "artifact_key": artifact_key,
                },
            )
            print(f"[worker] completed job={job_id} in {duration_ms}ms", flush=True)
        except Exception as exc:
            tb = traceback.format_exc(limit=3)
            print(f"[worker] failed job={job_id}: {exc}", file=sys.stderr, flush=True)
            try:
                client.request_json(
                    "POST",
                    f"/api/jobs/{job_id}/complete",
                    {
                        "worker_id": node_id,
                        "status": "failed",
                        "error": f"{exc}\n{tb}",
                    },
                )
            except Exception as report_exc:
                print(f"[worker] failed to report error: {report_exc}", file=sys.stderr, flush=True)


if __name__ == "__main__":
    main()
