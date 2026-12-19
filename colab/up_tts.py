#!/usr/bin/env python3
"""One-command launcher for Breeze-TTS-2 on Google Colab (T4 or L4) via Cloudflare Hub.

Usage:
    HTTPS_PROXY=http://127.0.0.1:1082 python3 colab/up_tts.py \
      --gpu T4 \
      --hub https://hybrid-hub.qxq-199212.workers.dev \
      --token <API_TOKEN>
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import tempfile
import time
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SERVER_PY = os.path.join(ROOT, "colab", "breeze_tts_server.py")


def run(cmd: list[str], check: bool = True) -> subprocess.CompletedProcess:
    print(f"[up-tts] $ {' '.join(cmd)}", flush=True)
    return subprocess.run(cmd, check=check)


def main() -> None:
    parser = argparse.ArgumentParser(description="Start Breeze-TTS-2 on Colab")
    parser.add_argument("-s", "--session", default="breeze-tts")
    parser.add_argument("--gpu", default="T4", help="T4 (15GB, recommended) or L4 (24GB)")
    parser.add_argument(
        "--hub",
        default=os.environ.get("HUB_URL", "https://hybrid-hub.qxq-199212.workers.dev"),
    )
    parser.add_argument("--token", default=os.environ.get("HUB_TOKEN", ""))
    args = parser.parse_args()

    # 1. Reuse or create Colab GPU session
    print(f"[stage] Connecting Colab {args.gpu}", flush=True)
    check = subprocess.run(
        ["colab", "status", "-s", args.session],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    if check.returncode != 0:
        print(f"[stage] Provisioning {args.gpu} GPU", flush=True)
        run(["colab", "new", "-s", args.session, "--gpu", args.gpu])

    # 2. Clone official repo, install requirements, download BreezeBlue/Breeze-TTS-2
    print("[stage] Installing deps & downloading model", flush=True)
    setup_code = """import os, subprocess, sys
repo = "/content/breeze-tts"
model_dir = "/content/breeze-tts-2"
if not os.path.isdir(repo):
    print("[stage] Cloning breeze-tts & pip install", flush=True)
    subprocess.check_call(["git", "clone", "--depth", "1", "https://github.com/breezeblue-ai/breeze-tts.git", repo])
    subprocess.call([sys.executable, "-m", "pip", "uninstall", "-y", "torchvision"])
    subprocess.check_call([sys.executable, "-m", "pip", "install", "-q", "-r", f"{repo}/requirements.txt"])
    subprocess.check_call([sys.executable, "-m", "pip", "install", "-q", "soundfile"])
if not os.path.isdir(model_dir) or not os.listdir(model_dir):
    from huggingface_hub import snapshot_download
    print("[stage] Downloading Breeze-TTS-2 weights", flush=True)
    snapshot_download("BreezeBlue/Breeze-TTS-2", local_dir=model_dir)
print("[stage] Weights ready", flush=True)
"""
    with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False) as tf:
        tf.write(setup_code)
        setup_script = tf.name
    try:
        run(["colab", "exec", "-s", args.session, "--timeout", "0", "-f", setup_script])
    finally:
        os.remove(setup_script)

    # 3. Upload breeze_tts_server.py
    print("[stage] Uploading TTS server", flush=True)
    run(["colab", "upload", "-s", args.session, SERVER_PY, "/content/breeze_tts_server.py"])

    # 4. Launch server in background
    print("[stage] Starting tunnel & loading GPU", flush=True)
    launch_code = f"""import os, subprocess, time
subprocess.call(["pkill", "-f", "/content/breeze_tts_server.py"])
env = os.environ.copy()
env["HUB_URL"] = {json.dumps(args.hub)}
env["HUB_TOKEN"] = {json.dumps(args.token)}
env["SERVICE_ID"] = "tts"
log = open("/content/breeze_tts.log", "w")
p = subprocess.Popen(["python3", "/content/breeze_tts_server.py"], env=env, stdout=log, stderr=subprocess.STDOUT)
time.sleep(5)
print("PID:", p.pid, "EXIT:", p.poll())
with open("/content/breeze_tts.log") as f:
    print(f.read()[-1500:])
"""
    with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False) as tf:
        tf.write(launch_code)
        launch_script = tf.name
    try:
        run(["colab", "exec", "-s", args.session, "--timeout", "0", "-f", launch_script])
    finally:
        os.remove(launch_script)

    # 5. Wait for tunnel registration on Cloudflare Hub
    print("[stage] Waiting for tunnel", flush=True)
    headers = {"Authorization": f"Bearer {args.token}"} if args.token else {}
    for _ in range(30):
        try:
            req = urllib.request.Request(f"{args.hub.rstrip('/')}/api/tunnel", headers=headers)
            with urllib.request.urlopen(req, timeout=10) as r:
                status = json.loads(r.read().decode("utf-8"))
            tts = (status.get("services") or {}).get("tts") or {}
            if tts.get("online"):
                print(f"[up-tts] READY! Open {args.hub} -> TTS (meta={tts.get('meta')})", flush=True)
                return
        except Exception:
            pass
        time.sleep(2)
    print("[up-tts] tunnel did not register within 60s; check /content/breeze_tts.log on Colab", flush=True)


if __name__ == "__main__":
    main()
