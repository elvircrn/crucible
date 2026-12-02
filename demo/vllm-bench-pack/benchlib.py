"""Shared plumbing for the vllm-bench tasks: buildit calls, the in-cluster API, and one bench pod."""

import hashlib
import json
import os
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

SA = "/var/run/secrets/kubernetes.io/serviceaccount"

BENCH = r"""
if [ -d /artifact/vllm ]; then export PYTHONPATH=/artifact PYTHONDONTWRITEBYTECODE=1; fi
vllm serve "$MODEL" --served-model-name m --max-model-len 2048 --gpu-memory-utilization 0.85 --port 8000 >/tmp/serve.log 2>&1 &
for i in $(seq 240); do curl -sf http://127.0.0.1:8000/health >/dev/null 2>&1 && break; sleep 5; done
curl -sf http://127.0.0.1:8000/health >/dev/null || { echo SERVE_FAILED; tail -40 /tmp/serve.log; exit 1; }
python3 - <<'PY'
import json, os, time, urllib.request
reqs = int(os.environ["REQUESTS"])
max_tokens = int(os.environ["MAX_TOKENS"])
body = json.dumps({"model": "m", "prompt": "Write a short story about a robot.", "max_tokens": max_tokens}).encode()
latencies, tokens = [], 0
started = time.monotonic()
for _ in range(reqs):
    s = time.monotonic()
    r = json.load(urllib.request.urlopen(urllib.request.Request(
        "http://127.0.0.1:8000/v1/completions", data=body,
        headers={"Content-Type": "application/json"}), timeout=600))
    latencies.append(time.monotonic() - s)
    tokens += r["usage"]["completion_tokens"]
wall = time.monotonic() - started
print("BENCH_RESULT " + json.dumps({
    "requests": reqs,
    "output_tokens": tokens,
    "wall_s": round(wall, 2),
    "output_tps": round(tokens / wall, 2),
    "mean_latency_s": round(sum(latencies) / len(latencies), 3),
}))
PY
"""


def document():
    return json.loads(Path(os.environ["CRUCIBLE_INPUTS_FILE"]).read_text())


def namespace():
    return Path(f"{SA}/namespace").read_text().strip()


def run_suffix():
    return hashlib.sha256(os.environ.get("CRUCIBLE_RUN_NAME", "local").encode()).hexdigest()[:8]


