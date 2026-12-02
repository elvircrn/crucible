params = {
    "artifact": {
        "type": "string",
        "default": "",
        "doc": "an artifact blob URL from a vllm-pr-build or vllm-iter run whose tree matches base_image; empty builds vllm_ref",
    },
    "vllm_ref": {
        "type": "string",
        "default": "2f459ea8c1355bcb8428dc7544d87700c2cb3fde",
        "doc": "the kernel modification to compare: branch, tag, sha, or refs/pull/N/head",
    },
    "base_image": {
        "type": "string",
        "default": "docker.io/vllm/vllm-openai:v0.34.0@sha256:e40eb98263fa13418dda684147d73e8ec4a2b0e056a37e955dc189cd1b11dd16",
        "doc": "the release image both sides run on; the modification must compile against its torch, and the nodes must be able to pull it",
    },
    "artifacts_pvc": {
        "type": "string",
        "default": "lustre-pvc-vllm",
        "doc": "the ReadWriteMany volume artifacts are materialized onto and benchmark pods mount read-only",
    },
    "model": {
        "type": "string",
        "default": "Qwen/Qwen2.5-0.5B-Instruct",
        "doc": "the model both sides serve; small keeps the download and boot quick",
    },
    "requests": {
        "type": "int",
        "default": 24,
        "min": 1,
        "max": 1000,
        "doc": "completion requests each side serves",
    },
    "max_tokens": {
        "type": "int",
        "default": 128,
        "min": 1,
        "max": 4096,
        "doc": "completion tokens per request",
    },
    "build_timeout": {
        "type": "int",
        "default": 3600,
        "min": 300,
        "max": 3600,
        "doc": "buildit build timeout in seconds",
    },
    "min_delta_pct": {
        "type": "number",
        "default": -100.0,
        "min": -100.0,
        "max": 100.0,
        "doc": "the run is valid only when the candidate's output tok/s is at least this much above the baseline's; the default accepts any result, and 0 requires no regression",
    },
}

build = command(
    name = "build",
    run = "python3 build.py",
    emits = {
        "artifact": "string",
        "vllm_sha": "string",
        "build_id": "string",
        "build_seconds": "integer",
    },
    timeout = "60m",
)

materialize = command(
    name = "materialize",
    run = "python3 materialize.py",
    depends_on = [build],
    emits = {"artifact_subpath": "string", "artifact_tag": "string"},
    timeout = "20m",
)

baseline = command(
    name = "baseline",
    run = "python3 bench.py baseline",
    depends_on = [materialize],
    emits = {
        "output_tps": "number",
        "mean_latency_s": "number",
        "output_tokens": "integer",
        "wall_s": "number",
        "requests": "integer",
    },
    timeout = "50m",
)

candidate = command(
    name = "candidate",
    run = "python3 bench.py candidate",
    depends_on = [baseline, materialize],
    emits = {
        "output_tps": "number",
        "mean_latency_s": "number",
        "output_tokens": "integer",
        "wall_s": "number",
        "requests": "integer",
    },
    timeout = "50m",
)

report = evaluate(
    name = "report",
    run = "python3 report.py",
    depends_on = [baseline, candidate],
    emits = {
        "baseline_output_tps": "number",
        "candidate_output_tps": "number",
        "delta_output_tps_pct": "number",
        "baseline_mean_latency_s": "number",
        "candidate_mean_latency_s": "number",
        "baseline_output_tokens": "integer",
        "candidate_output_tokens": "integer",
    },
    timeout = "5m",
)

workflow(type = "playbook", tasks = [build, materialize, baseline, candidate, report])
