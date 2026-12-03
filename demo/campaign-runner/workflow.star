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
}

submit = command(
    name = "submit",
    run = "python3 nvl72-job.py submit",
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
    emits = {"campaign_id": "string", "report_path": "string", "bytes": "integer"},
    emits_files = ["report.html"],
    timeout = "1h",
)

workflow(type = "playbook", tasks = [submit, watch, report])
