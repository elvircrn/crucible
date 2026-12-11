"""Score a batch of campaign results into the frontier and decide whether to continue."""

import json
import os
import sys
from pathlib import Path

from policy import eval_passes, noise_floor, score, should_stop
from state import read_state, write_state

MAX_EXPERIMENTS = 200


def document():
    return json.loads(Path(os.environ["CRUCIBLE_INPUTS_FILE"]).read_text())


def load_generation(raw):
    if raw.strip().startswith("{"):
        return json.loads(raw)
    return json.loads(Path(raw).read_text())


def result_value(result):
    if not isinstance(result, dict):
        return None
    if "measurements" in result:
        return result
    nested = result.get("output")
    return nested if isinstance(nested, dict) else None


def instance_outputs(document):
    raw = document.get("experiment")
    if isinstance(raw, dict) and isinstance(raw.get("outputs"), dict):
        return raw["outputs"]
    return None


def results_from_document(raw):
    if isinstance(raw, list):
        return [result_value(item) for item in raw]
    if isinstance(raw, dict):
        if "measurements" in raw:
            return [raw]
        for key in ("runs", "experiments", "results"):
            if isinstance(raw.get(key), list):
                return [result_value(item) for item in raw[key]]
        if isinstance(raw.get("outputs"), dict):
            return [result_value(item) for item in raw["outputs"].values()]
        return [result_value(item) for item in raw.values()]
    return []


def measured_gpu_hours(result, config):
    value = (result or {}).get("gpu_hours")
    if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
        return float(value)
    return float(config.get("gpu_hours_per_campaign", 1.0))


def ingest(state, config, pending, outputs, results):
    gpu_cost = float(config.get("gpu_cost_per_hour", 1.0))
    slos = config.get("slos") or []
    noise_samples = max(1, int(config.get("noise_samples", 1)))
    state.setdefault("baseline", {})
    state.setdefault("noise", {})

    for index, proposal in enumerate(pending):
        instance = proposal.get("instance") or ""
        if outputs is not None:
            result = result_value(outputs.get(instance))
        else:
            result = results[index] if index < len(results) else None
        if result is None:
            measurements, status, evals = [], "missing", []
        else:
            measurements = result.get("measurements") or []
            status = result.get("status") or ""
            evals = result.get("evals") or []
        eligible = status == "completed" and eval_passes(evals, config) and bool(measurements)
        tuning = proposal.get("tuning") or {}
        island = proposal.get("island", "")
        gpus = int(proposal.get("gpus") or 1)
        hours = measured_gpu_hours(result, config)
        points = []
        for slo in slos:
            key = f"{island}|{slo['name']}"
            noise = state["noise"].get(key)
            reference = noise["mean"] if noise else None
            point = score(
                measurements,
                tuning,
                slo,
                gpus=gpus,
                gpu_cost=gpu_cost,
                eligible=eligible,
                noise=noise,
                reference=reference,
            )
            points.append(point)
            if proposal.get("baseline") and eligible:
                state["baseline"].setdefault(key, []).append(point["objective"])
            frontier_key = f"{slo['name']}|{island}"
            current = state["frontier"].get(frontier_key)
            improves = current is None or point["objective"] > current["objective"]
            trusted = proposal.get("baseline") or point["clears_noise"]
            if eligible and point["objective"] > 0 and improves and trusted:
                state["frontier"][frontier_key] = {
                    "slo": slo["name"],
                    "island": island,
                    "objective": point["objective"],
                    "tuning": tuning,
                    "flags": point["flags"],
                    "goodput": point["goodput"],
                    "clears_noise": point["clears_noise"],
                }
        state["experiments"].append(
            {
                "campaign": result.get("campaign_id", "") if result else "",
                "island": island,
                "tuning": tuning,
                "baseline": bool(proposal.get("baseline")),
                "eligible": eligible,
                "measurements": measurements,
                "evals": evals,
                "points": points,
                "status": status,
                "gpu_hours": hours,
            }
        )
        state["gpu_hours"] += hours
        if proposal.get("axis"):
            key = f"{island}|{proposal['axis']}|{proposal.get('value')!r}"
            if key not in state["explored"]:
                state["explored"].append(key)

    for key, values in state["baseline"].items():
        if len(values) >= noise_samples:
            state["noise"][key] = noise_floor(values)
    state["experiments"] = state["experiments"][-MAX_EXPERIMENTS:]
    state["pending"] = []


def main():
    doc = document()
    params = doc.get("params") or {}
    config = load_generation(str(params.get("generation", "generation.example.json")))
    name = config["name"]
    state = read_state(name)
    if state is None:
        sys.exit(f"no generation state for {name}; run the plan first")
    plan = doc.get("plan") or {}
    if not plan.get("more", True) and not plan.get("stop", False):
        print(
            json.dumps(
                {
                    "frontier": list(state["frontier"].values()),
                    "stop": False,
                    "note": plan.get("note") or "",
                    "round": state["iterations"],
                }
            )
        )
        return
    outputs = instance_outputs(doc)
    results = [] if outputs is not None else results_from_document(doc.get("experiment"))
    pending = state.get("pending") or []
    ingest(state, config, pending, outputs, results)
    if pending:
        state["iterations"] = int(state.get("iterations", 0)) + 1
        state["history"].append(
            max((point["objective"] for point in state["frontier"].values()), default=0.0)
        )

    if plan.get("stop"):
        stop, reason = True, plan.get("note") or "search exhausted"
    else:
        stop, reason = should_stop(
            state["history"],
            gpu_hours=state["gpu_hours"],
            iterations=state["iterations"],
            policy=config.get("stop") or {},
        )
    write_state(name, state)
    frontier = list(state["frontier"].values())
    print(
        json.dumps(
            {
                "frontier": frontier,
                "stop": stop,
                "note": reason,
                "round": state["iterations"],
            }
        )
    )


if __name__ == "__main__":
    main()
