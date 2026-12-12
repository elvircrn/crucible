"""Score a batch of campaign results into the registry and decide whether to continue."""

import json
import os
import statistics
import sys
import urllib.request
from pathlib import Path

from policy import (
    candidate_key,
    clears_noise,
    eval_passes,
    noise_floor,
    score,
    should_stop,
    telemetry_ok,
    vllm_ok,
)
from state import read_state, write_state

MAX_EXPERIMENTS = 500
SA = Path("/var/run/secrets/kubernetes.io/serviceaccount")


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
    merged = {}
    for name in ("experiment", "validate"):
        raw = document.get(name)
        if isinstance(raw, dict) and isinstance(raw.get("outputs"), dict):
            merged.update(raw["outputs"])
    return merged or None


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


def serve_args(tuning):
    args = []
    for name, value in tuning.items():
        flag = "--" + str(name).replace("_", "-")
        if isinstance(value, bool):
            if value:
                args.append(flag)
            continue
        args.append(f"{flag}={value}")
    return args


def write_recipe(name, config, state):
    recipe = {
        "generation": name,
        "vllm_ref": config.get("vllm_ref", ""),
        "frontier": [
            {
                "slo": point["slo"],
                "island": point["island"],
                "workload": point["workload"],
                "tuning": point["tuning"],
                "objective": point["objective"],
                "goodput": point["goodput"],
                "clears_noise": point["clears_noise"],
                "serve_args": serve_args(point["tuning"]),
                "validated": candidate_key(
                    point["island"], point["workload"], point["tuning"]
                )
                in (state.get("validated") or {}),
            }
            for point in state["frontier"].values()
        ],
        "gpu_hours": state["gpu_hours"],
        "iterations": state["iterations"],
    }
    Path("recipe.json").write_text(json.dumps(recipe, indent=2) + "\n")


def stop_schedule(schedule_id):
    if not schedule_id:
        return
    namespace = (SA / "namespace").read_text().strip()
    url = f"http://elvir-crucible-ht-api.{namespace}.svc:8080/api/schedules/{schedule_id}"
    try:
        with urllib.request.urlopen(url, timeout=10) as response:
            current = json.loads(response.read())
        body = {
            "playbook": current["playbook"],
            "target_kind": current["target_kind"],
            "params": current.get("params") or {},
            "max_cost": current["max_cost"],
            "max_time": current["max_time"],
            "cron_expr": current["cron_expr"],
            "tz": current.get("tz") or "UTC",
            "schema_digest": current.get("schema_digest"),
            "enabled": False,
        }
        request = urllib.request.Request(
            url,
            data=json.dumps(body).encode(),
            method="PUT",
            headers={"Content-Type": "application/json"},
        )
        urllib.request.urlopen(request, timeout=10)
    except (OSError, ValueError, KeyError) as error:
        print(f"warning: could not disable schedule {schedule_id}: {error}", file=sys.stderr)


def ingest(state, config, pending, outputs, results):
    gpu_cost = float(config.get("gpu_cost_per_hour", 1.0))
    slos = config.get("slos") or []
    noise_samples = max(1, int(config.get("noise_samples", 1)))
    confirm_trials = max(1, int(config.get("confirm_trials", 1)))
    screen = config.get("screen") or {}
    min_ratio = float(screen.get("min_ratio", 0.9))
    state.setdefault("baseline", {})
    state.setdefault("noise", {})
    state.setdefault("trials", {})
    state.setdefault("screens", {})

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
        mode = proposal.get("mode") or "sweep"
        vllm = (result or {}).get("vllm") or {}
        eval_ok = eval_passes(evals, config) if mode == "validate" else True
        eligible = (
            status == "completed"
            and eval_ok
            and telemetry_ok(measurements)
            and vllm_ok(vllm)
            and bool(measurements)
        )
        tuning = proposal.get("tuning") or {}
        island = proposal.get("island", "")
        workload = proposal.get("workload", "")
        mode = proposal.get("mode") or "sweep"
        gpus = int(proposal.get("gpus") or 1)
        hours = measured_gpu_hours(result, config)
        per_slo = {}
        points = []
        for slo in slos:
            key = f"{island}|{workload}|{slo['name']}"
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
            per_slo[slo["name"]] = point
            if proposal.get("baseline") and eligible:
                state["baseline"].setdefault(key, []).append(point["objective"])
                frontier_key = f"{slo['name']}|{island}|{workload}"
                current = state["frontier"].get(frontier_key)
                if point["objective"] > 0 and (
                    current is None or point["objective"] > current["objective"]
                ):
                    state["frontier"][frontier_key] = {
                        "slo": slo["name"],
                        "island": island,
                        "workload": workload,
                        "objective": point["objective"],
                        "tuning": tuning,
                        "flags": point["flags"],
                        "goodput": point["goodput"],
                        "clears_noise": point["clears_noise"],
                    }
        candidate = candidate_key(island, workload, tuning)
        if mode == "validate":
            if status == "completed":
                state.setdefault("validated", {})[candidate] = {
                    "evals": evals,
                    "status": status,
                    "eligible": eligible and eval_passes(evals, config),
                }
        elif mode == "screen":
            if eligible:
                state["screens"][candidate] = {
                    "objectives": {name: point["objective"] for name, point in per_slo.items()}
                }
                ratios = []
                for name, point in per_slo.items():
                    noise = state["noise"].get(f"{island}|{workload}|{name}")
                    if noise and noise["mean"] > 0 and not proposal.get("baseline"):
                        ratios.append(point["objective"] / noise["mean"])
                if ratios and max(ratios) < min_ratio:
                    state["explored"].append(candidate)
                    axis = proposal.get("axis")
                    if axis:
                        state["explored"].append(
                            f"{island}|{workload}|{axis}|{proposal.get('value')!r}"
                        )
        elif not proposal.get("baseline"):
            trial = state["trials"].setdefault(
                candidate,
                {
                    "tuning": tuning,
                    "island": island,
                    "workload": workload,
                    "axis": proposal.get("axis"),
                    "value": proposal.get("value"),
                    "runs": [],
                },
            )
            trial["runs"].append(
                {
                    "eligible": eligible,
                    "objectives": {name: point["objective"] for name, point in per_slo.items()},
                    "goodput": {name: point["goodput"] for name, point in per_slo.items()},
                }
            )
        state["experiments"].append(
            {
                "campaign": result.get("campaign_id", "") if result else "",
                "island": island,
                "workload": workload,
                "mode": mode,
                "tuning": tuning,
                "baseline": bool(proposal.get("baseline")),
                "eligible": eligible,
                "measurements": measurements,
                "evals": evals,
                "vllm": vllm,
                "points": points,
                "status": status,
                "gpu_hours": hours,
            }
        )
        state["gpu_hours"] += hours

    for key, values in state["baseline"].items():
        if len(values) >= noise_samples:
            state["noise"][key] = noise_floor(values)
    decide_trials(state, slos, confirm_trials)
    state["experiments"] = state["experiments"][-MAX_EXPERIMENTS:]
    state["pending"] = []


