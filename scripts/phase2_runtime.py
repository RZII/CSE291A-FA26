"""Checks for the pinned GPU experiment environment and approvals."""
from __future__ import annotations

import importlib
import inspect
import math
import platform
import re
import subprocess
import time
from pathlib import Path

from scripts.phase2_plan import Blocked, checked_file, digest, file_hash, read_json
from scripts.run_experiment import model_sha256

ROOT = Path(__file__).resolve().parent.parent


def command(*args) -> str:
    result = subprocess.run(args, capture_output=True, text=True, timeout=20)
    if result.returncode:
        raise Blocked(f"{args[0]} failed: {result.stderr.strip() or result.stdout.strip()}")
    return (result.stdout + result.stderr).strip()


def read_pin(root: Path, pins: dict, name: str) -> Path:
    return checked_file(root, pins.get(name), f"pinned {name}")


def matches_runtime_commit(version: str, commit: str) -> bool:
    # llama.cpp reports an abbreviated Git object ID in --version.
    found = re.search(r"\bcommit\s+([0-9a-f]{7,40})\b", version)
    return found is not None and commit.startswith(found[1])


def gpu_environment(design: dict, spec_root: Path, server: Path | None, model: Path | None) -> dict:
    if not server or not model:
        raise Blocked("a locally installed --llama-server and --model-file are required")
    server, model = server.resolve(), model.resolve()
    if not server.is_file() or not model.is_file():
        raise Blocked("llama-server or local GGUF is missing")
    pins = design["pins"]
    required = ("project_commit", "llama_commit", "model_sha256", "server_sha256", "cmake_cache", "gpu_name",
                "gpu_memory_mib", "driver_version", "machine_class", "image_id", "runtime_artifacts")
    for key in required:
        if not pins.get(key):
            raise Blocked(f"missing pins.{key}")
    if not re.fullmatch(r"[0-9a-f]{40}", pins["llama_commit"]):
        raise Blocked("pins.llama_commit must be the full runtime commit")
    commit = command("git", "-C", str(ROOT), "rev-parse", "HEAD")
    if commit != pins["project_commit"] or command(
            "git", "-C", str(ROOT), "status", "--porcelain", "--untracked-files=no"):
        raise Blocked("project commit differs from pin or has tracked modifications")
    try:
        gpu = command("nvidia-smi", "--id=0", "--query-gpu=name,memory.total,driver_version",
                      "--format=csv,noheader,nounits").split(",")
        if (len(gpu) != 3 or gpu[0].strip() != pins["gpu_name"] or int(gpu[1].strip()) != pins["gpu_memory_mib"]
                or gpu[2].strip() != pins["driver_version"]):
            raise Blocked("GPU name, capacity or driver differs from pins")
        machine = Path("/sys/class/dmi/id/product_name").read_text().strip()
        if machine != pins["machine_class"]:
            raise Blocked("DMI machine class differs from pins")
    except (OSError, ValueError) as error:
        if isinstance(error, Blocked):
            raise
        raise Blocked(f"cannot verify GPU environment: {error}") from error
    if file_hash(server) != pins["server_sha256"] or model_sha256(str(model)) != pins["model_sha256"]:
        raise Blocked("pinned binary or model SHA256 differs")
    build_cache = read_pin(spec_root, pins, "cmake_cache")
    relevant = re.findall(r"^(?:GGML_CUDA|CMAKE_CUDA_ARCHITECTURES|CMAKE_BUILD_TYPE|LLAMA_BUILD_SERVER):.*$",
                          build_cache.read_text(), re.M)
    if not any(row.endswith("=ON") and row.startswith("GGML_CUDA:") for row in relevant):
        raise Blocked("pinned runtime CMake build does not enable CUDA")
    for reference in pins["runtime_artifacts"]:
        read_pin(spec_root, {"library": reference}, "library")
    version = command(str(server), "--version")
    if not matches_runtime_commit(version, pins["llama_commit"]):
        raise Blocked("llama-server version differs from the pinned commit")
    # The operator supplies the AMI/image identifier from their approved environment.
    return {"gpu": [item.strip() for item in gpu], "machine_class": machine, "image_id_recorded": pins["image_id"],
            "runtime_version": version, "build_flags": relevant, "os": platform.platform(),
            "python": platform.python_version()}


