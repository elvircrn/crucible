"""Compare the two runs, emit the delta, and veto the result when it misses the launch's gate."""

import json
import sys

import benchlib as b

doc = b.document()
params = doc["params"]
base = doc["baseline"]
cand = doc["candidate"]
base_tps = float(base["output_tps"])
cand_tps = float(cand["output_tps"])
delta = (cand_tps - base_tps) / base_tps * 100 if base_tps else 0.0
gate = float(params.get("min_delta_pct", 0))
passed = delta >= gate
print(
    f"candidate {delta:+.1f}% output tps vs baseline (gate {gate:+.1f}%): "
    f"{'PASS' if passed else 'FAIL'}",
    file=sys.stderr,
)
print(json.dumps({
    "baseline_output_tps": base_tps,
    "candidate_output_tps": cand_tps,
    "delta_output_tps_pct": round(delta, 1),
    "baseline_mean_latency_s": base["mean_latency_s"],
    "candidate_mean_latency_s": cand["mean_latency_s"],
    "baseline_output_tokens": base["output_tokens"],
    "candidate_output_tokens": cand["output_tokens"],
    "pass": passed,
    "score": round(delta, 1),
}))
