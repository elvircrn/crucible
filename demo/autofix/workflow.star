params = {
    "experiment": {
        "type": "string",
        "default": "{}",
        "doc": "the failing experiment, its telemetry and the diagnosis to fix",
    },
}

fix = agent(
    name = "fix",
    prompt = "Propose and justify a patch for the failing experiment in the run inputs.",
    emits = {"patch": "string", "summary": "string", "confidence": "number"},
)

workflow(type = "playbook", tasks = [fix], result = fix)