def verify_runtime_log(log: str, p: dict) -> dict:
    # These labels were verified against the pre-existing AWS build 11669 logs.
    if p.get("retain_idle_slots") is True and "idle slots will be saved to prompt cache" in log:
        raise Blocked("runtime still saves idle slots despite the retention flag")
    unified = "true" if p.get("kv_unified", True) else "false"
    init = re.search(rf"initializing, n_slots = (\d+), n_ctx_slot = (\d+), kv_unified = '{unified}'", log)
    kv_ctx = re.search(r"llama_context: n_ctx\s+= (\d+)", log)
    kv_mib = re.search(r"CUDA0 KV buffer size\s*=\s*([\d.]+) MiB", log)
    template = re.search(r"chat template, example_format: '(.*?)'\s*\n", log, re.S)
    offload = re.search(r"offloaded (\d+)/(\d+) layers to GPU", log)
    cache = (f"prompt cache is enabled, size limit: {p['cache_ram']} MiB" if p["cache_ram"]
             else "prompt cache is disabled")
    if (not init or int(init[1]) != p["np"] or not kv_ctx or int(kv_ctx[1]) != p["ctx"] or not kv_mib
            or not offload or offload[1] != offload[2] or cache not in log or not template
            or not re.search(r"file type\s*= Q8_0\b", log)):
        raise Blocked("loaded runtime startup log does not prove pinned slots, GPU KV, full offload, cache, Q8_0 and template")
    return {"slots": int(init[1]), "shared_kv_context_tokens": int(kv_ctx[1]),
            "kv_pool_mib": float(kv_mib[1]), "cache_ram_mib": p["cache_ram"], "kv_location": "CUDA0",
            "gguf_file_type": "Q8_0", "chat_template_example_sha256": digest(template[1])}


def component_refs(design: dict, spec_root: Path, groups: set[str]) -> dict:
    required = []
    if groups & {"working-set", "agentgate"}:
        required.append(("task_gate", "A task working-set gate"))
    if groups & {"agentgate", "adaptive-k"}:
        required.append(("adaptive_k", "B Adaptive K"))
    components = {}
    for key, label in required:
        record = design["components"].get(key)
        if not isinstance(record, dict) or record.get("kind") != "production":
            raise Blocked(f"missing real {label} (components.{key})")
        path = checked_file(spec_root, record, label)
        try:
            module_name, name = record["factory"].split(":", 1)
            if module_name.startswith(("tests.", "scripts.")) or any(x in module_name for x in ("fixture", "mock")):
                raise ValueError("test fixtures cannot be declared as production policy components")
            factory = getattr(importlib.import_module(module_name), name)
            if not callable(factory) or Path(inspect.getfile(factory)).resolve() != path:
                raise ValueError("factory source path differs from pinned component path")
            relpath = path.relative_to(ROOT)
            command("git", "-C", str(ROOT), "ls-files", "--error-unmatch", str(relpath))
        except (ImportError, AttributeError, KeyError, TypeError, ValueError) as error:
            raise Blocked(f"{label} is unavailable: {error}") from error
        config = record.get("config", {}).copy()
        for name, reference in record.get("inputs", {}).items():
            config[name] = str(checked_file(spec_root, reference, f"{label} input {name}"))
        components[key] = record | {"config": config}
    return components


def authorization(path: Path | None, design: dict, plan_sha: str, used_s: float = 0) -> dict:
    if path is None or not path.is_file():
        raise Blocked("GPU experiment requires a team --approval file for the stage and matrix")
    approval = read_json(path)
    now = time.time()
    if (approval.get("stage") != design["stage"] or approval.get("design_sha256") != plan_sha
            or not approval.get("approved_by") or
            type(approval.get("expires_unix_s")) not in (int, float) or approval["expires_unix_s"] <= now or
            type(approval.get("max_runtime_s")) not in (int, float) or approval["max_runtime_s"] <= used_s):
        raise Blocked("GPU approval does not match the matrix/stage or its runtime quota has expired")
    return approval


def final_freeze(path: Path | None, sha: str) -> str:
    if path is None or not path.is_file():
        raise Blocked("final GPU run requires C/team --freeze record")
    freeze = read_json(path)
    if (freeze.get("frozen") is not True or freeze.get("design_sha256") != sha or not freeze.get("approved_by")
            or type(freeze.get("frozen_unix_s")) not in (int, float) or not 0 < freeze["frozen_unix_s"] < time.time()):
        raise Blocked("final freeze record must pin the complete experiment and have team approval before running")
    return file_hash(path)
