params = {
    "config": {
        "type": "string",
        "default": "campaign/examples/campaign.qwen3-4b-a100-pirate.json",
        "doc": "the campaign recipe inside the workspace, mounted into the run",
    },
}

validate = command(
    name = "validate",
    run = "sh run-step.sh validate --fresh",
    timeout = "15m",
)

prepare = command(
    name = "prepare",
    run = "sh run-step.sh prepare",
    depends_on = [validate],
    timeout = "30m",
)

submit = command(
    name = "submit",
    run = "sh run-step.sh submit --fresh",
    depends_on = [prepare],
    timeout = "30m",
)

logs = command(
    name = "logs",
    run = "sh logs.sh",
    depends_on = [submit],
    required = False,
)

# The campaign's own report, refreshed every minute while the sweep runs and captured when it
# ends: the run page renders the HTML, trace viewer included.
watch = command(
    name = "watch",
    run = "sh run-step.sh watch-cluster --dest report.html",
    depends_on = [submit],
    required = False,
    emits_files = ["report.html"],
)

traces = command(
    name = "traces",
    run = "sh traces.sh",
    depends_on = [watch],
    required = False,
    emits_files = ["report.html", "traces/manifest.json"],
)

workflow(type = "playbook", tasks = [validate, prepare, submit, logs, watch, traces])
