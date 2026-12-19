#!/usr/bin/env python3
"""Mac worker for Z-Image-Turbo on Google Colab L4 + Google Drive LoRA.

Zero external Python dependencies (stdlib + openssl + sips + zimage_cli.py).
Connects outbound to Cloudflare Hybrid Hub (no port forwarding or tunnel needed).

Usage:
    HTTPS_PROXY=http://127.0.0.1:1082 python3 worker/zimage_worker.py \
      --hub https://hybrid-hub.qxq-199212.workers.dev \
      --token <API_TOKEN>
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import platform
import re
import signal
import subprocess
import sys
import tempfile
import time
import traceback
import urllib.parse
import urllib.request
from typing import Any

ZIMAGE_CLI = os.path.expanduser(
    "~/.gemini/config/plugins/colab/skills/colab-image-gen/scripts/zimage_cli.py"
)
COLAB_UP_PY = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "colab", "up.py"
)
COLAB_UP_TTS_PY = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "colab", "up_tts.py"
)
GDRIVE_SA_PATH = os.path.expanduser("~/.config/colab-cli/gdrive-sa.json")
OUTPUT_DIR = os.path.abspath("outputs")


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

    # Map folder_id -> trigger_word from sibling config.yaml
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


def run_zimage_cli(args: list[str], timeout: int = 900) -> tuple[int, str]:
    cmd = ["python3", ZIMAGE_CLI, *args]
    proc = subprocess.run(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        timeout=timeout,
    )
    return proc.returncode, proc.stdout or ""


def prepare_upload_image(png_path: str) -> tuple[bytes, str, str]:
    with open(png_path, "rb") as f:
        raw = f.read()
    # Stay safely under Cloudflare D1 1MB fallback limit when R2 is not bound
    if len(raw) <= 900_000:
        return raw, os.path.basename(png_path), "image/png"

    jpg_path = os.path.splitext(png_path)[0] + ".jpg"
    try:
        subprocess.check_call(
            ["sips", "-s", "format", "jpeg", "-s", "formatOptions", "90", png_path, "--out", jpg_path],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        with open(jpg_path, "rb") as f:
            jpg_bytes = f.read()
        os.remove(jpg_path)
        return jpg_bytes, os.path.basename(jpg_path), "image/jpeg"
    except Exception:
        return raw, os.path.basename(png_path), "image/png"


class HubClient:
    def __init__(self, base_url: str, token: str = "") -> None:
        self.base_url = base_url.rstrip("/")
        self.token = token

    def _headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        headers = {"User-Agent": "zimage-mac-worker/1.0"}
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


def run_with_progress(
    cmd: list[str], client: HubClient, job_id: str, timeout: int = 1200
) -> tuple[int, str]:
    proc = subprocess.Popen(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1
    )
    lines: list[str] = []
    assert proc.stdout is not None
    for line in proc.stdout:
        lines.append(line)
        s = line.strip()
        if "[stage]" in s:
            stage = s.split("[stage]", 1)[1].strip()[:60]
            try:
                client.request_json("POST", f"/api/jobs/{job_id}/progress", {"stage": stage})
            except Exception:
                pass
    proc.wait(timeout=timeout)
    return proc.returncode, "".join(lines)


def handle_job(
    job_id: str, job_type: str, payload: dict[str, Any], client: HubClient
) -> dict[str, Any]:
    session = str(payload.get("session") or "zimage")
    gpu = str(payload.get("gpu") or "L4")

    if job_type == "zimage_loras":
        loras = scan_gdrive_loras()
        return {"loras": loras, "count": len(loras)}

    if job_type == "zimage_init":
        cmd = [
            "python3",
            COLAB_UP_PY,
            "-s", session,
            "--gpu", gpu,
            "--hub", client.base_url,
            "--token", client.token,
        ]
        code, out = run_with_progress(cmd, client, job_id, timeout=900)
        if code != 0:
            raise RuntimeError(out[-1500:])
        return {"session": session, "gpu": gpu, "ready": True, "log": out[-800:]}

    if job_type == "zimage_status":
        code, out = run_zimage_cli(["status", "-s", session], timeout=60)
        return {"session": session, "active": code == 0, "output": out.strip()[-800:]}

    if job_type == "zimage_stop":
        code, out = run_zimage_cli(["stop", "-s", session], timeout=60)
        try:
            client.request_json("DELETE", "/api/tunnel?id=colab")
        except Exception:
            pass
        if code != 0:
            raise RuntimeError(out[-800:])
        return {"session": session, "stopped": True, "output": out.strip()[-400:]}

    if job_type == "tts_init":
        tts_session = str(payload.get("session") or "breeze-tts")
        tts_gpu = str(payload.get("gpu") or "T4")
        cmd = [
            "python3",
            COLAB_UP_TTS_PY,
            "-s", tts_session,
            "--gpu", tts_gpu,
            "--hub", client.base_url,
            "--token", client.token,
        ]
        code, out = run_with_progress(cmd, client, job_id, timeout=1200)
        if code != 0:
            raise RuntimeError(out[-1500:])
        return {"session": tts_session, "gpu": tts_gpu, "ready": True, "log": out[-800:]}

    if job_type == "tts_stop":
        tts_session = str(payload.get("session") or "breeze-tts")
        proc = subprocess.run(["colab", "stop", "-s", tts_session], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=60)
        try:
            client.request_json("DELETE", "/api/tunnel?id=tts")
        except Exception:
            pass
        if proc.returncode != 0:
            raise RuntimeError((proc.stdout or "")[-800:])
        return {"session": tts_session, "stopped": True}

    if job_type == "zimage_generate":
        prompt = str(payload.get("prompt") or "").strip()
        if not prompt:
            raise ValueError("prompt is required")

        width = int(payload.get("width") or 1024)
        height = int(payload.get("height") or 1024)
        steps = int(payload.get("steps") or 9)
        seed = payload.get("seed")
        lora_uri = str(payload.get("lora") or "").strip()
        lora_scale = float(payload.get("lora_scale") if payload.get("lora_scale") is not None else 0.8)

        os.makedirs(OUTPUT_DIR, exist_ok=True)
        out_path = os.path.join(OUTPUT_DIR, f"zimage_{int(time.time())}.png")

        cmd_args = [
            "generate",
            "-s", session,
            "--gpu", gpu,
            "--prompt", prompt,
            "--width", str(width),
            "--height", str(height),
            "--steps", str(steps),
            "--output", out_path,
        ]
        if seed is not None and str(seed).strip() != "":
            cmd_args.extend(["--seed", str(int(seed))])
        if lora_uri:
            cmd_args.extend(["--lora", lora_uri, "--lora-scale", str(lora_scale)])
            if lora_uri.startswith("gdrive://"):
                cmd_args.extend(["--gdrive-token", mint_gdrive_token()])

        code, out = run_zimage_cli(cmd_args, timeout=900)
        if code != 0 or not os.path.isfile(out_path):
            raise RuntimeError(out[-1500:] or "zimage_cli failed without output")

        meta: dict[str, Any] = {}
        for line in out.splitlines():
            if "ZIMAGE_RESULT:" in line:
                try:
                    meta = json.loads(line.split("ZIMAGE_RESULT:", 1)[1].strip())
                except Exception:
                    pass

        img_bytes, upload_name, content_type = prepare_upload_image(out_path)
        artifact_key = client.upload_file(upload_name, img_bytes, content_type)
        return {
            "artifact_key": artifact_key,
            "prompt": prompt,
            "width": width,
            "height": height,
            "steps": steps,
            "seed": meta.get("seed"),
            "lora": lora_uri or None,
            "lora_scale": lora_scale if lora_uri else None,
            "gpu_elapsed_s": meta.get("elapsed_s"),
        }

    raise ValueError(f"Unsupported task type: {job_type}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Mac Z-Image Colab Worker")
    parser.add_argument(
        "--hub",
        default=os.environ.get("HUB_URL", "https://hybrid-hub.qxq-199212.workers.dev"),
    )
    parser.add_argument("--token", default=os.environ.get("HUB_TOKEN", ""))
    parser.add_argument("--poll-interval", type=float, default=1.5)
    parser.add_argument("--heartbeat-interval", type=float, default=10.0)
    args = parser.parse_args()

    node_id = "mac-zimage"
    capabilities = ["mac", "zimage"]
    client = HubClient(args.hub, args.token)

    running = True

    def _stop(_sig: int, _frame: Any) -> None:
        nonlocal running
        running = False
        print("\n[zimage-worker] shutting down...", flush=True)

    signal.signal(signal.SIGINT, _stop)
    signal.signal(signal.SIGTERM, _stop)

    print(
        f"[zimage-worker] starting id={node_id} caps={capabilities} hub={args.hub}",
        flush=True,
    )

    last_hb = 0.0
    while running:
        now = time.monotonic()
        if now - last_hb >= args.heartbeat_interval:
            try:
                client.request_json(
                    "POST",
                    "/api/nodes/heartbeat",
                    {
                        "id": node_id,
                        "name": "Mac Controller",
                        "kind": "mac",
                        "capabilities": capabilities,
                        "meta": {
                            "os": platform.system(),
                            "arch": platform.machine(),
                            "gpu_target": "Colab L4",
                            "gdrive_sa": os.path.isfile(GDRIVE_SA_PATH),
                        },
                    },
                )
                last_hb = now
            except Exception as exc:
                print(f"[zimage-worker] heartbeat failed: {exc}", file=sys.stderr, flush=True)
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
            print(f"[zimage-worker] poll failed: {exc}", file=sys.stderr, flush=True)
            time.sleep(args.poll_interval)
            continue

        if not job:
            time.sleep(args.poll_interval)
            continue

        job_id = job["id"]
        job_type = job["type"]
        payload = job.get("payload") or {}
        print(f"[zimage-worker] claimed job={job_id} type={job_type}", flush=True)

        t0 = time.perf_counter()
        try:
            result = handle_job(job_id, job_type, payload, client)
            duration_ms = round((time.perf_counter() - t0) * 1000, 1)
            client.request_json(
                "POST",
                f"/api/jobs/{job_id}/complete",
                {
                    "worker_id": node_id,
                    "status": "completed",
                    "result": {**result, "_duration_ms": duration_ms},
                    "artifact_key": result.get("artifact_key"),
                },
            )
            print(f"[zimage-worker] completed job={job_id} in {duration_ms}ms", flush=True)
        except Exception as exc:
            tb = traceback.format_exc(limit=3)
            print(f"[zimage-worker] failed job={job_id}: {exc}", file=sys.stderr, flush=True)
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
                print(f"[zimage-worker] failed to report error: {report_exc}", file=sys.stderr, flush=True)


if __name__ == "__main__":
    main()
