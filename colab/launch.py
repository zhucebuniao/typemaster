#!/usr/bin/env python3
"""Decoupled Colab GPU launcher: provisions a single GPU runtime and boots gateway.py."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GDRIVE_SA = os.path.expanduser("~/.config/colab-cli/gdrive-sa.json")

CF_SETUP = """import os, shutil, urllib.request
if not shutil.which("cloudflared") and not os.path.isfile("/usr/local/bin/cloudflared"):
    print("[stage] Installing tunnel", flush=True)
    urllib.request.urlretrieve("https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-amd64", "/usr/local/bin/cloudflared")
    os.chmod("/usr/local/bin/cloudflared", 0o755)
"""


def run_retry(cmd: list[str], retries: int = 3, timeout: int = 90) -> None:
    last_err: Exception | None = None
    for i in range(1, retries + 1):
        try:
            subprocess.run(cmd, check=True, timeout=timeout)
            return
        except Exception as exc:
            last_err = exc
            if i < retries:
                print(f"[stage] Network retry ({i}/{retries})", flush=True)
                time.sleep(2 * i)
    raise RuntimeError(f"Command failed after {retries} attempts: {last_err}")


def exec_py(session: str, code: str, timeout: int = 120) -> None:
    with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False) as tf:
        tf.write(code)
        path = tf.name
    try:
        run_retry(["colab", "exec", "-s", session, "--timeout", str(timeout), "-f", path], timeout=timeout + 20)
    finally:
        os.path.exists(path) and os.remove(path)


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("-s", "--session", default="gpu")
    p.add_argument("--gpu", default="L4")
    p.add_argument("--model", default="")
    p.add_argument("--hub", default=os.environ.get("HUB_URL", "https://hybrid-hub.qxq-199212.workers.dev"))
    p.add_argument("--token", default=os.environ.get("HUB_TOKEN", ""))
    args = p.parse_args()

    print(f"[stage] Connecting {args.gpu}", flush=True)
    if subprocess.run(["colab", "status", "-s", args.session], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode != 0:
        print(f"[stage] Provisioning {args.gpu}", flush=True)
        run_retry(["colab", "new", "-s", args.session, "--gpu", args.gpu])

    exec_py(args.session, CF_SETUP)

    print("[stage] Uploading runtime", flush=True)
    for fname in ("base.py", "gateway.py", "zimage.py", "breeze_tts.py"):
        run_retry(["colab", "upload", "-s", args.session, os.path.join(ROOT, "colab", fname), f"/content/{fname}"])
    if os.path.isfile(GDRIVE_SA):
        run_retry(["colab", "upload", "-s", args.session, GDRIVE_SA, "/tmp/gdrive-sa.json"])

    print("[stage] Starting tunnel", flush=True)
    exec_py(args.session, f"""import os, subprocess, sys, time
for pat in ("/content/gateway.py", "/content/zimage.py", "/content/breeze_tts.py", "cloudflared"):
    subprocess.call(["pkill", "-9", "-f", pat])
time.sleep(1)
env = os.environ.copy()
env["HUB_URL"] = {json.dumps(args.hub)}
env["HUB_TOKEN"] = {json.dumps(args.token)}
env["AUTO_MODEL"] = {json.dumps(args.model)}
log = open("/tmp/gateway.log", "wb")
proc = subprocess.Popen([sys.executable, "/content/gateway.py"], env=env, stdout=log, stderr=subprocess.STDOUT)
for _ in range(90):
    time.sleep(1)
    txt = open("/tmp/gateway.log", errors="replace").read() if os.path.isfile("/tmp/gateway.log") else ""
    if "tunnel registered" in txt:
        print("[stage] GPU online", flush=True)
        break
    if proc.poll() is not None:
        raise RuntimeError(f"gateway exited ({{proc.returncode}}):\\n" + txt[-800:])
else:
    raise RuntimeError("Timed out waiting for tunnel:\\n" + (open("/tmp/gateway.log", errors="replace").read()[-800:] if os.path.isfile("/tmp/gateway.log") else ""))
""")


if __name__ == "__main__":
    main()
