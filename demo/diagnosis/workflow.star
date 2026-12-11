params = {
    "experiment": {
        "type": "string",
        "default": "{}",
        "doc": "the failing experiment and the telemetry to diagnose",
    },
}

diagnose = agent(
    name = "diagnose",
    prompt = "Diagnose the failing experiment in the run inputs.",
    emits = {"diagnosis": "string", "confidence": "number"},
)

workflow(type = "playbook", tasks = [diagnose], result = diagnose)
