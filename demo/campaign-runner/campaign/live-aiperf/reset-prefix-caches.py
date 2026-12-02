#!/usr/bin/env python3
"""Reset the prefix cache of every serving pod, aggregate or prefill/decode.

With MAX_CONTEXT_LENGTH set, every engine must serve max_model_len at or
above it before anything resets; an engine that cannot be read is skipped
with a warning. With RESET_EXTERNAL=1 the reset also clears
connector-managed (CPU offload tier) caches. The router consumes vLLM's
AllBlocksCleared event and remains available while engine caches reset.
"""

import json
import os
import time
import urllib.error
import urllib.request

from serving_discovery import ServingDiscovery

NAMESPACE = os.environ["AIPERF_NAMESPACE"]
MODEL_LABEL = os.environ["MODEL_LABEL"]
MAX_CONTEXT_LENGTH = int(os.environ["MAX_CONTEXT_LENGTH"]) if os.environ.get("MAX_CONTEXT_LENGTH") else None
RESET_EXTERNAL = os.environ.get("RESET_EXTERNAL") == "1"

discovery = ServingDiscovery(NAMESPACE, MODEL_LABEL)


def verify_context_length(name, host, port):
    if MAX_CONTEXT_LENGTH is None:
        return True
    url = f"http://{host}:{port}/v1/models"
    last_error = None
    for attempt in range(1, 4):
        try:
            with urllib.request.urlopen(url, timeout=10) as response:
                models = json.load(response).get("data", [])
            short = [f"{entry.get('id')}={entry.get('max_model_len')}" for entry in models
                     if int(entry.get("max_model_len") or 0) < MAX_CONTEXT_LENGTH]
            if short:
                raise RuntimeError(
                    f"{name} serves max_model_len below the {MAX_CONTEXT_LENGTH} benchmark cap: {short}")
            print(f"Context length verified: {name} ({host}:{port})", flush=True)
            return True
        except RuntimeError:
            raise
        except Exception as error:
            last_error = error
        if attempt != 3:
            time.sleep(3)
    # /v1/models is served by the API server alone, so an endpoint that
    # still cannot be read is down; its reset is skipped, not fatal.
    print(f"WARNING: cannot read {url} on {name}: "
          f"{last_error}; skipping its reset", flush=True)
    return False


def reset_target(name, role, address, rank_ports):
    host = f"[{address}]" if ":" in address else address
    for port in rank_ports:
        if not verify_context_length(name, host, port):
            continue
        url = f"http://{host}:{port}/reset_prefix_cache"
        if RESET_EXTERNAL:
            url += "?reset_external=true"
        reset_one(name, role, address, url)


def reset_one(name, role, address, url):
    last_error = None
    # Requests abandoned at stage end keep decoding server-side for minutes
    # after the client has moved on.
    for attempt in range(1, 11):
        try:
            request = urllib.request.Request(url, method="POST")
            with urllib.request.urlopen(request, timeout=60) as response:
                # vLLM answers 200 with {"success": false} while blocks are
                # still held by running requests or KV offload transfers.
                result = json.load(response)
                if result.get("success"):
                    print(f"Reset prefix cache: {name} ({role or 'aggregate'}, {address})", flush=True)
                    return
                last_error = RuntimeError(f"reset refused: {result!r}")
        except Exception as error:
            last_error = error
        if attempt != 10:
            time.sleep(30)
    # A reset the engine still refuses past the budget only degrades the
    # next stage's cache hygiene; the sweep continues instead of failing.
    print(f"WARNING: reset refused on {name} ({role or 'aggregate'}, {address}) "
          f"after 10 attempts: {last_error}; continuing", flush=True)


targets = discovery.serving_pods()
roles = {role for _, role, _, _ in targets}
if roles != {None} and roles != {"prefill", "decode"}:
    raise RuntimeError(f"expected prefill and decode targets, found: {targets!r}")
for target in targets:
    reset_target(*target)
