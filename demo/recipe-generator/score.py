"""Score a batch of campaign results into the frontier and decide whether to continue."""

import json
import os
import sys
from pathlib import Path

from policy import noise_floor, score, should_stop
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


def ingest(state, config, pending, results):
    gpu_hours = float(config.get("gpu_hours_per_campaign", 1.0))
    gpu_cost = float(config.get("gpu_cost_per_hour", 1.0))
    slos = config.get("slos") or []
    noise_samples = max(1, int(config.get("noise_samples", 1)))
    state.setdefault("baseline", {})

    for index, proposal in enumerate(pending):
        result = results[index] if index < len(results) else None
        if result is None:
            measurements, status = [], "missing"
        else:
            measurements = result.get("measurements") or []
            status = result.get("status") or ""
        tuning = proposal.get("tuning") or {}
        island = proposal.get("island", "")
        points = []
        for slo in slos:
            key = f"{island}|{slo['name']}"
            noise = state["noise"].get(key)
            reference = noise["mean"] if noise else None
            point = score(
                measurements,
                tuning,
                slo,
                gpu_hours=gpu_hours,
                gpu_cost=gpu_cost,
                noise=noise,
                reference=reference,
            )
            points.append(point)
            if proposal.get("baseline"):
                state["baseline"].setdefault(key, []).append(point["objective"])
            frontier_key = f"{slo['name']}|{island}"
            current = state["frontier"].get(frontier_key)
            if current is None or point["objective"] > current["objective"]:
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
                "measurements": measurements,
                "points": points,
                "status": status,
            }
        )
        state["gpu_hours"] += gpu_hours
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
    results = results_from_document(doc.get("experiment"))
    pending = state.get("pending") or []
    ingest(state, config, pending, results)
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