def call(*args, timeout=180):
    try:
        p = subprocess.run(["buildit", *args], capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        sys.exit(f"buildit {args[0]} did not answer within {timeout}s")
    lines = p.stdout.strip().splitlines()
    reply = {}
    if lines and lines[-1].lstrip().startswith("{"):
        try:
            reply = json.loads(lines[-1])
        except json.JSONDecodeError:
            pass
    if p.returncode != 0:
        sys.exit(
            f"buildit {args[0]} exited {p.returncode}: "
            f"{json.dumps(reply)[-2500:]} {p.stderr[-2500:]}"
        )
    return reply


def k8s(method, path, body=None):
    host, port = os.environ["KUBERNETES_SERVICE_HOST"], os.environ["KUBERNETES_SERVICE_PORT"]
    token = Path(f"{SA}/token").read_text()
    ctx = ssl.create_default_context(cafile=f"{SA}/ca.crt")
    req = urllib.request.Request(
        f"https://{host}:{port}{path}",
        method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
    )
    with urllib.request.urlopen(req, context=ctx, timeout=120) as r:
        text = r.read().decode()
    return json.loads(text) if text.strip() else None


def k8s_logs(name, namespace):
    host, port = os.environ["KUBERNETES_SERVICE_HOST"], os.environ["KUBERNETES_SERVICE_PORT"]
    token = Path(f"{SA}/token").read_text()
    ctx = ssl.create_default_context(cafile=f"{SA}/ca.crt")
    req = urllib.request.Request(
        f"https://{host}:{port}/api/v1/namespaces/{namespace}/pods/{name}/log?container=vllm",
        headers={"Authorization": f"Bearer {token}"},
    )
    with urllib.request.urlopen(req, context=ctx, timeout=120) as r:
        return r.read().decode()


def wait_pod(name, namespace, deadline_secs, what):
    deadline = time.monotonic() + deadline_secs
    started = time.monotonic()
    phase = "Pending"
    last_report = 0.0
    while time.monotonic() < deadline:
        phase = k8s("GET", f"/api/v1/namespaces/{namespace}/pods/{name}")["status"]["phase"]
        if phase in ("Succeeded", "Failed"):
            print(f"{what}: pod {name} {phase} after {int(time.monotonic() - started)}s", flush=True)
            return phase
        elapsed = time.monotonic() - started
        if elapsed - last_report >= 30:
            print(f"{what}: pod {name} is {phase} after {int(elapsed)}s", flush=True)
            last_report = elapsed
        time.sleep(15)
    print(f"{what}: pod {name} still {phase} at the {deadline_secs}s deadline", flush=True)
    return phase


def delete_pod(name, namespace):
    try:
        k8s("DELETE", f"/api/v1/namespaces/{namespace}/pods/{name}")
    except urllib.error.HTTPError as e:
        if e.code != 404:
            print(f"deleting pod {name} failed: {e}", flush=True)
    except Exception as e:
        print(f"deleting pod {name} failed: {e}", flush=True)


def pod_events(name, namespace):
    try:
        data = k8s(
            "GET",
            f"/api/v1/namespaces/{namespace}/events?fieldSelector=involvedObject.name={name}",
        )
    except Exception as e:
        return f"events unavailable: {e}"
    items = data.get("items", []) if isinstance(data, dict) else []
    return " | ".join(
        f"{event.get('reason', '')}: {event.get('message', '')}"
        for event in items
        if isinstance(event, dict)
    )


def run_bench(name, artifact_subpath, params, namespace, what):
    volumes = [
        {
            "name": "hf",
            "persistentVolumeClaim": {"claimName": params["artifacts_pvc"]},
        }
    ]
    mounts = [{"name": "hf", "mountPath": "/hf-cache"}]
    if artifact_subpath:
        volumes.append(
            {
                "name": "artifact",
                "persistentVolumeClaim": {"claimName": params["artifacts_pvc"], "readOnly": True},
            }
        )
        mounts.append(
            {
                "name": "artifact",
                "mountPath": "/artifact",
                "subPath": artifact_subpath,
                "readOnly": True,
            }
        )
    pod = {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {"name": name, "namespace": namespace, "labels": {"app": "vllm-bench"}},
        "spec": {
            "restartPolicy": "Never",
            "activeDeadlineSeconds": 2400,
            "nodeSelector": {
                "kubernetes.io/arch": "arm64",
                "nvidia.com/gpu.product": "NVIDIA-GB200",
            },
            "tolerations": [
                {"key": "nvidia.com/gpu", "operator": "Exists", "effect": "NoSchedule"},
            ],
            "containers": [
                {
                    "name": "vllm",
                    "image": params["base_image"],
                    "command": ["/bin/bash", "-ceu"],
                    "args": [BENCH],
                    "env": [
                        {"name": "MODEL", "value": params["model"]},
                        {"name": "REQUESTS", "value": str(params["requests"])},
                        {"name": "MAX_TOKENS", "value": str(params["max_tokens"])},
                        {"name": "HF_HOME", "value": "/hf-cache/hf"},
                    ],
                    "resources": {
                        "requests": {"nvidia.com/gpu": 1, "cpu": "8", "memory": "32Gi"},
                        "limits": {"nvidia.com/gpu": 1, "cpu": "16", "memory": "64Gi"},
                    },
                    "volumeMounts": mounts,
                }
            ],
            "volumes": volumes,
        },
    }
    print(f"{what}: scheduling {name} on one gpu", flush=True)
    delete_pod(name, namespace)
    k8s("POST", f"/api/v1/namespaces/{namespace}/pods", pod)
    try:
        phase = wait_pod(name, namespace, 2700, what)
        logs = k8s_logs(name, namespace)
        events = "" if phase == "Succeeded" else pod_events(name, namespace)
    finally:
        delete_pod(name, namespace)
    if phase != "Succeeded":
        sys.exit(f"{what}: {name} ended {phase}: {events}\n{logs[-3000:]}")
    for line in logs.splitlines():
        if line.startswith("BENCH_RESULT "):
            return json.loads(line[len("BENCH_RESULT ") :])
    sys.exit(f"{what}: {name} produced no bench result:\n{logs[-3000:]}")
