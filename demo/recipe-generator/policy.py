"""The generation's objective, noise floor, Occam penalty and stopping rule."""

import json
import statistics

PENALTY_PER_FLAG = 0.005
MAX_PENALTY = 0.10
NOISE_SIGMAS = 2.0


def candidate_key(island, workload, tuning):
    return f"{island}|{workload}|{json.dumps(tuning, sort_keys=True)}"


def passes(measurement, slo):
    return (
        measurement["p99_ttft_ms"] <= slo["p99_ttft_ms"]
        and measurement["p99_tpot_ms"] <= slo["p99_tpot_ms"]
    )


def goodput(measurements, slo):
    passing = [
        measurement["output_tps"]
        for measurement in measurements
        if passes(measurement, slo)
    ]
    return max(passing, default=0.0)


def changed_flags(tuning):
    return len(tuning)


def occam_penalty(flags):
    return min(MAX_PENALTY, flags * PENALTY_PER_FLAG)


def eval_passes(evals, config):
    gate = config.get("eval") or {}
    tasks = gate.get("tasks") or []
    if not tasks:
        return True
    minimum = float(gate.get("min_accuracy", 0.0))
    seen = {row.get("task"): row for row in evals or []}
    for task in tasks:
        row = seen.get(task)
        if row is None or float(row.get("accuracy") or 0.0) < minimum:
            return False
    return True


def telemetry_ok(measurements):
    for row in measurements or []:
        errors = (row.get("telemetry") or {}).get("error_request_count")
        if isinstance(errors, dict):
            errors = errors.get("avg", errors.get("total"))
        if isinstance(errors, (int, float)) and not isinstance(errors, bool) and errors > 0:
            return False
    return True


def vllm_ok(metrics):
    if not isinstance(metrics, dict):
        return True
    preemptions = metrics.get("preemptions")
    if isinstance(preemptions, (int, float)) and not isinstance(preemptions, bool):
        if preemptions > 0:
            return False
    cache = metrics.get("kv_cache_max")
    if isinstance(cache, (int, float)) and not isinstance(cache, bool) and cache > 0.995:
        return False
    return True


def score(measurements, tuning, slo, *, gpus, gpu_cost, eligible=True, noise=None, reference=None):
    throughput = goodput(measurements, slo)
    gpu_dollars = max(gpus, 1) * max(gpu_cost, 0.0)
    flags = changed_flags(tuning)
    if not eligible or throughput < slo.get("min_goodput", 0.0) or gpu_dollars <= 0:
        objective = 0.0
    else:
        objective = (throughput / gpu_dollars) * (1.0 - occam_penalty(flags))
    clears = (
        eligible
        and objective > 0
        and reference is not None
        and clears_noise(objective, reference, noise)
    )
    return {
        "slo": slo["name"],
        "goodput": throughput,
        "gpu_dollars": gpu_dollars,
        "flags": flags,
        "objective": objective,
        "eligible": eligible,
        "clears_noise": clears,
    }


def noise_floor(values):
    if not values:
        raise ValueError("a noise floor needs at least one measurement")
    return {
        "mean": statistics.fmean(values),
        "stdev": statistics.stdev(values) if len(values) > 1 else 0.0,
        "samples": len(values),
    }


def clears_noise(candidate, reference, noise, sigmas=NOISE_SIGMAS):
    if reference <= 0 or candidate <= reference:
        return False
    gain_pct = (candidate - reference) / reference * 100.0
    floor_pct = 0.0
    if noise is not None and noise.get("samples", 0) > 1:
        floor_pct = sigmas * noise["stdev"] / reference * 100.0
    return gain_pct > max(1.5, floor_pct)


def should_stop(history, *, gpu_hours, iterations, policy):
    if gpu_hours >= policy.get("gpu_hours_budget", 100.0):
        return True, f"gpu-hour budget {policy.get('gpu_hours_budget')} reached"
    if iterations >= policy.get("max_iterations", 8):
        return True, f"iteration cap {policy.get('max_iterations')} reached"
    patience = policy.get("patience", 4)
    min_gain = policy.get("min_gain_pct", 1.5)
    if len(history) <= patience:
        return False, ""
    recent = history[-patience - 1 :]
    before = max(recent[:-1])
    now = recent[-1]
    if before <= 0:
        return False, ""
    gain_pct = (now - before) / before * 100.0
    if gain_pct < min_gain:
        return True, f"last {patience} iterations gained {gain_pct:.2f}%"
    return False, ""
