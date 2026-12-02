params = {
    "base_url": {
        "type": "string",
        "default": "http://dsv41-pd3p1d-inferencex-align-0-67d05c8f-epp.vllm.svc.cluster.local",
        "doc": "the OpenAI-compatible endpoint to profile; it must be reachable from the run without credentials",
    },
    "model": {
        "type": "string",
        "default": "",
        "doc": "the served model id; empty discovers it from /v1/models",
    },
    "requests": {
        "type": "int",
        "default": 32,
        "min": 1,
        "max": 5000,
        "doc": "measured completion requests",
    },
    "concurrency": {
        "type": "int",
        "default": 4,
        "min": 1,
        "max": 128,
        "doc": "requests in flight at once",
    },
    "max_tokens": {
        "type": "int",
        "default": 64,
        "min": 1,
        "max": 8192,
        "doc": "completion tokens per request",
    },
    "warmup": {
        "type": "int",
        "default": 2,
        "min": 0,
        "max": 100,
        "doc": "unmeasured requests before the timed run",
    },
    "chat": {
        "type": "bool",
        "default": True,
        "doc": "use /v1/chat/completions rather than /v1/completions",
    },
    "request_timeout_seconds": {
        "type": "int",
        "default": 300,
        "min": 30,
        "max": 1800,
        "doc": "per-request timeout; a loaded large model can take minutes to answer even a short completion",
    },
    "profile": {
        "type": "bool",
        "default": True,
        "doc": "start and stop the endpoint's profiler around the timed run when the server exposes it",
    },
    "trace_dir": {
        "type": "string",
        "default": "/tmp/vllm-profile",
        "doc": "the server-side directory the profiler writes traces to; the run reports it for an operator to collect",
    },
}

probe = command(
    name = "probe",
    run = "python3 profile.py probe",
    emits = {"model": "string", "served": "boolean"},
    timeout = "5m",
)

bench = command(
    name = "bench",
    run = "python3 profile.py bench",
    depends_on = [probe],
    emits = {
        "model": "string",
        "output_tps": "number",
        "mean_latency_s": "number",
        "p95_latency_s": "number",
        "output_tokens": "integer",
        "requests": "integer",
        "failures": "integer",
        "wall_s": "number",
        "profiled": "boolean",
        "trace_dir": "string",
        "profile_note": "string",
    },
    timeout = "20m",
)

report = evaluate(
    name = "report",
    run = "python3 profile.py report",
    depends_on = [bench],
    emits = {
        "requests": "integer",
        "failures": "integer",
        "output_tps": "number",
        "mean_latency_s": "number",
        "p95_latency_s": "number",
        "output_tokens": "integer",
        "profiled": "boolean",
        "trace_dir": "string",
    },
    timeout = "2m",
)

html = command(
    name = "html",
    run = "python3 render_report.py",
    depends_on = [report],
    emits = {
        "report_path": "string",
        "bytes": "integer",
        "model": "string",
        "requests": "integer",
        "failures": "integer",
    },
    emits_files = ["report.html"],
    timeout = "5m",
)

workflow(type = "playbook", tasks = [probe, bench, report, html])
