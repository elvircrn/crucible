load("@crucible//calls", "playbook")

params = {
    "generation": {
        "type": "string",
        "default": "generation.example.json",
        "doc": "the generation config: a JSON string or a path in this pack's workspace",
    },
    "recipe": {
        "type": "string",
        "default": "campaign/examples/campaign.nvl72-pr-rack3.json",
        "doc": "the campaign-runner recipe every experiment launches",
    },
    "schedule": {
        "type": "string",
        "default": "",
        "doc": "the schedule id to disable once the search stops",
    },
    "eval_recipe": {
        "type": "string",
        "default": "campaign/examples/campaign.nvl72-pr-rack3-eval.json",
        "doc": "the campaign recipe that validates a frontier point with evals",
    },
}

plan = command(
    name = "plan",
    run = "python3 plan.py",
    emits = {
        "generation": "string",
        "round_id": "string",
        "experiments": "list",
        "validations": "list",
        "validate": "boolean",
        "autofixes": "list",
        "diagnoses": "list",
        "fix": "boolean",
        "diagnose": "boolean",
        "more": "boolean",
        "stop": "boolean",
        "note": "string",
    },
    timeout = "5m",
)

validate = call(
    name = "validate",
    target = playbook("campaign-runner"),
    params = {"config": param("eval_recipe"), "experiment": item()},
    over = each(plan.validations, max = 2),
    when = plan.validate,
    required = False,
    budget = budget(wall_clock = "4h"),
)

experiment = call(
    name = "experiment",
    target = playbook("campaign-runner"),
    params = {"config": param("recipe"), "experiment": item()},
    over = each(plan.experiments, max = 8),
    when = plan.more,
    required = False,
    budget = budget(wall_clock = "4h"),
)

autofix = call(
    name = "autofix",
    target = playbook("autofix"),
    params = {"experiment": item()},
    over = each(plan.autofixes, max = 2),
    when = plan.fix,
    required = False,
    budget = budget(wall_clock = "1h"),
)

diagnosis = call(
    name = "diagnosis",
    target = playbook("diagnosis"),
    params = {"experiment": item()},
    over = each(plan.diagnoses, max = 2),
    when = plan.diagnose,
    required = False,
    budget = budget(wall_clock = "1h"),
)

score = command(
    name = "score",
    run = "python3 score.py",
    depends_on = [plan, experiment, validate, autofix, diagnosis],
    join = "passed",
    emits = {"frontier": "list", "stop": "boolean", "note": "string", "round": "integer"},
    emits_files = ["recipe.json"],
    timeout = "20m",
)

workflow(type = "playbook", tasks = [plan, experiment, validate, autofix, diagnosis, score], result = score)
