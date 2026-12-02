"""Untar the build's artifact blob onto the shared volume once, under a tag the bench tasks mount."""

import json
import sys
from pathlib import Path

import benchlib as b

doc = b.document()
params = doc["params"]
artifact = doc["build"]["artifact"]
tag = artifact.rsplit(":", 1)[-1][:8]
subpath = f"vllm/{tag}"
namespace = b.namespace()
name = f"vllm-bench-materialize-{tag}-{b.run_suffix()}"

pod = {
    "apiVersion": "v1",
    "kind": "Pod",
    "metadata": {"name": name, "namespace": namespace, "labels": {"app": "vllm-bench"}},
    "spec": {
        "restartPolicy": "Never",
        "activeDeadlineSeconds": 900,
        "containers": [
            {
                "name": "publish",
                "image": "quay.io/buildah/stable:latest",
                "command": ["/bin/bash", "-ceu"],
                "args": [
                    (
                        f"[ -d /artifacts/{subpath}/vllm ] && exit 0; "
                        f"mkdir -p /artifacts/{subpath} && "
                        f"curl -sf '{artifact}' | tar -xf - -C /artifacts/{subpath}"
                    )
                ],
                "volumeMounts": [{"name": "artifacts", "mountPath": "/artifacts"}],
            }
        ],
        "volumes": [
            {
                "name": "artifacts",
                "persistentVolumeClaim": {"claimName": params["artifacts_pvc"]},
            }
        ],
    },
}

print(f"materializing {subpath} on {params['artifacts_pvc']}", flush=True)
b.delete_pod(name, namespace)
b.k8s("POST", f"/api/v1/namespaces/{namespace}/pods", pod)
try:
    phase = b.wait_pod(name, namespace, 960, "materialize")
    events = "" if phase == "Succeeded" else b.pod_events(name, namespace)
finally:
    b.delete_pod(name, namespace)
if phase != "Succeeded":
    sys.exit(f"materialization ended {phase}: {events}")
print(json.dumps({"artifact_subpath": subpath, "artifact_tag": tag}))