def decide_trials(state, slos, confirm_trials):
    for key, trial in list(state["trials"].items()):
        if key in state["explored"]:
            continue
        runs = trial.get("runs") or []
        eligible = [run for run in runs if run.get("eligible")]
        if len(eligible) < confirm_trials:
            if len(runs) >= confirm_trials + 1:
                state["explored"].append(key)
            continue
        decided = True
        for slo in slos:
            name = slo["name"]
            values = [
                float(run["objectives"][name])
                for run in eligible
                if name in (run.get("objectives") or {})
            ]
            if len(values) < confirm_trials:
                decided = False
                continue
            noise_key = f"{trial['island']}|{trial['workload']}|{name}"
            noise = state["noise"].get(noise_key)
            reference = noise["mean"] if noise else None
            if reference is None:
                decided = False
                continue
            mean = statistics.fmean(values)
            if not clears_noise(mean, reference, noise):
                continue
            frontier_key = f"{name}|{trial['island']}|{trial['workload']}"
            current = state["frontier"].get(frontier_key)
            if current is None or mean > current["objective"]:
                goodput = statistics.fmean(
                    float(run["goodput"][name])
                    for run in eligible
                    if name in (run.get("goodput") or {})
                )
                state["frontier"][frontier_key] = {
                    "slo": name,
                    "island": trial["island"],
                    "workload": trial["workload"],
                    "objective": mean,
                    "tuning": trial["tuning"],
                    "flags": len(trial["tuning"]),
                    "goodput": goodput,
                    "clears_noise": True,
                }
        if decided:
            state["explored"].append(key)
            axis = trial.get("axis")
            if axis:
                axis_key = (
                    f"{trial['island']}|{trial['workload']}|{axis}|{trial.get('value')!r}"
                )
                if axis_key not in state["explored"]:
                    state["explored"].append(axis_key)


def main():
    doc = document()
    params = doc.get("params") or {}
    config = load_generation(str(params.get("generation", "generation.example.json")))
    name = config["name"]
    state = read_state(name)
    if state is None:
        sys.exit(f"no generation state for {name}; run the plan first")
    plan = doc.get("plan") or {}
    if (
        not plan.get("more", True)
        and not plan.get("stop", False)
        and not plan.get("validate", False)
    ):
        write_recipe(name, config, state)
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

    undecided = any(
        key not in state["explored"] for key in (state.get("trials") or {})
    )
    tested = (not undecided) and any(
        proposal.get("mode") == "sweep" and not proposal.get("baseline")
        for proposal in pending
    )
    eval_tasks = (config.get("eval") or {}).get("tasks") or []
    unvalidated = bool(eval_tasks) and any(
        candidate_key(point["island"], point["workload"], point["tuning"])
        not in (state.get("validated") or {})
        for point in state["frontier"].values()
    )
    if unvalidated:
        stop, reason = False, "awaiting eval validation"
    elif plan.get("stop"):
        stop, reason = True, plan.get("note") or "search exhausted"
    elif not tested:
        stop, reason = False, ""
    else:
        stop, reason = should_stop(
            state["history"],
            gpu_hours=state["gpu_hours"],
            iterations=state["iterations"],
            policy=config.get("stop") or {},
        )
    write_state(name, state)
    write_recipe(name, config, state)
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
    if stop:
        stop_schedule(str(params.get("schedule") or ""))


if __name__ == "__main__":
    main()
