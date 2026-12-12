"""Choose the next batch of experiments from the shared registry."""

import json
import os
import sys
import time
from collections import Counter
from pathlib import Path

from policy import candidate_key
from state import read_state, write_state

MAX_FANOUT = 8
PENDING_TTL = 900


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
        "trials": {},
        "screens": {},
        "validated": {},
        "noise": {},
        "history": [],
        "gpu_hours": 0.0,
        "iterations": 0,
        "pending": [],
    }


def workload_payload(workload):
    return {
        "i": int(workload.get("isl", 1024)),
        "o": int(workload.get("osl", 512)),
        "c": int(workload.get("concurrency", 8)),
        "d": int(workload.get("duration_seconds", 20)),
        "m": int(workload.get("warmup_seconds", 20)),
    }


def experiment_string(config, proposal):
    screen = config.get("screen") or {}
    payload = {
        "ref": config.get("vllm_ref", ""),
        "t": proposal.get("tuning") or {},
        "g": proposal.get("gpus", 1),
        "r": config.get("vllm_role", "decode"),
        "s": proposal.get("slot"),
        "i": proposal.get("island", ""),
        "w": proposal.get("w") or [],
        "sc": proposal.get("mode") == "screen",
    }
    if payload["sc"]:
        payload["sd"] = int(screen.get("duration_seconds", 5))
        payload["sm"] = int(screen.get("warmup_seconds", 5))
    if proposal.get("mode") == "validate":
        payload["ev"] = True
    return json.dumps(payload)


def validation_proposals(config, state, islands):
    tasks = (config.get("eval") or {}).get("tasks") or []
    if not tasks:
        return []
    validated = state.get("validated") or {}
    by_name = {island["name"]: island for island in islands}
    workloads = {
        workload["name"]: workload for workload in (config.get("workloads") or [])
    }
    proposals = []
    seen = set()
    slot_use = {}
    for point in state["frontier"].values():
        island = by_name.get(point.get("island"))
        workload = workloads.get(point.get("workload"))
        if island is None or workload is None:
            continue
        key = candidate_key(island["name"], workload["name"], point.get("tuning") or {})
        if key in validated or key in seen:
            continue
        seen.add(key)
        slots = island.get("slots") or [0]
        index = slot_use.get(island["name"], 0)
        if index >= len(slots):
            continue
        slot_use[island["name"]] = index + 1
        proposal = {
            "island": island["name"],
            "workload": workload["name"],
            "tuning": point.get("tuning") or {},
            "gpus": int(island.get("gpus", 1)),
            "slot": slots[index],
            "baseline": False,
            "axis": None,
            "value": None,
            "mode": "validate",
            "w": workload_payload(workload),
        }
        proposal["instance"] = experiment_string(config, proposal)
        proposals.append(proposal)
        if len(proposals) >= 2:
            break
    return proposals


