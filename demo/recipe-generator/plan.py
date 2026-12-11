"""Choose the next batch of campaign experiments from the shared registry."""

import json
import os
import sys
import time
from collections import Counter
from pathlib import Path

from state import read_state, write_state

MAX_FANOUT = 8
PENDING_TTL = 5 * 3600


def document():
    return json.loads(Path(os.environ["CRUCIBLE_INPUTS_FILE"]).read_text())


def load_generation(raw):
    if raw.strip().startswith("{"):
        return json.loads(raw)
    return json.loads(Path(raw).read_text())


def initial_state(name, config):
    return {
        "generation": name,
        "config": config,
        "experiments": [],
        "frontier": {},
        "explored": [],
        "noise": {},
        "history": [],
        "gpu_hours": 0.0,
        "iterations": 0,
        "pending": [],
    }


def experiment_string(config, proposal):
    return json.dumps(
        {
            "vllm_ref": config.get("vllm_ref", ""),
            "tuning": proposal.get("tuning") or {},
            "gpus": proposal.get("gpus", 1),
            "role": config.get("vllm_role", "decode"),
            "parallel": proposal.get("parallel"),
        }
    )


def parallel_for(config, slot):
    parallel = config.get("parallel") or {}
    if "overlay" not in parallel or "base_url" not in parallel:
        return None
    return {
        "slot": slot,
        "overlay_path": str(parallel["overlay"]).format(slot=slot),
        "base_url": str(parallel["base_url"]).format(slot=slot),
    }


def plan(config, state):
    pending = state.get("pending") or []
    if pending:
        started = float(state.get("pending_at") or time.time())
        if time.time() - started < PENDING_TTL:
            return [], "a round is already in flight"
        state["pending"] = []
    stop = config.get("stop") or {}
    if state["iterations"] >= int(stop.get("max_iterations", 5)):
        return [], f"iteration cap {stop.get('max_iterations', 5)} reached"
    if state["gpu_hours"] >= float(stop.get("gpu_hours_budget", 100.0)):
        return [], f"gpu-hour budget {stop.get('gpu_hours_budget', 100.0)} reached"

    slots = max(1, min(int((config.get("parallel") or {}).get("slots", 1)), MAX_FANOUT))
    max_parallel = max(1, min(int(config.get("max_parallel", 1)), MAX_FANOUT, slots))
    noise_samples = max(1, int(config.get("noise_samples", 1)))
    base_tuning = dict(config.get("base_tuning") or {})
    islands = config.get("islands") or []
    baseline_counts = Counter(
        experiment["island"]
        for experiment in state["experiments"]
        if experiment.get("baseline") and experiment.get("eligible")
    )

    proposals = []
    for island in islands:
        need = noise_samples - baseline_counts.get(island["name"], 0)
        for _ in range(max(0, need)):
            if len(proposals) >= max_parallel:
                break
            tuning = {**base_tuning, **(island.get("tuning") or {})}
            proposals.append(
                {
                    "island": island["name"],
                    "tuning": tuning,
                    "gpus": island.get("gpus", 1),
                    "parallel": parallel_for(config, len(proposals)),
                    "baseline": True,
                    "axis": None,
                    "value": None,
                }
            )
        if len(proposals) >= max_parallel:
            break
    if proposals:
        return _finish(config, state, proposals, "")

    for island in islands:
        points = [
            point
            for key, point in state["frontier"].items()
            if key.endswith(f"|{island['name']}")
        ]
        if points:
            best = max(points, key=lambda point: point["objective"])
            tuning = dict(best["tuning"])
        else:
            tuning = {**base_tuning, **(island.get("tuning") or {})}
        for axis in config.get("axes") or []:
            for value in axis.get("values") or []:
                key = f"{island['name']}|{axis['name']}|{value!r}"
                if key in state["explored"] or tuning.get(axis["name"]) == value:
                    continue
                candidate = dict(tuning)
                candidate[axis["name"]] = value
                proposals.append(
                    {
                        "island": island["name"],
                        "tuning": candidate,
                        "gpus": island.get("gpus", 1),
                        "parallel": parallel_for(config, len(proposals)),
                        "baseline": False,
                        "axis": axis["name"],
                        "value": value,
                    }
                )
            if len(proposals) >= max_parallel:
                break
        if len(proposals) >= max_parallel:
            break

    if not proposals:
        return [], "every axis value has been tried"
    return _finish(config, state, proposals, "")


def _finish(config, state, proposals, reason):
    for proposal in proposals:
        proposal["instance"] = experiment_string(config, proposal)
    state["pending"] = proposals
    state["pending_at"] = time.time()
    write_state(config["name"], state)
    experiments = [proposal["instance"] for proposal in proposals]
    return experiments, reason


def main():
    params = document().get("params") or {}
    config = load_generation(
        str(params.get("generation", "generation.example.json"))
    )
    name = config.get("name")
    if not isinstance(name, str) or not name:
        sys.exit("generation needs a name")
    state = read_state(name)
    if state is None:
        state = initial_state(name, config)
        state["config"] = config
    experiments, reason = plan(config, state)
    busy = not experiments and bool(state.get("pending"))
    stop = not experiments and not busy
    print(
        json.dumps(
            {
                "generation": name,
                "experiments": experiments,
                "more": bool(experiments),
                "stop": stop,
                "note": reason,
            }
        )
    )


if __name__ == "__main__":
    main()
