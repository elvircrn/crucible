"""Serve the model once on the stock image and once in front of the artifact, and emit each run."""

import json
import sys

import benchlib as b

if len(sys.argv) != 2 or sys.argv[1] not in ("baseline", "candidate"):
    sys.exit("usage: bench.py baseline|candidate")

which = sys.argv[1]
doc = b.document()
params = doc["params"]
tag = doc["materialize"]["artifact_tag"]
subpath = "" if which == "baseline" else doc["materialize"]["artifact_subpath"]
name = f"vllm-bench-{which}-{tag}-{b.run_suffix()}"

result = b.run_bench(name, subpath, params, b.namespace(), which)
print(json.dumps({
    "output_tps": result["output_tps"],
    "mean_latency_s": result["mean_latency_s"],
    "output_tokens": result["output_tokens"],
    "wall_s": result["wall_s"],
    "requests": result["requests"],
}))
