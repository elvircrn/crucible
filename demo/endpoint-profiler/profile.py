"""Profile an already-running OpenAI-compatible endpoint. It holds no credentials and touches no cluster API."""

import concurrent.futures
import json
import os
import statistics
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path


def document():
    return json.loads(Path(os.environ["CRUCIBLE_INPUTS_FILE"]).read_text())


def http(url, body=None, timeout=120):
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json"} if data is not None else {},
        method="POST" if data is not None else "GET",
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        raw = response.read()
    return json.loads(raw) if raw.strip() else {}


def discover_model(base_url, preferred):
    if preferred:
        return preferred
    models = http(f"{base_url.rstrip('/')}/v1/models", timeout=30)
    for item in models.get("data", []):
        if isinstance(item, dict) and isinstance(item.get("id"), str) and item["id"]:
            return item["id"]
    raise SystemExit("the endpoint served no model id")


def one_request(base_url, model, prompt, max_tokens, chat, timeout):
    if chat:
        path = "/v1/chat/completions"
        body = {
            "model": model,
            "messages": [{"role": "user", "content": prompt}],
            "max_tokens": max_tokens,
            "temperature": 0,
        }
    else:
        path = "/v1/completions"
        body = {"model": model, "prompt": prompt, "max_tokens": max_tokens, "temperature": 0}
    started = time.monotonic()
    reply = http(f"{base_url.rstrip('/')}{path}", body, timeout=timeout)
    elapsed = time.monotonic() - started
    usage = reply.get("usage") or {}
    tokens = usage.get("completion_tokens")
    if not isinstance(tokens, int):
        raise RuntimeError("the endpoint returned no usage.completion_tokens")
    return elapsed, tokens


def probe(params):
    model = discover_model(params["base_url"], params.get("model", "").strip())
    print(json.dumps({"model": model, "served": True}))


def bench(params, doc):
    base_url = params["base_url"]
    model = discover_model(base_url, doc.get("probe", {}).get("model", "").strip())
    prompt = params.get("prompt") or "Write a short story about a robot."
    max_tokens = int(params.get("max_tokens", 64))
    total = int(params.get("requests", 32))
    width = max(1, int(params.get("concurrency", 4)))
    warmup = max(0, int(params.get("warmup", 2)))
    chat = str(params.get("chat", "true")).lower() in ("1", "true", "yes")
    timeout = float(params.get("request_timeout_seconds", 300))
    want_profile = str(params.get("profile", "true")).lower() in ("1", "true", "yes")
    trace_dir = params.get("trace_dir") or "/tmp/vllm-profile"

    profiled = False
    profile_note = ""
    if want_profile:
        try:
            http(f"{base_url.rstrip('/')}/start_profile", {}, timeout=30)
            profiled = True
        except urllib.error.HTTPError as error:
            profile_note = f"start_profile answered {error.code}"
        except Exception as error:
            profile_note = f"start_profile failed: {error}"

    for _ in range(warmup):
        one_request(base_url, model, prompt, max_tokens, chat, timeout)

    latencies = []
    tokens = 0
    failures = []
    started = time.monotonic()
    with concurrent.futures.ThreadPoolExecutor(max_workers=width) as pool:
        futures = [
            pool.submit(one_request, base_url, model, prompt, max_tokens, chat, timeout)
            for _ in range(total)
        ]
        for index, future in enumerate(concurrent.futures.as_completed(futures), start=1):
            try:
                elapsed, produced = future.result()
            except Exception as error:
                failures.append(str(error))
            else:
                latencies.append(elapsed)
                tokens += produced
            if index % max(1, total // 4) == 0:
                print(f"requests {index}/{total}, failures {len(failures)}", flush=True)
    wall = time.monotonic() - started

    if profiled:
        try:
            http(f"{base_url.rstrip('/')}/stop_profile", {}, timeout=30)
        except Exception as error:
            profile_note = f"stop_profile failed: {error}"

    if not latencies:
        print(json.dumps({"failures": len(failures), "first_failure": failures[0]}))
        raise SystemExit("every request failed")

    ordered = sorted(latencies)
    p95 = ordered[min(len(ordered) - 1, int(len(ordered) * 0.95))]
    print(
        json.dumps(
            {
                "model": model,
                "output_tps": round(tokens / wall, 2),
                "mean_latency_s": round(statistics.fmean(latencies), 3),
                "p95_latency_s": round(p95, 3),
                "output_tokens": tokens,
                "requests": len(latencies),
                "failures": len(failures),
                "wall_s": round(wall, 2),
                "profiled": profiled,
                "trace_dir": trace_dir if profiled else "",
                "profile_note": profile_note,
            }
        )
    )


def report(doc):
    bench = doc.get("bench") or {}
    requests = int(bench.get("requests", 0))
    failures = int(bench.get("failures", 0))
    passed = requests > 0 and failures == 0
    print(
        f"{requests} requests, {failures} failures, {bench.get('output_tps')} output tps "
        f"(profiled={bench.get('profiled')})",
        file=sys.stderr,
    )
    print(
        json.dumps(
            {
                "requests": requests,
                "failures": failures,
                "output_tps": bench.get("output_tps"),
                "mean_latency_s": bench.get("mean_latency_s"),
                "p95_latency_s": bench.get("p95_latency_s"),
                "output_tokens": bench.get("output_tokens"),
                "profiled": bool(bench.get("profiled")),
                "trace_dir": bench.get("trace_dir", ""),
                "pass": passed,
                "score": bench.get("output_tps") or 0,
            }
        )
    )


def main():
    if len(sys.argv) != 2 or sys.argv[1] not in ("probe", "bench", "report"):
        raise SystemExit("usage: profile.py probe|bench|report")
    doc = document()
    params = doc["params"]
    action = sys.argv[1]
    if action == "probe":
        probe(params)
    elif action == "bench":
        bench(params, doc)
    else:
        report(doc)


if __name__ == "__main__":
    main()
