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
}

plan = command(
    name = "plan",
    run = "python3 plan.py",
    emits = {
        "generation": "string",
        "experiments": "list",
        "more": "boolean",
        "stop": "boolean",
        "note": "string",
    },
    timeout = "5m",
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

score = command(
    name = "score",
    run = "python3 score.py",
    depends_on = [plan, experiment],
    join = "passed",
    emits = {"frontier": "list", "stop": "boolean", "note": "string", "round": "integer"},
    emits_files = ["recipe.json"],
    timeout = "20m",
)

workflow(type = "playbook", tasks = [plan, experiment, score], result = score)
