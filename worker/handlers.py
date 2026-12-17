"""Extensible task handler registry for the Hybrid Personal Cloud worker.

Add new business tasks by decorating a function with @handler("task_name"):

    @handler("my_task")
    def handle_my_task(payload: dict, ctx: WorkerContext) -> dict:
        return {"ok": True}
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import subprocess
import time
from dataclasses import dataclass
from typing import Any, Callable


@dataclass
class WorkerContext:
    node_id: str
    node_name: str
    kind: str
    capabilities: list[str]
    download_file: Callable[[str], tuple[bytes, str]]
    upload_file: Callable[[str, bytes, str], str]


HandlerFn = Callable[[dict[str, Any], WorkerContext], dict[str, Any]]
REGISTRY: dict[str, HandlerFn] = {}


def handler(name: str) -> Callable[[HandlerFn], HandlerFn]:
    def decorator(fn: HandlerFn) -> HandlerFn:
        REGISTRY[name] = fn
        return fn

    return decorator


def _run_cmd(cmd: list[str], timeout: int = 5) -> str | None:
    try:
        out = subprocess.check_output(cmd, stderr=subprocess.DEVNULL, timeout=timeout)
        return out.decode("utf-8", errors="replace").strip()
    except Exception:
        return None


def detect_hardware() -> dict[str, Any]:
    info: dict[str, Any] = {
        "os": platform.system(),
        "os_version": platform.release(),
        "arch": platform.machine(),
        "python": platform.python_version(),
        "cpu_count": os.cpu_count() or 1,
    }

    if platform.system() == "Darwin":
        chip = _run_cmd(["sysctl", "-n", "machdep.cpu.brand_string"])
        mem = _run_cmd(["sysctl", "-n", "hw.memsize"])
        if chip:
            info["cpu"] = chip
        if mem and mem.isdigit():
            info["memory_gb"] = round(int(mem) / (1024**3), 1)
    else:
        try:
            with open("/proc/meminfo", "r", encoding="utf-8") as f:
                for line in f:
                    if line.startswith("MemTotal:"):
                        kb = int(line.split()[1])
                        info["memory_gb"] = round(kb / (1024**2), 1)
                        break
        except Exception:
            pass

    gpu = _run_cmd(
        [
            "nvidia-smi",
            "--query-gpu=name,memory.total",
            "--format=csv,noheader",
        ]
    )
    if gpu:
        info["gpu"] = gpu.splitlines()[0].strip()

    return info


@handler("ping")
def handle_ping(payload: dict[str, Any], ctx: WorkerContext) -> dict[str, Any]:
    return {
        "pong": True,
        "node_id": ctx.node_id,
        "node_name": ctx.node_name,
        "kind": ctx.kind,
        "capabilities": ctx.capabilities,
        "echo": payload,
        "timestamp": int(time.time() * 1000),
    }


@handler("sysinfo")
def handle_sysinfo(payload: dict[str, Any], ctx: WorkerContext) -> dict[str, Any]:
    return {
        "node_name": ctx.node_name,
        "kind": ctx.kind,
        "capabilities": ctx.capabilities,
        "hardware": detect_hardware(),
        "cwd": os.getcwd(),
    }


@handler("gpu_check")
def handle_gpu_check(payload: dict[str, Any], ctx: WorkerContext) -> dict[str, Any]:
    size = int(payload.get("matrix_size", 2048))
    size = max(128, min(size, 4096))

    try:
        import torch  # type: ignore

        if torch.cuda.is_available():
            device = torch.device("cuda")
            t0 = time.perf_counter()
            a = torch.randn((size, size), device=device)
            b = torch.randn((size, size), device=device)
            c = a @ b
            torch.cuda.synchronize()
            elapsed_ms = round((time.perf_counter() - t0) * 1000, 2)
            return {
                "backend": "cuda",
                "gpu": torch.cuda.get_device_name(0),
                "matrix_size": size,
                "elapsed_ms": elapsed_ms,
                "checksum": round(float(c[0, 0].item()), 4),
            }
        if getattr(torch.backends, "mps", None) and torch.backends.mps.is_available():
            device = torch.device("mps")
            t0 = time.perf_counter()
            a = torch.randn((size, size), device=device)
            b = torch.randn((size, size), device=device)
            c = a @ b
            elapsed_ms = round((time.perf_counter() - t0) * 1000, 2)
            return {
                "backend": "mps",
                "gpu": "Apple Silicon MPS",
                "matrix_size": size,
                "elapsed_ms": elapsed_ms,
                "checksum": round(float(c[0, 0].item()), 4),
            }
    except Exception:
        pass

    hw = detect_hardware()
    return {
        "backend": "cpu-only",
        "gpu": hw.get("gpu") or hw.get("cpu") or "none",
        "note": "PyTorch with CUDA/MPS not detected in this runtime.",
    }


@handler("echo_file")
def handle_echo_file(payload: dict[str, Any], ctx: WorkerContext) -> dict[str, Any]:
    artifact_key = payload.get("artifact_key")
    if not artifact_key:
        raise ValueError("payload.artifact_key is required")

    raw, content_type = ctx.download_file(artifact_key)
    digest = hashlib.sha256(raw).hexdigest()

    report = {
        "processed_by": ctx.node_name,
        "kind": ctx.kind,
        "input_key": artifact_key,
        "input_content_type": content_type,
        "size_bytes": len(raw),
        "sha256": digest,
        "preview": raw[:200].decode("utf-8", errors="replace"),
        "timestamp": int(time.time() * 1000),
    }
    out_bytes = json.dumps(report, ensure_ascii=False, indent=2).encode("utf-8")
    out_key = ctx.upload_file("echo-report.json", out_bytes, "application/json")

    return {
        "size_bytes": len(raw),
        "sha256": digest,
        "artifact_key": out_key,
    }
