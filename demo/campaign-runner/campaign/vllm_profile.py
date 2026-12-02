#!/usr/bin/env python3
"""Bracket one benchmark sample with vLLM profiler sessions.

Runs inside the benchmark Job with the service account's read-only pod
access. Each serving pod exposes one API server port per DP rank, and a
start or stop posted to one rank reaches the others only on builds that
propagate it through the DP coordination step
(VLLM_ENABLE_MULTINODE_PROFILING), so the bracket is posted to every
rank port directly. A start landing on a rank already profiling and a
stop landing on a rank that never started are both successes. A stop's
response blocks while its engine digests the trace, so the stops run
concurrently across every rank port. Any refusal exits nonzero so the
benchmark Job fails instead of recording a silently unprofiled sample.
"""

import json
import os
import ssl
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

from serving_discovery import ServingDiscovery

ROLE = os.environ["VLLM_PROFILE_ROLE"]
PREFIX = os.environ["VLLM_PROFILE_PREFIX"]
MAX_ITERATIONS = int(os.environ["VLLM_PROFILE_MAX_ITERATIONS"]) if os.environ.get("VLLM_PROFILE_MAX_ITERATIONS") else None
DELAY_ITERATIONS = int(os.environ["VLLM_PROFILE_DELAY_ITERATIONS"]) if os.environ.get("VLLM_PROFILE_DELAY_ITERATIONS") else None


def role_targets(discovery):
    pods = discovery.serving_pods()
    if ROLE == "aggregate":
        labeled = [name for name, role, _, _ in pods if role is not None]
        if labeled:
            raise SystemExit(f"VLLM_PROFILE_ROLE=aggregate but pods carry role labels: {labeled}")
        return pods
    targets = [pod for pod in pods if pod[1] == ROLE]
    if not targets:
        served = sorted({role or "aggregate" for _, role, _, _ in pods})
        raise SystemExit(f"no {ROLE} serving pods for model {discovery.model_label} in "
                         f"{discovery.namespace}; the deployment serves: {served}")
    return targets


# A stop's response returns only after its rank has written its trace
# files, and large captures digest for the better part of an hour; the
# runner's PROFILE_TRACE_DIGEST_SECONDS budget carries the same number.
STOP_READ_TIMEOUT_SECONDS = 3600

# An operator-served engine presents its own certificate, which no client in
# the benchmark Job can chain; the bracket only has to reach the engine.
SSL_CONTEXT = ssl.create_default_context()
SSL_CONTEXT.check_hostname = False
SSL_CONTEXT.verify_mode = ssl.CERT_NONE


def engine_post(url, body, *, already_active_is_success, read_timeout=60,
                timeout_is_fatal=False):
    last_error = None
    for attempt in range(1, 11):
        try:
            data = json.dumps(body).encode() if body is not None else None
            headers = {"Content-Type": "application/json"} if body is not None else {}
            request = urllib.request.Request(url, data=data, headers=headers, method="POST")
            with urllib.request.urlopen(request, timeout=read_timeout,
                                        context=SSL_CONTEXT) as response:
                response.read()
                return f"{response.status}"
        except urllib.error.HTTPError as error:
            detail = error.read().decode(errors="replace").strip()
            if already_active_is_success and (error.code == 409 or "already active" in detail.lower()):
                return "already active"
            if error.code == 404:
                raise SystemExit(f"{url} answered 404: the engines must be launched with "
                                 "--profiler-config.profiler torch for the profile routes to exist")
            if error.code != 500:
                raise SystemExit(f"{url} refused the request ({error.code}): {detail}")
            last_error = RuntimeError(f"{error.code}: {detail}")
        except TimeoutError as error:
            if timeout_is_fatal:
                raise SystemExit(f"{url} accepted the request but did not answer within "
                                 f"{read_timeout}s: {error}")
            last_error = error
        except Exception as error:
            last_error = error
        if attempt != 10:
            time.sleep(3)
    raise SystemExit(f"failed to reach {url} after 10 attempts: {last_error}")


def engine_urls(target):
    name, role, address, ports = target
    host = f"[{address}]" if ":" in address else address

    def url(target_port):
        if isinstance(target_port, dict):
            return (f"{target_port.get('scheme', 'http')}://{host}:{target_port['port']}"
                    f"{target_port.get('prefix', '')}")
        return f"http://{host}:{target_port}"

    return name, role, (url(port) for port in ports)


def start(targets):
    body = {"profile_prefix": PREFIX}
    if MAX_ITERATIONS is not None:
        body["max_iterations"] = MAX_ITERATIONS
    if DELAY_ITERATIONS is not None:
        body["delay_iterations"] = DELAY_ITERATIONS
    for target in targets:
        name, role, urls = engine_urls(target)
        ports = list(urls)
        for url in ports:
            engine_post(f"{url}/start_profile", body, already_active_is_success=True)
        print(f"Profiler started on {len(ports)} rank ports: "
              f"{name} ({role or 'aggregate'})", flush=True)


def stop(targets):
    stops = []
    for target in targets:
        name, role, urls = engine_urls(target)
        stops.extend((name, role, url) for url in urls)
    with ThreadPoolExecutor(max_workers=len(stops)) as pool:
        futures = [pool.submit(stop_one, name, role, url) for name, role, url in stops]
        for future in futures:
            future.result()


def stop_one(name, role, url):
    # A read timeout here means the stop was latched and the engine is still
    # writing traces, so a retry cannot help; fail naming the budget instead.
    engine_post(f"{url}/stop_profile", None, already_active_is_success=False,
                read_timeout=STOP_READ_TIMEOUT_SECONDS, timeout_is_fatal=True)
    print(f"Profiler stopped: {name} ({role or 'aggregate'}, {url})", flush=True)


def main():
    action = sys.argv[1] if len(sys.argv) > 1 else ""
    discovery = ServingDiscovery(os.environ["VLLM_PROFILE_NAMESPACE"], os.environ["VLLM_PROFILE_MODEL_LABEL"])
    targets = role_targets(discovery)
    if action == "start":
        start(targets)
    elif action == "stop":
        stop(targets)
    else:
        raise SystemExit(f"usage: {sys.argv[0]} start|stop")


if __name__ == "__main__":
    main()
