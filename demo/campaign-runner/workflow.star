params = {
    "config": {
        "type": "string",
        "default": "campaign/examples/campaign.nvl72-smoke.json",
        "doc": "the campaign recipe inside the workspace",
    },
    "dataset": {
        "type": "string",
        "default": "sharegpt",
        "doc": "the aiperf public dataset; the served model's context must admit its traces",
    },
    "min_duration": {
        "type": "string",
        "default": "300",
        "doc": "the shortest aiperf sample the runner accepts; lower it only for smoke runs",
    },
    "vllm_ref": {
        "type": "string",
        "default": "",
        "doc": "the vllm ref to build through buildit; empty uses the recipe's vllm_image",
    },
    "vllm_repo": {
        "type": "string",
        "default": "https://github.com/vllm-project/vllm.git",
        "doc": "the git URL vllm_ref lives in: upstream or a fork",
    },
    "base_image": {
        "type": "string",
        "default": "elvir-buildit-registry.vllm.svc:5000/buildit:loop-ee6b0d0d95a816bf-buildit-0c9bfabb5745ae02",
        "doc": "the compiled vLLM tree the build layers on",
    },
    "base_sha": {
        "type": "string",
        "default": "2f459ea8c1355bcb8428dc7544d87700c2cb3fde",
        "doc": "the commit the base image was built from",
    },
    "mode": {
        "type": "string",
        "default": "build",
        "doc": "build: recompile the diff on the base; image: full-tree layer; layer: apply the diff in the base",
    },
    "arch_list": {
        "type": "string",
        "default": "10.0",
        "doc": "TORCH_CUDA_ARCH_LIST for the compile; it must match the base image's",
    },
    "max_jobs": {
        "type": "int",
        "default": 24,
        "min": 1,
        "max": 96,
        "doc": "compile parallelism",
    },
    "build_timeout": {
        "type": "int",
        "default": 3600,
        "min": 300,
        "max": 7200,
        "doc": "buildit build timeout in seconds",
    },
    "experiment": {
        "type": "string",
        "default": "{}",
        "doc": "a JSON object of build and overlay overrides for one mapped experiment",
    },
}

build = command(
    name = "build",
    run = "python3 build.py",
    emits = ["image", "artifact", "artifact_digest", "vllm_sha", "seconds", "patch_files", "bench"],
    timeout = "210m",
)

submit = command(
    name = "submit",
    run = "python3 nvl72-job.py submit",
    depends_on = [build],
    emits = {"campaign_id": "string", "job": "string", "namespace": "string"},
    timeout = "10m",
)

watch = command(
    name = "watch",
    run = "python3 nvl72-job.py watch",
    depends_on = [submit],
    required = False,
    emits = {"campaign_id": "string", "status": "string"},
    timeout = "4h",
)

report = command(
    name = "report",
    run = "python3 nvl72-job.py report",
    depends_on = [watch],
    join = "passed",
    emits = {
        "campaign_id": "string",
        "report_path": "string",
        "summary_path": "string",
        "measurements": "list",
        "evals": "list",
        "gpu_hours": "number",
        "vllm": "object",
        "status": "string",
        "bytes": "integer",
    },
    emits_files = ["report.html", "summary.json"],
    timeout = "1h",
)

workflow(type = "playbook", tasks = [build, submit, watch, report], result = report)
