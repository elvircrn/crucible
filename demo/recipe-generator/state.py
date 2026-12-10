"""The recipe generation's shared registry, one ConfigMap per generation."""

import json
import os
import re
import ssl
import urllib.error
import urllib.request
from pathlib import Path

SA_DIR = Path("/var/run/secrets/kubernetes.io/serviceaccount")


def slug(name):
    return (re.sub(r"[^a-z0-9-]+", "-", name.lower()).strip("-") or "generation")[:40]


def configmap_name(generation):
    return f"recipe-generation-{slug(generation)}"[:63].rstrip("-")


def _api(method, path, body=None):
    host = os.environ.get("KUBERNETES_SERVICE_HOST")
    port = os.environ.get("KUBERNETES_SERVICE_PORT", "443")
    base = f"https://{host}:{port}" if host else "https://kubernetes.default.svc"
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(base + path, data=data, method=method)
    request.add_header("Authorization", "Bearer " + (SA_DIR / "token").read_text().strip())
    request.add_header("Accept", "application/json")
    if data is not None:
        request.add_header("Content-Type", "application/json")
    context = ssl.create_default_context(cafile=str(SA_DIR / "ca.crt"))
    try:
        with urllib.request.urlopen(request, context=context, timeout=60) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as error:
        return error.code, error.read()


def _namespace():
    return (SA_DIR / "namespace").read_text().strip()


def read_state(generation):
    namespace = _namespace()
    path = f"/api/v1/namespaces/{namespace}/configmaps/{configmap_name(generation)}"
    code, body = _api("GET", path)
    if code == 404:
        return None
    if code != 200:
        raise RuntimeError(f"reading recipe generation state failed: HTTP {code}")
    data = json.loads(body).get("data") or {}
    raw = data.get("state")
    return json.loads(raw) if raw else None


def write_state(generation, state):
    namespace = _namespace()
    name = configmap_name(generation)
    path = f"/api/v1/namespaces/{namespace}/configmaps/{name}"
    body = {
        "apiVersion": "v1",
        "kind": "ConfigMap",
        "metadata": {"name": name, "namespace": namespace},
        "data": {"state": json.dumps(state, sort_keys=True)},
    }
    code, existing = _api("GET", path)
    if code == 200:
        body["metadata"]["resourceVersion"] = json.loads(existing)["metadata"]["resourceVersion"]
        code, _ = _api("PUT", path, body)
    elif code == 404:
        code, _ = _api("POST", f"/api/v1/namespaces/{namespace}/configmaps", body)
    else:
        raise RuntimeError(f"reading recipe generation state failed: HTTP {code}")
    if code not in (200, 201):
        raise RuntimeError(f"writing recipe generation state failed: HTTP {code}")
