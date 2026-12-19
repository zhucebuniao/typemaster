#!/usr/bin/env python3
"""Unified resilient Colab launcher for Z-Image (zimage) and Breeze-TTS-2 (tts)."""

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
    print("[stage] Installing cloudflared", flush=True)
    urllib.request.urlretrieve("https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-amd64", "/usr/local/bin/cloudflared")
    os.chmod("/usr/local/bin/cloudflared", 0o755)
"""

SERVICES = {
    "zimage": {
        "session": "zimage",
        "gpu": "L4",
        "tunnel_id": "colab",
        "script": "zimage.py",
        "upload_sa": True,
        "setup": CF_SETUP + """import subprocess, sys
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
        "setup": CF_SETUP + """import os, subprocess, sys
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


def run_retry(cmd: list[str], retries: int = 3) -> None:
    last_err: Exception | None = None
    for i in range(1, retries + 1):
        try:
            subprocess.run(cmd, check=True)
            return
        except Exception as exc:
            last_err = exc
            if i < retries:
                print(f"[stage] Network retry ({i}/{retries})", flush=True)
                time.sleep(2 * i)
    raise RuntimeError(f"Command failed after {retries} attempts: {last_err}")


def exec_py(session: str, code: str) -> None:
    with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False) as tf:
        tf.write(code)
        path = tf.name
    try:
        run_retry(["colab", "exec", "-s", session, "--timeout", "0", "-f", path])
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
    session, gpu = args.session or cfg["session"], args.gpu or cfg["gpu"]

    print(f"[stage] Connecting Colab {gpu}", flush=True)
    if subprocess.run(["colab", "status", "-s", session], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode != 0:
        print(f"[stage] Provisioning {gpu} GPU", flush=True)
        run_retry(["colab", "new", "-s", session, "--gpu", gpu])

    exec_py(session, cfg["setup"])

    print("[stage] Uploading server", flush=True)
    run_retry(["colab", "upload", "-s", session, os.path.join(ROOT, "colab", "base.py"), "/content/base.py"])
    run_retry(["colab", "upload", "-s", session, os.path.join(ROOT, "colab", cfg["script"]), f"/content/{cfg['script']}"])
    if cfg["upload_sa"] and os.path.isfile(GDRIVE_SA):
        run_retry(["colab", "upload", "-s", session, GDRIVE_SA, "/tmp/gdrive-sa.json"])

    # Launch on Colab & deterministically wait for 'tunnel registered' or fast-fail on crash
    print("[stage] Starting tunnel", flush=True)
    exec_py(session, f"""import os, subprocess, sys, time
subprocess.call(["pkill", "-9", "-f", "/content/{cfg['script']}"])
subprocess.call(["pkill", "-9", "-f", "cloudflared"])
time.sleep(1)
env = os.environ.copy()
env["HUB_URL"] = {json.dumps(args.hub)}
env["HUB_TOKEN"] = {json.dumps(args.token)}
env["SERVICE_ID"] = {json.dumps(cfg['tunnel_id'])}
if os.path.isfile("/tmp/gdrive-sa.json"): os.chmod("/tmp/gdrive-sa.json", 0o600)
log_path = "/content/{args.service}.log"
log = open(log_path, "w")
p = subprocess.Popen(["python3", "/content/{cfg['script']}"], env=env, stdout=log, stderr=subprocess.STDOUT)
for _ in range(45):
    time.sleep(1)
    txt = open(log_path).read() if os.path.isfile(log_path) else ""
    if "tunnel registered" in txt:
        print("[launch] tunnel registered on Colab", flush=True)
        sys.exit(0)
    if p.poll() is not None:
        print(txt[-1200:], file=sys.stderr, flush=True)
        sys.exit(1)
print("Timed out waiting for tunnel registration. Log:\\n" + open(log_path).read()[-1200:], file=sys.stderr, flush=True)
sys.exit(1)
""")
    print(f"[launch] {args.service} READY", flush=True)


if __name__ == "__main__":
    main()
