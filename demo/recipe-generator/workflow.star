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
}

plan = command(
    name = "plan",
    run = "python3 plan.py",
    emits = {
        "generation": "string",
        "experiments": "list",
        "more": "boolean",
        "stop": "boolean",
        "reason": "string",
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
    depends_on = [plan],
    budget = budget(wall_clock = "4h"),
)

score = command(
    name = "score",
    run = "python3 score.py",
    depends_on = [plan, optional(experiment)],
    join = "passed",
    revise = send_back([plan], rounds = 5),
    emits = {"frontier": "list", "stop": "boolean", "reason": "string", "round": "integer"},
    timeout = "20m",
)

workflow(type = "playbook", tasks = [plan, experiment, score], result = score)
