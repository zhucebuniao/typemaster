#!/usr/bin/env python3
"""One-command launcher: provision Colab L4, start Z-Image + cloudflared, register to Cloudflare Hub.

Usage:
    HTTPS_PROXY=http://127.0.0.1:1082 python3 colab/up.py \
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
SERVER_PY = os.path.join(ROOT, "colab", "server.py")
GDRIVE_SA = os.path.expanduser("~/.config/colab-cli/gdrive-sa.json")


def run(cmd: list[str], check: bool = True) -> subprocess.CompletedProcess:
    print(f"[up] $ {' '.join(cmd)}", flush=True)
    return subprocess.run(cmd, check=check)


def main() -> None:
    parser = argparse.ArgumentParser(description="Start Colab L4 Z-Image Tunnel Server")
    parser.add_argument("-s", "--session", default="zimage")
    parser.add_argument("--gpu", default="L4")
    parser.add_argument(
        "--hub",
        default=os.environ.get("HUB_URL", "https://hybrid-hub.qxq-199212.workers.dev"),
    )
    parser.add_argument("--token", default=os.environ.get("HUB_TOKEN", ""))
    args = parser.parse_args()

    # 1. Reuse or create Colab L4 session
    check = subprocess.run(["colab", "status", "-s", args.session], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if check.returncode != 0:
        run(["colab", "new", "-s", args.session, "--gpu", args.gpu])

    # 2. Install Z-Image dependencies once
    install_code = (
        "import subprocess, sys\n"
        "try:\n"
        "    import diffusers, peft\n"
        "    from diffusers import ZImagePipeline\n"
        "    print('Deps already installed')\n"
        "except Exception:\n"
        "    subprocess.call([sys.executable, '-m', 'pip', 'uninstall', '-y', 'torchao'])\n"
        "    subprocess.check_call([sys.executable, '-m', 'pip', 'install', '-q', "
        "'diffusers>=0.41.0', 'transformers', 'accelerate', 'safetensors', 'peft', 'pillow'])\n"
    )
    with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False) as tf:
        tf.write(install_code)
        install_script = tf.name
    try:
        run(["colab", "exec", "-s", args.session, "--timeout", "0", "-f", install_script])
    finally:
        os.remove(install_script)

    # 3. Upload server.py and Google Drive Service Account JSON (if present)
    run(["colab", "upload", "-s", args.session, SERVER_PY, "/content/server.py"])
    if os.path.isfile(GDRIVE_SA):
        run(["colab", "upload", "-s", args.session, GDRIVE_SA, "/tmp/gdrive-sa.json"])

    # 4. Launch server.py in background on Colab L4
    launch_code = f"""import os, subprocess, time
subprocess.call(["pkill", "-f", "/content/server.py"])
env = os.environ.copy()
env["HUB_URL"] = {json.dumps(args.hub)}
env["HUB_TOKEN"] = {json.dumps(args.token)}
if os.path.isfile("/tmp/gdrive-sa.json"):
    os.chmod("/tmp/gdrive-sa.json", 0o600)
log = open("/content/server.log", "w")
p = subprocess.Popen(["python3", "/content/server.py"], env=env, stdout=log, stderr=subprocess.STDOUT)
time.sleep(5)
print("PID:", p.pid, "EXIT:", p.poll())
with open("/content/server.log") as f:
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
    print("[up] waiting for Colab tunnel to appear on Hub...", flush=True)
    headers = {"Authorization": f"Bearer {args.token}"} if args.token else {}
    for _ in range(30):
        try:
            req = urllib.request.Request(f"{args.hub.rstrip('/')}/api/tunnel", headers=headers)
            with urllib.request.urlopen(req, timeout=10) as r:
                status = json.loads(r.read().decode("utf-8"))
            if status.get("online"):
                print(f"[up] READY! Open {args.hub} (meta={status.get('meta')})", flush=True)
                return
        except Exception:
            pass
        time.sleep(2)
    print("[up] tunnel did not register within 60s; check /content/server.log on Colab", flush=True)


if __name__ == "__main__":
    main()