def plan(config, state):
    pending = state.get("pending") or []
    if pending:
        started = float(state.get("pending_at") or time.time())
        if time.time() - started < PENDING_TTL:
            return [], [], "a round is already in flight"
        state["pending"] = []
    stop = config.get("stop") or {}
    islands = [island for island in config.get("islands") or [] if island.get("slots")]
    workloads = config.get("workloads") or []
    capped = None
    if state["iterations"] >= int(stop.get("max_iterations", 10)):
        capped = f"iteration cap {stop.get('max_iterations', 10)} reached"
    elif state["gpu_hours"] >= float(stop.get("gpu_hours_budget", 100.0)):
        capped = f"gpu-hour budget {stop.get('gpu_hours_budget', 100.0)} reached"
    if capped:
        validations = validation_proposals(config, state, islands)
        if validations:
            state["pending"] = validations
            state["pending_at"] = time.time()
            write_state(config["name"], state)
            return [], [proposal["instance"] for proposal in validations], capped
        return [], [], capped
    budget = max(1, int((config.get("parallel") or {}).get("gpus", 1)))
    noise_samples = max(1, int(config.get("noise_samples", 1)))
    base_tuning = dict(config.get("base_tuning") or {})
    screen = config.get("screen") or {}
    screen_islands = set(screen.get("islands") or [])
    explored = set(state.get("explored") or [])
    screens = state.get("screens") or {}
    state.setdefault("screens", screens)

    baseline_counts = Counter(
        f"{experiment['island']}|{experiment['workload']}"
        for experiment in state["experiments"]
        if experiment.get("baseline") and experiment.get("eligible")
    )

    proposals = []
    used = {"gpus": 0}
    slot_use = {}

    def add(island, workload, tuning, *, baseline, mode, axis=None, value=None):
        gpus = int(island.get("gpus", 1))
        if used["gpus"] + gpus > budget:
            return False
        slots = island.get("slots") or []
        index = slot_use.get(island["name"], 0)
        if index >= len(slots):
            return False
        slot_use[island["name"]] = index + 1
        proposal = {
            "island": island["name"],
            "workload": workload["name"],
            "tuning": tuning,
            "gpus": gpus,
            "slot": slots[index],
            "baseline": baseline,
            "axis": axis,
            "value": value,
            "mode": mode,
            "w": workload_payload(workload),
        }
        proposal["instance"] = experiment_string(config, proposal)
        proposals.append(proposal)
        used["gpus"] += gpus
        return True

    for island in islands:
        for workload in workloads:
            need = noise_samples - baseline_counts.get(f"{island['name']}|{workload['name']}", 0)
            for _ in range(max(0, need)):
                tuning = {**base_tuning, **(island.get("tuning") or {})}
                if not add(island, workload, tuning, baseline=True, mode="sweep"):
                    break
    if proposals:
        return _finish(config, state, proposals, "")

    for island in islands:
        for workload in workloads:
            points = [
                point
                for key, point in state["frontier"].items()
                if key.endswith(f"|{island['name']}|{workload['name']}")
            ]
            if points:
                tuning = dict(max(points, key=lambda point: point["objective"])["tuning"])
            else:
                tuning = {**base_tuning, **(island.get("tuning") or {})}
            for axis in config.get("axes") or []:
                for value in axis.get("values") or []:
                    axis_key = f"{island['name']}|{workload['name']}|{axis['name']}|{value!r}"
                    if axis_key in explored:
                        continue
                    candidate = dict(tuning)
                    candidate[axis["name"]] = value
                    key = candidate_key(island["name"], workload["name"], candidate)
                    if key in explored:
                        continue
                    mode = "sweep"
                    if island["name"] in screen_islands and key not in screens:
                        mode = "screen"
                    if not add(island, workload, candidate, baseline=False, mode=mode,
                               axis=axis["name"], value=value):
                        break
                if used["gpus"] >= budget:
                    break
            if used["gpus"] >= budget:
                break
        if used["gpus"] >= budget:
            break

    if not proposals:
        validations = validation_proposals(config, state, islands)
        if validations:
            state["pending"] = validations
            state["pending_at"] = time.time()
            write_state(config["name"], state)
            return [], [proposal["instance"] for proposal in validations], ""
        return [], [], "every axis value has been tried"
    return _finish(config, state, proposals, "")


def _finish(config, state, proposals, reason):
    state["pending"] = proposals
    state["pending_at"] = time.time()
    write_state(config["name"], state)
    experiments = [proposal["instance"] for proposal in proposals]
    return experiments, [], reason


def main():
    params = document().get("params") or {}
    config = load_generation(str(params.get("generation", "generation.example.json")))
    name = config.get("name")
    if not isinstance(name, str) or not name:
        sys.exit("generation needs a name")
    state = read_state(name)
    if state is None:
        state = initial_state(name, config)
        state["config"] = config
    experiments, validations, reason = plan(config, state)
    busy = not experiments and not validations and bool(state.get("pending"))
    stop = not experiments and not validations and not busy
    print(
        json.dumps(
            {
                "generation": name,
                "experiments": experiments,
                "validations": validations,
                "validate": bool(validations),
                "autofixes": [],
                "diagnoses": [],
                "fix": False,
                "diagnose": False,
                "more": bool(experiments),
                "stop": stop,
                "note": reason,
            }
        )
    )


if __name__ == "__main__":
    main()
