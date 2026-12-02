"""Build the candidate artifact through the run's buildit, or reuse the one the launch names."""

import hashlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import benchlib as b


def build_artifact(params):
    src = Path("build/vllm")
    subprocess.run(["git", "init", "-q", str(src)], check=True)
    subprocess.run(
        ["git", "-C", str(src), "fetch", "-q", "--depth", "1",
         "https://github.com/vllm-project/vllm.git", params["vllm_ref"]],
        check=True,
    )
    subprocess.run(["git", "-C", str(src), "checkout", "-q", "--detach", "FETCH_HEAD"], check=True)
    sha = subprocess.run(
        ["git", "-C", str(src), "rev-parse", "HEAD"],
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    print(f"vllm {params['vllm_ref']} at {sha}", flush=True)
    reqs = (src / "requirements" / "build" / "cuda.txt").read_bytes()
    (Path("build") / "reqlock.key").write_text(
        f"{params['base_image']}\n{hashlib.sha256(reqs).hexdigest()}\n"
    )
    started = time.monotonic()
    reply = b.call(
        "build", "--no-wait",
        "-c", "build",
        "-f", "Dockerfile",
        "--builder", "buildah",
        "--ccache",
        "--cache", "vllm-ccache=/root/.cache/ccache",
        "--cache", "vllm-deps=/src/vllm/.deps:cluster",
        "--cache-key", "vllm-deps=vllm/CMakeLists.txt",
        "--cache-key", "vllm-deps=vllm/cmake/external_projects",
        "--cache", "vllm-reqlock=/reqlock:cluster",
        "--cache-key", "vllm-reqlock=reqlock.key",
        "--build-arg", f"BASE={params['base_image']}",
        "--build-arg", "CUDA_ARCH_LIST=10.0",
        "--build-arg", f"MAX_JOBS={params.get('max_jobs', 24)}",
        "--build-arg", f"ARTIFACT={sha}.tar",
        "--build-arg", f"REGISTRY={os.environ['MCP_IMAGE_REPO'].partition('/')[0]}",
        "--timeout", str(params["build_timeout"]),
    )
    build_id = reply["build_id"]
    print(f"submitted {build_id}", flush=True)
    last_report = 0.0
    while True:
        status = b.call("status", build_id, timeout=60)
        state = status.get("status")
        if state != "running":
            break
        elapsed = time.monotonic() - started
        if elapsed - last_report >= 30:
            print(f"build {build_id}: {state} after {int(elapsed)}s", flush=True)
            last_report = elapsed
        time.sleep(5)
    elapsed = int(time.monotonic() - started)
    print(f"build {build_id}: {state} after {elapsed}s", flush=True)
    if state != "succeeded":
        tail = b.call("logs", build_id, "--tail", "150")
        print(json.dumps({"status": status, "logs": tail})[-6000:])
        sys.exit(f"build {state}")
    facts = status.get("facts") or {}
    digest = facts.get("artifact_digest")
    if not digest:
        sys.exit("the build left no artifact digest in its facts")
    registry = os.environ["MCP_IMAGE_REPO"].partition("/")[0]
    return f"{registry}/v2/artifacts/blobs/{digest}", sha, build_id, elapsed


params = b.document()["params"]
artifact = params.get("artifact", "").strip()
if artifact:
    print(f"reusing artifact {artifact}", flush=True)
    out = {"artifact": artifact, "vllm_sha": "", "build_id": "", "build_seconds": 0}
else:
    url, sha, build_id, seconds = build_artifact(params)
    out = {"artifact": url, "vllm_sha": sha, "build_id": build_id, "build_seconds": seconds}
print(json.dumps(out))
