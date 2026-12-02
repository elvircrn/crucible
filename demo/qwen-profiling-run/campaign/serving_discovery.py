"""In-cluster discovery of one campaign model's serving pods and engine ports.

Shipped in the benchmark-input ConfigMap next to the scripts that must reach
the vLLM engines directly (prefix-cache reset, profiling bracket). Reads the
pod's service account and answers only for pods labeled with one campaign
model; nothing here writes to the cluster.
"""

import json
import os
import re
import ssl
import urllib.parse
import urllib.request

TOKEN_PATH = "/var/run/secrets/kubernetes.io/serviceaccount/token"
CA_PATH = "/var/run/secrets/kubernetes.io/serviceaccount/ca.crt"


class ServingDiscovery:
    """One model's serving pods, resolved through the Kubernetes pod API."""

    def __init__(self, namespace: str, model_label: str):
        self.namespace = namespace
        self.model_label = model_label
        with open(TOKEN_PATH, encoding="utf-8") as token_file:
            self.token = token_file.read().strip()
        self.ssl_context = ssl.create_default_context(cafile=CA_PATH)
        self.api = f"https://{os.environ['KUBERNETES_SERVICE_HOST']}:{os.environ['KUBERNETES_SERVICE_PORT_HTTPS']}"

    def request(self, path, method="GET", body=None, content_type="application/json"):
        headers = {"Authorization": f"Bearer {self.token}"}
        if body is not None:
            headers["Content-Type"] = content_type
        request = urllib.request.Request(self.api + path, data=body, headers=headers, method=method)
        with urllib.request.urlopen(request, context=self.ssl_context, timeout=30) as response:
            return json.load(response)

    def serving_pods(self):
        """(name, role, pod IP, engine ports) per ready serving pod, sorted.

        The role is the llm-d.ai/role label, None on aggregate deployments.
        """
        # Overlays spell the serving label differently (inference-serving vs
        # inferenceServing), so the runner passes what the overlay's pods
        # carry; the default matches the hyphenated overlays.
        serving_selector = os.environ.get("LIVE_SERVING_SELECTOR", "llm-d.ai/inference-serving=true")
        selector = urllib.parse.quote(
            f"llm-d.ai/model={self.model_label},{serving_selector}", safe=""
        )
        result = self.request(f"/api/v1/namespaces/{self.namespace}/pods?labelSelector={selector}")
        targets = []
        for pod in result["items"]:
            metadata = pod["metadata"]
            status = pod.get("status", {})
            role = metadata.get("labels", {}).get("llm-d.ai/role")
            if role not in {"prefill", "decode", None} or metadata.get("deletionTimestamp"):
                continue
            ready = any(
                condition.get("type") == "Ready" and condition.get("status") == "True"
                for condition in status.get("conditions", [])
            )
            if not ready or not status.get("podIP"):
                raise RuntimeError(f"serving pod is not ready: {metadata['name']}")
            rank_ports = self.engine_targets(pod) or [
                {"port": 8200 if role == "decode" else 8000, "scheme": "http", "prefix": ""}]
            targets.append((metadata["name"], role, status["podIP"], rank_ports))
        if not targets:
            raise RuntimeError(f"no serving pods found for model {self.model_label}")
        return sorted(targets)

    def engine_targets(self, pod):
        """(port, scheme, root path) for each API server the pod's engine serves.

        The engine is the container named `vllm`, or the one whose command runs
        `vllm serve` when an operator generated that container under another
        name. Scheme and root path come from the launch flags: an operator may
        serve TLS under a route prefix where a plain overlay serves neither.
        """
        # Every DP rank serves its own API server port
        # (--data-parallel-multi-port-external-lb), so every rank must be
        # reachable. Decode pods name them vllm-rank* to leave rank* for the
        # routing sidecar's proxy ports; the Qwen overlays name prefill's
        # dp*. Charts declare rank ports for their maximum DP size while
        # only DP_SIZE_LOCAL ranks listen, so the declared tail is cut.
        # Pods that run one engine without rank-named ports fall back to the
        # port their launch flags name.
        targets = []
        for container in pod["spec"]["containers"]:
            # Charts wrap the serve command in a single args script string,
            # so the flag is matched as a substring of the joined launch text.
            launch_text = " ".join([*(container.get("command") or []),
                                    *(container.get("args") or [])])
            if container.get("name") != "vllm" and "vllm serve" not in launch_text:
                continue
            scheme = "https" if "--ssl-certfile" in launch_text else "http"
            prefix = ""
            root_path = re.search(r"--root-path(?:\s+|=)(\S+)", launch_text)
            if root_path:
                prefix = root_path.group(1).rstrip("/")
            ports = sorted(
                container_port["containerPort"]
                for container_port in container.get("ports", [])
                if str(container_port.get("name", "")).startswith(("rank", "vllm-rank", "dp"))
            )
            dp_size = None
            multi_port = "--data-parallel-multi-port-external-lb" in launch_text
            for env in container.get("env", []):
                if env.get("name") == "DP_SIZE_LOCAL" and str(env.get("value", "")).isdigit():
                    dp_size = int(env["value"])
            if ports:
                if dp_size is not None and len(ports) > dp_size:
                    ports = ports[:dp_size]
                if not multi_port:
                    ports = ports[:1]
            else:
                served = re.search(r"--port(?:\s+|=)(\d+)", launch_text)
                if served:
                    ports = [int(served.group(1))]
            targets.extend({"port": port, "scheme": scheme, "prefix": prefix} for port in ports)
        return targets
