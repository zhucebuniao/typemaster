#!/usr/bin/env python3
"""Unified Colab launcher for Z-Image (zimage) and Breeze-TTS-2 (tts)."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import tempfile
import time
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GDRIVE_SA = os.path.expanduser("~/.config/colab-cli/gdrive-sa.json")

SERVICES = {
    "zimage": {
        "session": "zimage",
        "gpu": "L4",
        "tunnel_id": "colab",
        "script": "zimage.py",
        "upload_sa": True,
        "setup": """import subprocess, sys
try:
    from diffusers import ZImagePipeline
    import peft
except Exception:
    print("[stage] Installing diffusers & deps", flush=True)
    subprocess.call([sys.executable, "-m", "pip", "uninstall", "-y", "torchao"])
    subprocess.check_call([sys.executable, "-m", "pip", "install", "-q", "diffusers>=0.41.0", "transformers", "accelerate", "safetensors", "peft", "pillow"])
""",
    },
    "tts": {
        "session": "breeze-tts",
        "gpu": "L4",
        "tunnel_id": "tts",
        "script": "breeze_tts.py",
        "upload_sa": False,
        "setup": """import os, subprocess, sys
repo, model = "/content/breeze-tts", "/content/breeze-tts-2"
if not os.path.isdir(repo):
    print("[stage] Installing breeze-tts deps", flush=True)
    subprocess.check_call(["git", "clone", "--depth", "1", "https://github.com/breezeblue-ai/breeze-tts.git", repo])
    subprocess.call([sys.executable, "-m", "pip", "uninstall", "-y", "torchvision"])
    subprocess.check_call([sys.executable, "-m", "pip", "install", "-q", "-r", f"{repo}/requirements.txt"])
    subprocess.check_call([sys.executable, "-m", "pip", "install", "-q", "soundfile"])
if not os.path.isdir(model) or not os.listdir(model):
    from huggingface_hub import snapshot_download
    print("[stage] Downloading Breeze-TTS-2", flush=True)
    snapshot_download("BreezeBlue/Breeze-TTS-2", local_dir=model)
""",
    },
}


def exec_py(session: str, code: str) -> None:
    with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False) as tf:
        tf.write(code)
        path = tf.name
    try:
        subprocess.run(["colab", "exec", "-s", session, "--timeout", "0", "-f", path], check=True)
    finally:
        os.path.exists(path) and os.remove(path)


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("service", choices=sorted(SERVICES.keys()))
    p.add_argument("-s", "--session", default="")
    p.add_argument("--gpu", default="")
    p.add_argument("--hub", default=os.environ.get("HUB_URL", "https://hybrid-hub.qxq-199212.workers.dev"))
    p.add_argument("--token", default=os.environ.get("HUB_TOKEN", ""))
    args = p.parse_args()

    cfg = SERVICES[args.service]
    session = args.session or cfg["session"]
    gpu = args.gpu or cfg["gpu"]

    print(f"[stage] Connecting Colab {gpu}", flush=True)
    if subprocess.run(["colab", "status", "-s", session], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode != 0:
        print(f"[stage] Provisioning {gpu} GPU", flush=True)
        subprocess.run(["colab", "new", "-s", session, "--gpu", gpu], check=True)

    exec_py(session, cfg["setup"])

    print("[stage] Uploading server", flush=True)
    subprocess.run(["colab", "upload", "-s", session, os.path.join(ROOT, "colab", "base.py"), "/content/base.py"], check=True)
    subprocess.run(["colab", "upload", "-s", session, os.path.join(ROOT, "colab", cfg["script"]), f"/content/{cfg['script']}"], check=True)
    if cfg["upload_sa"] and os.path.isfile(GDRIVE_SA):
        subprocess.run(["colab", "upload", "-s", session, GDRIVE_SA, "/tmp/gdrive-sa.json"], check=True)

    print("[stage] Starting tunnel & GPU", flush=True)
    exec_py(session, f"""import os, subprocess, time
subprocess.call(["pkill", "-9", "-f", "/content/{cfg['script']}"])
time.sleep(1)
env = os.environ.copy()
env["HUB_URL"] = {json.dumps(args.hub)}
env["HUB_TOKEN"] = {json.dumps(args.token)}
env["SERVICE_ID"] = {json.dumps(cfg['tunnel_id'])}
if os.path.isfile("/tmp/gdrive-sa.json"): os.chmod("/tmp/gdrive-sa.json", 0o600)
log = open("/content/{args.service}.log", "w")
p = subprocess.Popen(["python3", "/content/{cfg['script']}"], env=env, stdout=log, stderr=subprocess.STDOUT)
time.sleep(5)
print("PID:", p.pid, "EXIT:", p.poll())
""")

    print("[stage] Waiting for tunnel", flush=True)
    hdrs = {"Authorization": f"Bearer {args.token}"} if args.token else {}
    for _ in range(75):
        try:
            st = json.loads(urllib.request.urlopen(urllib.request.Request(f"{args.hub.rstrip('/')}/api/tunnel", headers=hdrs), timeout=10).read())
            if ((st.get("services") or {}).get(cfg["tunnel_id"]) or {}).get("online"):
                print(f"[launch] {args.service} READY", flush=True)
                return
        except Exception:
            pass
        time.sleep(2)
    raise RuntimeError(f"{args.service} tunnel did not register within 150s")


if __name__ == "__main__":
    main()
