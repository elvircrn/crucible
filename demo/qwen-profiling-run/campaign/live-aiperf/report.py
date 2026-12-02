#!/usr/bin/env python3
"""Write portable AIPerf HTML reports from a run directory or result root."""

from __future__ import annotations

import html
import base64
import importlib.util
import json
import re
import shlex
import sys
from collections import Counter
from collections.abc import Iterator
from pathlib import Path
from typing import Any


DISPLAY_METRICS = (
    "request_throughput",
    "output_token_throughput",
    "input_token_throughput",
    "time_to_first_token",
    "time_to_second_token",
    "time_to_first_output_token",
    "inter_token_latency",
    "request_latency",
    "request_error_rate",
    "prompt_cache_hit_rate",
)

AIPERF_AGENTIC_CACHE_WARMUP_SECONDS = 5
AIPERF_AGENTIC_WARMUP_GRACE_SECONDS = 600


def support_file(name: str) -> Path:
    """Find helpers next to the copied Job script or in the source checkout."""
    adjacent = Path(__file__).with_name(name)
    return adjacent if adjacent.is_file() else adjacent.parent.parent / name


def _load_dashboard_common():
    path = support_file("dashboard_common.py")
    module_spec = importlib.util.spec_from_file_location("agentx_dashboard_common", path)
    if module_spec is None or module_spec.loader is None:
        raise SystemExit(f"Missing shared dashboard plumbing: {path}")
    module = importlib.util.module_from_spec(module_spec)
    module_spec.loader.exec_module(module)
    return module


COMMON = _load_dashboard_common()


def read_json(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return value if isinstance(value, dict) else {}


def metric_value(value: Any) -> tuple[float | None, str]:
    if not isinstance(value, dict):
        return None, ""
    raw = value.get("avg")
    try:
        number = float(raw)
    except (TypeError, ValueError):
        return None, str(value.get("unit", ""))
    return number, str(value.get("unit", ""))


def prompt_cache_hit_rate(profile: dict[str, Any]) -> dict[str, Any] | None:
    """Token-weighted prefix-cache hit rate from server-reported usage totals."""
    cached, _ = metric_value(profile.get("total_usage_prompt_cache_read_tokens"))
    prompt, _ = metric_value(profile.get("total_usage_prompt_tokens"))
    if cached is None or not prompt:
        return None
    return {"avg": 100 * cached / prompt, "unit": "%"}


def label(metric: str) -> str:
    return metric.replace("_", " ").title()


def number(value: float) -> str:
    """Human-readable benchmark values; never use scientific notation."""
    precision = 4 if abs(value) < 1 else 2
    return f"{value:,.{precision}f}".rstrip("0").rstrip(".")


def display_json(value: Any) -> Any:
    """Format floats for the visible source-data view without exponent notation."""
    if isinstance(value, float):
        return number(value)
    if isinstance(value, dict):
        return {key: display_json(item) for key, item in value.items()}
    if isinstance(value, list):
        return [display_json(item) for item in value]
    return value


YAML_TITLES = {
    "aiperf-job.yaml": "AIPerf Job manifest",
    "nyann-job.yaml": "Nyann Job manifest",
    "serving-pods.yaml": "Serving pod YAML snapshot",
    "llm-d-deployment.yaml": "Live llm-d deployment and router YAML",
    "manifest.yaml": "Applied overlay manifest",
}


def run_data(directory: Path) -> dict[str, Any] | None:
    profile_path = directory / "profile_export_aiperf.json"
    if not profile_path.is_file():
        return None
    profile = read_json(profile_path)
    metadata = read_json(directory / "benchmark-metadata.json")
    # A sweep has one Kubernetes Job shared by all c<N> result directories.
    # Submission stores a copy in every directory, while report recovery
    # deliberately stores it once at the sweep root.  Accept either layout so
    # a report regenerated from a completed Job never loses the manifest.
    aiperf_job_path = directory / "aiperf-job.yaml"
    if not aiperf_job_path.is_file():
        aiperf_job_path = directory.parent / "aiperf-job.yaml"
    llmd_yaml_path = directory / "llm-d-deployment.yaml"
    if not llmd_yaml_path.is_file():
        llmd_yaml_path = directory.parent / "llm-d-deployment.yaml"
    return {
        "directory": directory,
        "profile": profile,
        "metadata": metadata,
        "yamls": {
            "aiperf-job.yaml": aiperf_job_path.read_text(encoding="utf-8")
            if aiperf_job_path.is_file()
            else "AIPerf Job manifest was not captured.",
            "serving-pods.yaml": (directory / "serving-pods.yaml").read_text(encoding="utf-8")
            if (directory / "serving-pods.yaml").is_file()
            else "Pod manifest snapshot was not captured.",
            "llm-d-deployment.yaml": llmd_yaml_path.read_text(encoding="utf-8")
            if llmd_yaml_path.is_file()
            else "Live llm-d deployment snapshot was not captured.",
        },
        "dashboard": (directory / "dashboard.html").read_bytes()
        if (directory / "dashboard.html").is_file() else None,
    }


def document(title: str, body: str) -> str:
    return COMMON.build_page(title, css=COMMON.report_asset("report.css"),
                             body=body, script=COMMON.inline_script("table-sort.js"))


def metadata_table(metadata: dict[str, Any]) -> str:
    rows = "".join(
        f"<tr><th>{html.escape(str(key))}</th><td><code>{html.escape(str(value))}</code></td></tr>"
        for key, value in sorted(metadata.items())
    )
    return "<table><tbody>" + rows + "</tbody></table>"


def metrics_table(profile: dict[str, Any]) -> str:
    preferred_stats = ("min", "p50", "p90", "p95", "p99", "max", "avg", "std")
    available_stats = {
        stat
        for value in profile.values()
        if isinstance(value, dict)
        for stat, candidate in value.items()
        if stat != "unit" and isinstance(candidate, (int, float)) and not isinstance(candidate, bool)
    }
    stats = [stat for stat in preferred_stats if stat in available_stats]
    stats.extend(sorted(available_stats - set(stats)))
    rows = []
    seen = set()
    for metric in DISPLAY_METRICS + tuple(sorted(profile)):
        if metric in seen or metric not in profile:
            continue
        seen.add(metric)
        entry = profile[metric]
        if not isinstance(entry, dict):
            continue
        value, unit = metric_value(entry)
        if value is None and not any(stat in entry for stat in stats):
            continue
        statistic_cells = []
        for stat in stats:
            raw = entry.get(stat)
            try:
                statistic_cells.append(f"<td>{number(float(raw))}</td>")
            except (TypeError, ValueError):
                statistic_cells.append("<td>—</td>")
        rows.append(
            f"<tr><th>{html.escape(label(metric))}</th><td>{html.escape(unit)}</td>"
            + "".join(statistic_cells)
            + "</tr>"
        )
    header = "".join(f"<th>{html.escape(stat)}</th>" for stat in stats)
    return "<table class=\"sortable\"><thead><tr><th>Metric</th><th>Unit</th>" + header + "</tr></thead><tbody>" + "".join(rows) + "</tbody></table>"


def write_run(directory: Path) -> None:
    data = run_data(directory)
    if data is None:
        raise SystemExit(f"No profile_export_aiperf.json in {directory}")
    metadata = data["metadata"]
    title = f"AIPerf — {metadata.get('run_id', directory.name)}"
    profile = dict(data["profile"])
    rate = prompt_cache_hit_rate(profile)
    if rate is not None:
        profile["prompt_cache_hit_rate"] = rate
    body = (
        f"<h1>{html.escape(title)}</h1><h2>Reproducibility</h2>{metadata_table(metadata)}"
        f"<h2>Metrics</h2>{metrics_table(profile)}"
        + "".join(
            f"<details><summary>{YAML_TITLES.get(name, name)}</summary>"
            f"<pre>{html.escape(text)}</pre></details>"
            for name, text in data["yamls"].items()
        )
        + f"<details><summary>AIPerf metrics source values</summary><pre>{html.escape(json.dumps(display_json(data['profile']), indent=2, sort_keys=True))}</pre></details>"
    )
    (directory / "report.html").write_text(document(title, body), encoding="utf-8")


def snapshot_gpu_counts(snapshot: str) -> dict[str, float]:
    """Recover declared GPU capacity for older runs that predate metadata."""
    counts = {"prefill_gpus": 0.0, "decode_gpus": 0.0, "total_gpus": 0.0}
    for pod in re.split(r"(?m)^-\s+apiVersion:", snapshot):
        # A `kubectl get pods -o yaml` snapshot repeats GPU quantities in pod
        # status (allocatedResources, resource IDs) and in requests. Capacity
        # is the declared container *limit* only.
        spec = re.split(r"(?m)^\s*status:\s*$", pod, maxsplit=1)[0]
        values = re.findall(
            r"(?m)^\s*limits:\s*\n(?:(?!^\s*requests:\s*$)[^\n]*\n)*?^\s*nvidia\.com/gpu:\s*[\"']?([0-9]+(?:\.[0-9]+)?)",
            spec,
        )
        gpus = sum(float(value) for value in values)
        counts["total_gpus"] += gpus
        if re.search(r"llm-d\.ai/role:\s*[\"']?prefill", pod):
            counts["prefill_gpus"] += gpus
        elif re.search(r"llm-d\.ai/role:\s*[\"']?decode", pod):
            counts["decode_gpus"] += gpus
    return counts


def pod_json_gpu_counts(snapshot: dict[str, Any]) -> dict[str, float]:
    """Count serving GPUs from the captured Kubernetes Pod objects."""
    counts = {"prefill_gpus": 0.0, "decode_gpus": 0.0, "total_gpus": 0.0}
    for pod in snapshot.get("items", []):
        labels = pod.get("metadata", {}).get("labels", {})
        role = labels.get("llm-d.ai/role") or labels.get("disaggregatedset.x-k8s.io/role")
        gpus = 0.0
        for container in pod.get("spec", {}).get("containers", []):
            resources = container.get("resources", {})
            allocation = resources.get("limits", {}).get("nvidia.com/gpu")
            if allocation is None:
                allocation = resources.get("requests", {}).get("nvidia.com/gpu", 0)
            gpus += float(allocation)
        counts["total_gpus"] += gpus
        if role in ("prefill", "aggregate", "both"):
            counts["prefill_gpus"] += gpus
        if role in ("decode", "aggregate", "both"):
            counts["decode_gpus"] += gpus
    return counts


def gpu_counts(data: dict[str, Any]) -> dict[str, float]:
    """Use explicit run metadata, with a YAML-snapshot fallback for old runs."""
    recovered = snapshot_gpu_counts(data["yamls"].get("serving-pods.yaml", ""))
    metadata = data["metadata"]
    result = {}
    for name, metadata_name in (
        ("prefill_gpus", "prefill_gpu_count"),
        ("decode_gpus", "decode_gpu_count"),
        ("total_gpus", "total_gpu_count"),
    ):
        try:
            result[name] = float(metadata.get(metadata_name) or recovered[name])
        except (TypeError, ValueError):
            result[name] = recovered[name]
    return result


KV_CACHE_TOKENS_LINE = re.compile(r"KV cache size: ([\d,]+) tokens")

# A role-labeled pod serves that role; aggregate/both pods serve both.
KV_CACHE_ROLE_TARGETS = {
    "prefill": ("prefill",),
    "decode": ("decode",),
    "aggregate": ("prefill", "decode"),
    "both": ("prefill", "decode"),
}


def case_pod_roles(case_dir: Path) -> dict[str, str]:
    """Pod name to serving role, from the pod listing captured at apply time."""
    try:
        items = json.loads((case_dir / "serving-pods.json").read_text(encoding="utf-8")).get("items", [])
    except (OSError, json.JSONDecodeError):
        return {}
    roles = {}
    for pod in items:
        labels = pod.get("metadata", {}).get("labels", {})
        role = labels.get("llm-d.ai/role") or labels.get("disaggregatedset.x-k8s.io/role")
        if role:
            roles[pod["metadata"]["name"]] = role
    return roles


def kv_cache_tokens(case_dir: Path) -> dict[str, Any] | None:
    """Per-role KV cache token capacity, scrubbed from the mirrored engine logs.

    Every engine rank logs its pool size once at startup; ranks that disagree
    (uneven shapes, mid-run replacements) collapse to their min-max range.
    """
    logs = case_dir / "logs"
    if not logs.is_dir():
        return None
    roles = case_pod_roles(case_dir)
    if not roles:
        return None
    # Mirror directories are <pod>-<uid>; match the longest pod name so a pod
    # whose name prefixes another's cannot steal its directory.
    names = sorted(roles, key=len, reverse=True)
    buckets: dict[str, set[int]] = {"prefill": set(), "decode": set()}
    for pod_dir in sorted(entry for entry in logs.iterdir() if entry.is_dir()):
        pod = next((name for name in names if pod_dir.name.startswith(f"{name}-")), None)
        targets = KV_CACHE_ROLE_TARGETS.get(roles.get(pod, ""), ())
        if not targets:
            continue
        for log in sorted(pod_dir.glob("vllm*.log")):
            for match in KV_CACHE_TOKENS_LINE.finditer(log.read_text(errors="replace")):
                value = int(match.group(1).replace(",", ""))
                for target in targets:
                    buckets[target].add(value)

    def collapse(values: set[int]) -> int | str | None:
        if not values:
            return None
        if len(values) == 1:
            return next(iter(values))
        return f"{min(values):,}–{max(values):,}"

    result = {role: collapse(values) for role, values in buckets.items()}
    return result if any(result.values()) else None


def sweep_key(data: dict[str, Any]) -> str:
    run_id = str(data["metadata"].get("run_id", data["directory"].name))
    return run_id.rsplit("-c", 1)[0]


def repeat_number(data: dict[str, Any]) -> int | None:
    """Return the rerun number when a sweep contains repeated concurrency values."""
    metadata = data["metadata"]
    try:
        repeat_count = int(metadata.get("repeat_count", 1))
        repeat_index = int(metadata.get("repeat_index", 1))
    except (TypeError, ValueError):
        return None
    return repeat_index if repeat_count > 1 and repeat_index > 0 else None


def series_key(data: dict[str, Any]) -> str:
    """Keep each repeated sample as a distinct chart series."""
    base = sweep_key(data)
    repeat = repeat_number(data)
    return f"{base}-r{repeat}" if repeat is not None else base


def series_tool(data: dict[str, Any]) -> str:
    """The benchmark workload a run belongs to, as the last sweep-key segment."""
    return sweep_key(data).rsplit("-", 1)[-1]


def run_label(data: dict[str, Any]) -> str:
    """Human-readable concurrency label, including a rerun number when present."""
    concurrency = str(data["metadata"].get("concurrency", "unknown"))
    repeat = repeat_number(data)
    return f"c{concurrency}-r{repeat}" if repeat is not None else f"c{concurrency}"


def source_ref(metadata: dict[str, Any]) -> str:
    return str(metadata.get("source_ref") or metadata.get("vllm_build_ref") or "unknown")


def source_commit(metadata: dict[str, Any]) -> str:
    return str(metadata.get("source_commit") or metadata.get("vllm_build_commit") or "")


def vllm_version(metadata: dict[str, Any]) -> str:
    steps = metadata.get("vllm_build_steps")
    if isinstance(steps, list) and steps:
        return " + ".join(f"{step['ref']}@{step['commit'][:12]}" for step in steps)
    return str(metadata.get("vllm_image") or source_commit(metadata))


def source_row(data: dict[str, Any]) -> str:
    metadata = data["metadata"]
    ref = source_ref(metadata)
    commit = source_commit(metadata)
    kind = str(metadata.get("source_kind") or "vllm")
    identity = f'{html.escape(kind)} <code>{html.escape(ref)}</code>'
    if metadata.get("campaign_label"):
        identity = f'<strong>{html.escape(str(metadata["campaign_label"]))}</strong> — ' + identity
    build = metadata.get("vllm_build_steps") or []
    if build:
        vllm_identity = "; vLLM inputs " + ", ".join(
            f"{html.escape(step['action'])} {html.escape(step['ref'])}@<code>{html.escape(step['commit'])}</code>"
            for step in build)
    elif metadata.get("vllm_image"):
        vllm_identity = f'; vLLM image <code>{html.escape(str(metadata["vllm_image"]))}</code>'
    else:
        vllm_identity = ""
    deepep = metadata.get("deepep_build")
    if isinstance(deepep, dict):
        vllm_identity += (f'; DeepEP {html.escape(str(deepep["ref"]))}@'
                          f'<code>{html.escape(str(deepep["commit"]))}</code>')
    counts = gpu_counts(data)
    return (
        f'<p>{identity} <code>{html.escape(commit)}</code> '
        f'{vllm_identity} '
        f'— {number(counts["prefill_gpus"])} prefill GPUs, '
        f'{number(counts["decode_gpus"])} decode GPUs</p>'
    )


def write_index(root: Path) -> None:
    """Adapt live artifacts to the repository's established v2 renderer."""
    runs = [
        data for path in sorted(root.rglob("profile_export_aiperf.json"))
        if (data := run_data(path.parent)) and source_commit(data["metadata"])
    ]
    if not runs:
        raise SystemExit(f"No completed live AIPerf runs in {root}")
    write_index_from_runs(root, runs)


def insert_before_close(page: str, marker: str, insertion: str) -> str:
    """Splice content before the document's real closing tag.

    First-occurrence replacement is unsafe on these pages: their scripts can
    quote the closing-tag text inside strings or comments, and a splice there
    corrupts the JavaScript.
    """
    close = page.rfind(marker)
    if close < 0:
        raise ValueError(f"page has no {marker!r} to splice before")
    return page[:close] + insertion + page[close:]


def preview_header_css() -> str:
    return "<style>\n" + COMMON.report_asset("preview-header.css") + "</style>"


def failure_diagnostics_details(record_name: str, campaign_dir: Path) -> str:
    """Render the Pod states and container log tails captured for a failed overlay."""
    path = campaign_dir / record_name / "failure-diagnostics.json"
    if not path.is_file():
        return ""
    try:
        captured = json.loads(path.read_text())
    except (json.JSONDecodeError, OSError):
        return ""
    parts = []
    for pod in captured.get("pods", []):
        headline = " · ".join(filter(None, [
            pod.get("pod"), pod.get("phase"),
            *(f"{container}: {reason}" for container, reason in (pod.get("waiting") or {}).items() if reason),
            *(f"{container}: {restarts} restarts" for container, restarts in (pod.get("restarts") or {}).items()
              if restarts),
        ]))
        logs = "".join(
            f'<pre>{html.escape(text)}</pre>'
            for text in (pod.get("logs") or {}).values() if text)
        events = (f'<pre>{html.escape(pod["events"])}</pre>' if pod.get("events") else "")
        parts.append(f'<details><summary>{html.escape(headline)}</summary>{events}{logs}</details>')
    if not parts:
        return ""
    return ('<details class="campaign-detail campaign-failure-logs"><summary>'
            'Failure diagnostics</summary>' + "".join(parts) + '</details>')


def failure_classification_details(record: dict[str, Any]) -> str:
    """Render a failed case's classified kind with the matched excerpt."""
    failure = record.get("failure") or {}
    if not failure.get("kind"):
        return ""
    headline = " · ".join(filter(None, [
        f"classified {failure['kind']}", failure.get("pod"), failure.get("container"),
        failure.get("observed_at"),
    ]))
    parts = []
    if failure.get("excerpt"):
        parts.append(f'<pre>{html.escape(str(failure["excerpt"]))}</pre>')
    if failure.get("evidence"):
        parts.append(f'<p>evidence: {html.escape(str(failure["evidence"]))}</p>')
    return ('<details class="campaign-detail campaign-failure-logs"><summary>'
            + html.escape(headline) + '</summary>' + "".join(parts) + '</details>')


def campaign_banner(campaign: dict[str, Any], campaign_dir: Path | None = None) -> str:
    """Summarize campaign state above the shared interactive charts."""
    records = campaign.get("overlays", [])
    completed = sum(record.get("status") == "completed" for record in records)
    samples = {
        tool: sum(len(bench.get("measurements", [])) for record in records
                  for bench in record.get("benchmarks", []) if bench.get("tool") == tool)
        for tool in ("aiperf", "nyann")
    }
    status = html.escape(str(campaign.get("status", "unknown")))
    planned = campaign.get("planned_deployments", len(records))
    counts = (f"{completed}/{planned} deployments completed ({len(records)} attempted) · "
              f"{samples['aiperf']} AIPerf samples · {samples['nyann']} Nyann stages")
    # Completed benchmarks keep their own export state: dashboards are
    # exported after the serving overlay is torn down.
    monitoring = Counter(bench["monitoring"] for record in records for bench in record.get("benchmarks", [])
                         if bench.get("status") == "completed" and "monitoring" in bench)
    if monitoring:
        counts += (" · " + " · ".join(f"{monitoring[state]} monitoring {state}" for state in
                                      ("completed", "pending", "failed") if monitoring[state]))
    banner = (f'<div class="campaign-status"><strong>Campaign {status}</strong>'
              f'<span>{counts}</span></div>')
    if campaign.get("mode") == "mock-test":
        banner += '<p class="campaign-note"><strong>MOCK DATA:</strong> no benchmark or Grafana query ran.</p>'
    errors = []
    diagnostics = []
    for field in ("error", "report_error"):
        if campaign.get(field):
            errors.append(f"Campaign: {campaign[field]}")
    for record in records:
        classified = failure_classification_details(record)
        if classified:
            diagnostics.append(classified)
        if record.get("error"):
            kind = (record.get("failure") or {}).get("kind")
            prefix = f"[{kind}] " if kind else ""
            errors.append(f"{prefix}{record['name']}: {record['error']}")
            if campaign_dir is not None:
                diagnostics.append(failure_diagnostics_details(record["name"], campaign_dir))
        for bench in record.get("benchmarks", []):
            if bench.get("error"):
                errors.append(f"{record['name']} / {bench['tool']}: {bench['error']}")
            if bench.get("monitoring_error"):
                errors.append(f"{record['name']} / {bench['tool']}: {bench['monitoring_error']}")
    if errors:
        banner += ('<details class="campaign-detail"><summary>Failure details</summary><pre>'
                   + html.escape("\n\n".join(errors)) + '</pre></details>')
    banner += "".join(item for item in diagnostics if item)
    return banner


def aiperf_command(bench: dict[str, Any], target: str) -> str:
    """Render the exact aiperf invocation the benchmark Job runs per stage.

    Campaign-configured values are filled in; the model, per-stage
    concurrency, and output directory resolve inside the Job and appear as
    the shell variables the Job script uses. Keep the flags in sync with the
    aiperf container command in live-aiperf/submit.sh.
    """
    tokenizer = ""
    if "tokenizer" in bench:
        tokenizer = f'  --tokenizer {bench["tokenizer"]} \\\n'
        if "tokenizer_revision" in bench:
            tokenizer += f'  --tokenizer-revision {bench["tokenizer_revision"]} \\\n'
    max_context = ""
    if "max_context_length" in bench:
        max_context = f'  --max-context-length {bench["max_context_length"]} \\\n'
    if "agentic_cache_warmup_requests_per_lane" in bench:
        cache_warmup = ("--warmup-requests-per-lane "
                        f'{bench["agentic_cache_warmup_requests_per_lane"]}')
    else:
        cache_warmup = ("--agentic-cache-warmup-duration "
                        f'{bench.get("agentic_cache_warmup_duration_seconds", AIPERF_AGENTIC_CACHE_WARMUP_SECONDS)}')
    warmup_grace = bench.get("agentic_warmup_grace_period_seconds",
                             AIPERF_AGENTIC_WARMUP_GRACE_SECONDS)
    return f"""# "$model" resolves in-Job from the target; "$concurrency" and "$output" hold
# the stage's values, and a repeated concurrency reruns that stage (labeled
# cN-rM in the artifacts). Prefix caches, connector offload tiers, and the
# router's endpoint picker reset before every stage:
uv venv -q --python 3.12 /tmp/aiperf-venv
uv pip install -q --python /tmp/aiperf-venv/bin/python \\
  "aiperf @ https://github.com/project-cb-lab/agentx-harness/archive/89b21867872a5bbc4b0676bf5005c404da5e9f94.tar.gz" \\
  --exclude-newer 2026-10-02T00:00:00Z
/tmp/aiperf-venv/bin/python3 /benchmark-input/reset-prefix-caches.py
/tmp/aiperf-venv/bin/aiperf profile \\
  --scenario agentx \\
  --url {target} \\
  --model "$model" \\
{tokenizer}{max_context}  --endpoint-type chat \\
  --public-dataset semianalysis_cc_traces_weka_062126 \\
  --concurrency "$concurrency" \\
  --benchmark-duration {bench["duration_seconds"]} \\
  --failed-request-threshold 0.10 \\
  {cache_warmup} \\
  --agentic-warmup-grace-period {warmup_grace} \\
  --dataset-sampling-strategy sequential \\
  --random-seed 42 \\
  --use-server-token-count \\
  --no-server-metrics \\
  --output-artifact-dir "$output" \\
  --ui none"""


def nyann_command(bench: dict[str, Any], target: str) -> str:
    """Render the nyann-bench invocation and the scenario config it loads.

    Keep the flags and the scenario syntax in sync with the nyann-bench
    container args and the NYANN_CONFIG generation in live-nyann/submit.sh.
    """
    stages = []
    if bench["warmup_seconds"]:
        stages.append(f'stage("{bench["warmup_seconds"]}s", '
                      f'concurrency={max(bench["concurrencies"])}, warmup=True)')
    stages.extend(f'stage("{bench["duration_seconds"]}s", concurrency={value})'
                  for value in bench["concurrencies"])
    scenario = (f'scenario(\n  stages=[{", ".join(stages)}],\n'
                f'  workload=workload("synthetic", isl={bench["isl"]}, osl={bench["osl"]}, turns=1),\n)\n')
    return f"""/nyann-bench generate \\
  --target {target} \\
  --config /benchmark-input/nyann-config.star \\
  --output-dir /workload/nyann-agentx/<run-id> \\
  --metrics :9090

# /benchmark-input/nyann-config.star
{scenario}"""


def nyann_setup(config: dict[str, Any], campaign_dir: Path | None = None) -> str:
    """Show the configured Nyann sweep and the raw command the Job runs."""
    benchmarks = [bench for bench in config.get("benchmarks", []) if bench.get("tool") == "nyann"]
    if not benchmarks:
        return ""
    sections = []
    target = config.get("base_url") or f"http://llm-d-inference-gateway-istio.{config['namespace']}.svc.cluster.local/v1"
    images = set()
    if campaign_dir is not None:
        for log in campaign_dir.glob("*/nyann-submit.log"):
            match = re.search(r"(?m)^nyann-bench image: (.+)$", log.read_text(errors="replace"))
            if match:
                images.add(match.group(1).strip())
    for bench in benchmarks:
        concurrencies = bench["concurrencies"]
        stages = ", ".join(f"c{value}" for value in concurrencies)
        warmup = (f"{bench['warmup_seconds']} s at c{max(concurrencies)}"
                  if bench["warmup_seconds"] else "disabled")
        headline = (f"Nyann synthetic workload · ISL {bench['isl']} · OSL {bench['osl']} · "
                    f"{stages} · {bench['duration_seconds']} s/stage · warmup {warmup}")
        command = nyann_command(bench, str(target))
        if images:
            command = "# image: " + ", ".join(sorted(images)) + "\n" + command
        sections.append(
            '<div class="campaign-benchmark">'
            f'<p class="campaign-benchmark-summary">{html.escape(headline)}</p>'
            '<details class="campaign-detail"><summary>Raw Nyann benchmark command</summary>'
            f'<pre>{html.escape(command)}</pre>'
            '<p>TPOT is calculated per completed request from Nyann JSONL as '
            '(end-to-end latency − TTFT) / (output tokens − 1); one-token requests are excluded.</p>'
            '<p>Interactivity uses output tokens/s divided by configured concurrency; '
            'the adjacent TPOT chart shows per-request generation latency.</p>'
            '<p>Prompt-token counts use Nyann response usage. A reported zero can mean the server '
            'did not supply prompt-token usage; check the configured ISL.</p>'
            '</details></div>')
    return "".join(sections)


def aiperf_setup(config: dict[str, Any], campaign_dir: Path | None = None) -> str:
    """Show the configured AIPerf sweep and the raw command the Job runs."""
    benchmarks = [bench for bench in config.get("benchmarks", []) if bench.get("tool") == "aiperf"]
    if not benchmarks:
        return ""
    sections = []
    target = config.get("base_url") or f"http://llm-d-inference-gateway-istio.{config['namespace']}.svc.cluster.local/v1"
    clients = set()
    if campaign_dir is not None:
        for log in campaign_dir.glob("*/aiperf-submit.log"):
            match = re.search(r"(?m)^aiperf client: (.+)$", log.read_text(errors="replace"))
            if match:
                clients.add(match.group(1).strip())
    for bench in benchmarks:
        concurrencies = bench["concurrencies"]
        stages = ", ".join(f"c{value}" for value in concurrencies)
        headline = f"AIPerf trace workload · {stages} · {bench['duration_seconds']} s/stage"
        if "max_context_length" in bench:
            headline += f" · max context {bench['max_context_length']} tokens"
        command = aiperf_command(bench, str(target))
        if clients:
            command = "# client: " + ", ".join(sorted(clients)) + "\n" + command
        sections.append(
            '<div class="campaign-benchmark">'
            f'<p class="campaign-benchmark-summary">{html.escape(headline)}</p>'
            '<details class="campaign-detail"><summary>Raw AIPerf benchmark command</summary>'
            f'<pre>{html.escape(command)}</pre>'
            '</details></div>')
    return "".join(sections)


def lm_eval_command(bench: dict[str, Any], target: str) -> str:
    """Render the lm-eval invocation the benchmark Job runs per sample.

    Keep the flags in sync with the lm-eval container command in
    live-lm-eval/submit.sh.
    """
    extra_args = [shlex.quote(arg) for arg in bench.get("lm_eval_args", [])]
    extra_line = f"  {' '.join(extra_args)} \\\n" if extra_args else ""
    return f"""# "$model" resolves in-Job from the target; "$concurrency" and "$output" hold
# the sample's values, and a repeated concurrency reruns that sample (labeled
# cN-rM in the artifacts). lm-eval is installed into a fresh venv at Job start.
/tmp/eval-venv/bin/lm-eval \\
  --model local-chat-completions \\
  --model_args "model=$model,base_url={target}/chat/completions,num_concurrent=$concurrency,max_retries=3,max_gen_toks={bench["max_gen_toks"]},timeout=300" \\
{extra_line}  --tasks {",".join(bench["tasks"])} \\
  --num_fewshot {bench["num_fewshot"]} \\
  --output_path "$output" \\
  --log_samples"""


def lm_eval_setup(config: dict[str, Any], campaign_dir: Path | None = None) -> str:
    """Show the configured lm-eval run and the raw command the Job runs."""
    benchmarks = [bench for bench in config.get("benchmarks", []) if bench.get("tool") == "lm-eval"]
    if not benchmarks:
        return ""
    sections = []
    target = config.get("base_url") or f"http://llm-d-inference-gateway-istio.{config['namespace']}.svc.cluster.local/v1"
    images = set()
    versions = set()
    if campaign_dir is not None:
        for log in campaign_dir.glob("*/lm-eval-submit.log"):
            text = log.read_text(errors="replace")
            match = re.search(r"(?m)^lm-eval image: (.+)$", text)
            if match:
                images.add(match.group(1).strip())
            match = re.search(r"(?m)^lm-eval version: (.+)$", text)
            if match:
                versions.add(match.group(1).strip())
    for bench in benchmarks:
        stages = ", ".join(f"c{value}" for value in bench["concurrencies"])
        headline = (f"lm-eval accuracy eval · {', '.join(bench['tasks'])} · "
                    f"{bench['num_fewshot']}-shot · {stages} · "
                    f"max {bench['max_gen_toks']} generated tokens · full test sets")
        command = lm_eval_command(bench, str(target))
        if versions:
            command = "# version: " + ", ".join(sorted(versions)) + "\n" + command
        if images:
            command = "# image: " + ", ".join(sorted(images)) + "\n" + command
        sections.append(
            '<div class="campaign-benchmark">'
            f'<p class="campaign-benchmark-summary">{html.escape(headline)}</p>'
            '<details class="campaign-detail"><summary>Raw lm-eval benchmark command</summary>'
            f'<pre>{html.escape(command)}</pre>'
            '<p>The chat endpoint receives each task context as one user message with no '
            'client-side chat template, so the served model\'s own prompting applies. The '
            'chat-completions backend scores generate_until tasks only; multiple-choice '
            'tasks need a loglikelihood backend and fail this bench.</p>'
            '</details></div>')
    return "".join(sections)


# Verbatim tool outputs the campaign HTML embeds so a parsing bug can never
# hide a reported number. The multi-megabyte per-request trace exports stay
# out; they are inventoried with their sizes instead.
AIPERF_RAW_EMBED_FILES = ("profile_export_console.txt", "profile_export_aiperf.json",
                          "profile_export_aiperf.csv", "logs/aiperf.log")
RAW_EMBED_LIMIT = 1_000_000


def _raw_file_details(path: Path, display: str | None = None) -> str:
    """One raw output file as a collapsible escaped block; empty when absent."""
    if not path.is_file():
        return ""
    size = path.stat().st_size
    content = path.read_bytes()
    truncation = ""
    if size > RAW_EMBED_LIMIT:
        content = content[:RAW_EMBED_LIMIT]
        truncation = (f"\n\n… truncated after {RAW_EMBED_LIMIT:,} of {size:,} bytes;"
                      f" the complete file is {path}")
    text = content.decode("utf-8", errors="replace") + truncation
    return (f'<details><summary><code>{html.escape(display or path.name)}</code> · {size:,} bytes</summary>'
            f'<pre>{html.escape(text)}</pre></details>')


def _natural_key(text: str) -> list[Any]:
    return [int(part) if part.isdigit() else part for part in re.split(r"(\d+)", text)]


def _file_inventory(directory: Path, embedded: set[str], note: str) -> str:
    """List the files that are not embedded so nothing sits unseen on disk."""
    rows = []
    for path in sorted(directory.rglob("*")):
        if not path.is_file():
            continue
        relative = path.relative_to(directory).as_posix()
        if relative in embedded:
            continue
        rows.append(f'<tr><td><code>{html.escape(relative)}</code></td>'
                    f'<td>{path.stat().st_size:,} B</td></tr>')
    if not rows:
        return ""
    return (f'<p class="campaign-note">{html.escape(note)}</p>'
            '<table><thead><tr><th>File</th><th>Size</th></tr></thead><tbody>'
            + "".join(rows) + "</tbody></table>")


def aiperf_raw_outputs(runs: list[dict[str, Any]]) -> str:
    """Embed every stage's verbatim AIPerf output: console, JSON, CSV, log.

    Keyed off the collected runs (not summary paths) so the runner render,
    the local live preview, and the local final render all read the sample
    directories they already hold, wherever those live.
    """
    samples = []
    for data in runs:
        directory = data.get("directory")
        if not isinstance(directory, Path) or not (directory / "profile_export_aiperf.json").is_file():
            continue  # Nyann chart runs and samples still being written
        label = str(data.get("metadata", {}).get("campaign_label") or directory.parent.name)
        samples.append((label, directory))
    if not samples:
        return ""
    blocks = []
    for label, directory in sorted(samples, key=lambda item: (item[0], _natural_key(item[1].name))):
        details = "".join(_raw_file_details(directory / name, name) for name in AIPERF_RAW_EMBED_FILES)
        inventory = _file_inventory(
            directory, set(AIPERF_RAW_EMBED_FILES),
            "Every other file in this sample directory (per-request trace exports, "
            "manifests, AIPerf's own report) is listed rather than embedded:")
        blocks.append(f'<details><summary>{html.escape(label)} · {html.escape(directory.name)}</summary>'
                      + details + inventory + "</details>")
    return ('<details class="campaign-detail"><summary>Raw AIPerf outputs — verbatim, '
            'every stage</summary>' + "".join(blocks) + "</details>")


def aiperf_source_results(runs: list[dict[str, Any]]) -> str:
    """Keep every stage metric and sweep field in the portable HTML."""
    samples = []
    for data in runs:
        directory = data.get("directory")
        if not isinstance(directory, Path) or not (directory / "profile_export_aiperf.json").is_file():
            continue  # Nyann chart runs and samples still being written
        if not data.get("profile"):
            continue
        label = str(data.get("metadata", {}).get("campaign_label") or directory.parent.name)
        samples.append((label, data))
    if not samples:
        return ""
    grouped: dict[str, list[dict[str, Any]]] = {}
    for label, data in samples:
        grouped.setdefault(label, []).append(data)
    sections = []
    for label in sorted(grouped):
        stage_blocks = []
        for data in sorted(grouped[label], key=lambda item: _natural_key(item["directory"].name)):
            sweep = data["directory"] / "benchmark-metadata.json"
            sweep_fields = ""
            if sweep.is_file():
                sweep_fields = ('<details><summary>Sweep fields (benchmark-metadata.json)</summary>'
                                '<pre>' + html.escape(sweep.read_text(encoding="utf-8", errors="replace"))
                                + '</pre></details>')
            stage_blocks.append(f'<details><summary>{html.escape(run_label(data))} — all metrics</summary>'
                                + metrics_table(data["profile"]) + sweep_fields + '</details>')
        sections.append(f'<details><summary>{html.escape(label)} — AIPerf results</summary>'
                        + "".join(stage_blocks) + '</details>')
    return ('<details class="campaign-detail"><summary>Complete AIPerf source results '
            '(all stage and sweep fields)</summary>' + "".join(sections) + '</details>')


def nyann_raw_outputs(campaign_dir: Path | None, records: list[dict[str, Any]]) -> str:
    """Embed the complete raw Nyann Job log for every overlay that ran one."""
    if campaign_dir is None:
        return ""
    blocks = []
    for record in records:
        if not any(bench.get("tool") == "nyann" for bench in record.get("benchmarks", [])):
            continue
        folder = campaign_dir / record["name"]
        log = next((folder / name for name in ("nyann-job.log", "nyann-live.log")
                    if (folder / name).is_file()), None)
        if log is None:
            continue
        # Per-request records feed the TPOT enrichment; they are kept beside
        # the report rather than inlined. Check the campaign copy first, then
        # the runner-side artifact root.
        requests = sorted((folder / "nyann-requests").glob("requests_*.jsonl"))
        source = str(folder / "nyann-requests")
        if not requests:
            run_id = next((str(bench.get("run_id")) for bench in record.get("benchmarks", [])
                           if bench.get("tool") == "nyann" and bench.get("run_id")), None)
            remote = Path("/workload/nyann-agentx") / run_id if run_id else None
            if remote is not None and remote.is_dir():
                requests = sorted(remote.glob("requests_*.jsonl"))
                source = str(remote)
        inventory = ""
        if requests:
            rows = "".join(f'<tr><td><code>{html.escape(path.name)}</code></td>'
                           f'<td>{path.stat().st_size:,} B</td></tr>' for path in requests)
            inventory = ('<p class="campaign-note">Per-request records (the input to the TPOT '
                         'enrichment) are not embedded; they are in '
                         f'<code>{html.escape(source)}</code>:</p>'
                         '<table><thead><tr><th>File</th><th>Size</th></tr></thead><tbody>'
                         + rows + "</tbody></table>")
        blocks.append(_raw_file_details(log, f"{record['name']} — {log.name}") + inventory)
    if not blocks:
        return ""
    return ('<details class="campaign-detail"><summary>Raw Nyann outputs — verbatim Job log, '
            'every overlay</summary>' + "".join(blocks) + "</details>")


def _lm_eval_artifact_benches(campaign_dir: Path | None,
                              records: list[dict[str, Any]]) -> Iterator[tuple[dict[str, Any], dict[str, Any], Path]]:
    """Yield each lm-eval bench with a readable artifact directory.

    A preview render on a laptop falls back to its local copy under the
    download root, which the runner-side path and the downloaded copy both
    satisfy.
    """
    if campaign_dir is None:
        return
    local_root = campaign_dir.parent.parent / "lm-eval-agentx"
    for record in records:
        for bench in record.get("benchmarks", []):
            if (bench.get("tool") != "lm-eval" or not bench.get("measurements")
                    or not bench.get("artifacts")):
                continue
            artifact = Path(bench["artifacts"])
            if not artifact.is_dir() and (local_root / artifact.name).is_dir():
                artifact = local_root / artifact.name
            yield record, bench, artifact


def lm_eval_results_tables(campaign_dir: Path | None, records: list[dict[str, Any]]) -> str:
    """Render lm-eval's task table parsed from every sample's results JSON,
    one column per sweep sample."""
    def scalar_text(value: Any) -> str:
        if value is None:
            return ""
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return number(float(value))
        return str(value)

    blocks = []
    for record, bench, artifact in _lm_eval_artifact_benches(campaign_dir, records):
        samples: list[str] = []
        # lm-eval pairs a metric with its stderr under "<metric>_stderr<,filter>";
        # row identity is (task, filter, metric).
        rows: dict[tuple[str, str, str], dict[str, Any]] = {}
        for measurement in bench["measurements"]:
            results_files = sorted((artifact / measurement["sample"]).glob("**/results_*.json"))
            if len(results_files) != 1:
                continue
            results = json.loads(results_files[0].read_text(encoding="utf-8"))
            entries = results.get("results")
            if not isinstance(entries, dict) or not entries:
                continue
            samples.append(measurement["sample"])
            versions = results.get("versions") if isinstance(results.get("versions"), dict) else {}
            n_shot = results.get("n-shot") if isinstance(results.get("n-shot"), dict) else {}
            higher = (results.get("higher_is_better")
                      if isinstance(results.get("higher_is_better"), dict) else {})
            for task, entry in entries.items():
                if not isinstance(entry, dict):
                    continue
                for key, value in entry.items():
                    if not isinstance(value, (int, float)) or isinstance(value, bool):
                        continue
                    metric, _, filter_name = key.partition(",")
                    if key == "sample_len" or metric.endswith("_stderr"):
                        continue
                    stderr = entry.get(metric + "_stderr" + (f",{filter_name}" if filter_name else ""))
                    row = rows.setdefault((task, filter_name, metric), {
                        "version": scalar_text(versions.get(task)),
                        "n_shot": scalar_text(n_shot.get(task)),
                        "higher": higher.get(task), "values": {}})
                    row["values"][measurement["sample"]] = (
                        number(float(value)),
                        number(float(stderr))
                        if isinstance(stderr, (int, float)) and not isinstance(stderr, bool) else "")
        if not rows:
            continue
        header = ("<tr><th>Task</th><th>Version</th><th>Filter</th><th>n-shot</th><th>Metric</th>"
                  + "".join(f"<th>{html.escape(sample)}</th>" for sample in samples) + "</tr>")
        body = []
        for (task, filter_name, metric), row in rows.items():
            higher = row["higher"]
            if isinstance(higher, bool):
                direction = " ↑" if higher else " ↓"
            elif isinstance(higher, dict) and isinstance(higher.get(metric), bool):
                direction = " ↑" if higher[metric] else " ↓"
            else:
                direction = ""
            cells = []
            for sample in samples:
                score = row["values"].get(sample)
                if score is None:
                    cells.append("<td>—</td>")
                    continue
                cells.append(f"<td>{score[0]}" + (f" ± {score[1]}" if score[1] else "") + "</td>")
            body.append(f"<tr><th>{html.escape(task)}</th><td>{html.escape(row['version'])}</td>"
                        f"<td>{html.escape(filter_name)}</td><td>{html.escape(row['n_shot'])}</td>"
                        f"<td>{html.escape(metric)}{direction}</td>" + "".join(cells) + "</tr>")
        blocks.append(f'<details open><summary>{html.escape(record["name"])} — lm-eval results table</summary>'
                      '<table class="sortable"><thead>' + header + "</thead><tbody>"
                      + "".join(body) + "</tbody></table></details>")
    if not blocks:
        return ""
    return ('<details class="campaign-detail" open><summary>Parsed lm-eval results tables — '
            'every task, filter, and sweep sample</summary>' + "".join(blocks) + "</details>")


def lm_eval_raw_outputs(campaign_dir: Path | None, records: list[dict[str, Any]]) -> str:
    """Embed every sample's verbatim lm-eval results and run metadata."""
    blocks = []
    for record, bench, artifact in _lm_eval_artifact_benches(campaign_dir, records):
        samples = []
        for measurement in bench["measurements"]:
            directory = artifact / measurement["sample"]
            embeds = sorted(directory.glob("**/results_*.json"))
            if (directory / "benchmark-metadata.json").is_file():
                embeds.append(directory / "benchmark-metadata.json")
            if not embeds:
                continue
            embedded = {path.relative_to(directory).as_posix() for path in embeds}
            details = "".join(
                _raw_file_details(path, path.relative_to(directory).as_posix())
                for path in embeds)
            inventory = _file_inventory(
                directory, embedded,
                "Every other file in this sample directory (per-prediction records, "
                "manifests) is listed rather than embedded:")
            dashboard = (campaign_dir / record["name"] / "lm-eval"
                         / measurement["sample"] / "dashboard.html")
            dashboard_note = (f'<p class="campaign-note">Grafana dashboard: <code>'
                              f'{html.escape(str(dashboard))}</code></p>'
                              if dashboard.is_file() else "")
            samples.append(
                f'<details><summary><code>{html.escape(measurement["sample"])}</code></summary>'
                + details + inventory + dashboard_note + "</details>")
        if samples:
            blocks.append(f'<details><summary>{html.escape(record["name"])} — lm-eval raw '
                          f'outputs</summary>' + "".join(samples) + "</details>")
    if not blocks:
        return ""
    return ('<details class="campaign-detail"><summary>Raw lm-eval outputs — verbatim results '
            'and run metadata, every sample</summary>' + "".join(blocks) + "</details>")


# Splice point for the Pareto view inside the renderer's results region, so
# the region hides and re-filters as one unit under the benchmark tabs.
RESULTS_END_MARKER = "<!-- RESULTS-END -->"


def campaign_tabs(sections: dict[str, str],
                  results_tools: dict[str, str] | None = None) -> tuple[str, str]:
    """Split the campaign header into tab chrome and tab bodies.

    Returns (chrome, body): chrome is the tablist to place inline with the
    page title, body the tab panels plus their script. One group renders
    flat with no chrome.
    """
    if not sections:
        return "", ""
    if len(sections) == 1:
        return "", next(iter(sections.values()))
    tools = {name: tool for name, tool in (results_tools or {}).items() if name in sections}
    initial = next((name for name in sections if name in tools), next(iter(sections)))
    buttons = []
    panels = []
    for index, (name, body) in enumerate(sections.items()):
        tab_id = f"campaign-tab-{index}"
        selected = name == initial
        state = (' aria-selected="true" tabindex="0"' if selected
                 else ' aria-selected="false" tabindex="-1"')
        tool_attr = f' data-results-tool="{html.escape(tools[name])}"' if name in tools else ""
        buttons.append(f'<button type="button" role="tab" id="{tab_id}" '
                       f'aria-controls="{tab_id}-panel"{tool_attr}{state}>{html.escape(name)}</button>')
        hidden = "" if selected else " hidden"
        panels.append(f'<div role="tabpanel" class="campaign-tabpanel" id="{tab_id}-panel" '
                      f'aria-labelledby="{tab_id}"{hidden}>' + body + "</div>")
    chrome = ('<div class="campaign-tablist" role="tablist" aria-label="Benchmark tools">'
              + "".join(buttons) + "</div>")
    return chrome, "".join(panels) + COMMON.inline_script("campaign-tabs.js")


def overlay_control_html(button_id: str, overlay_html: bytes) -> str:
    """A quiet button that opens a monitoring overlay in the page's side panel."""
    # The embedded copy is stripped of its own Plotly bundle and borrows the
    # page's copy through the parent shim; the copy saved next to the report
    # stays self-contained.
    stripped = COMMON.strip_plotly(overlay_html.decode("utf-8"))
    encoded = base64.b64encode(stripped.encode("utf-8")).decode("ascii")
    return (f'<button id="{button_id}">Overlay monitoring across concurrencies</button>'
            f'<script>document.getElementById("{button_id}").addEventListener("click",()=>{{'
            f'const b=atob("{encoded}");const a=new Uint8Array(b.length);'
            'for(let i=0;i<b.length;i++)a[i]=b.charCodeAt(i);'
            'sidePanelTitle.textContent="Overlay monitoring across concurrencies";'
            'sidePanelFrame.srcdoc=new TextDecoder().decode(a);'
            'sidePanel.classList.add("open");overlay.classList.add("open");});</script>')



def trace_viewer_section(embed_html: str, traces: list[tuple[str, bytes]]) -> str:
    """A tab body embedding the self-contained Trace Viewer wasm page.

    The viewer page (built by trace-viewer's scripts/gen-tv-embed.sh) is
    inlined as base64 srcdoc so the report stays a single file that works
    from file://. Each trace in `traces` (name, raw bytes) is baked into
    that page and dropped into the viewer from inside it: a sandboxed host
    gives the report an opaque origin and its srcdoc child another, so the
    report cannot reach the viewer's document to hand it anything. Extra
    traces can still be dragged onto the viewer page itself.
    """
    if traces:
        note = ("Self-contained wasm build — the embedded traces below load "
                "automatically as combined panes; drag and drop any other trace "
                "file onto the page to add it. " + ", ".join(name for name, _ in traces))
    else:
        note = "Self-contained wasm build — drag and drop a trace file onto the page to load it."
    page = embed_html.replace("</body>", _trace_drop_script(traces) + "</body>")
    island = COMMON.data_island(TV_EMBED_B64=base64.b64encode(page.encode("utf-8")).decode("ascii"))
    return ('<div class="campaign-note" style="padding:4px 16px 0">' + html.escape(note) + '</div>\n'
            '<iframe id="tv-embed-frame" title="Trace Viewer" '
            'style="width:100%;height:calc(100vh - 140px);border:0;display:block;background:#161616"></iframe>\n'
            + island + "\n" + COMMON.inline_script("trace-viewer.js"))


def _trace_drop_script(traces: list[tuple[str, bytes]]) -> str:
    """The viewer page's own loader: it stages each trace and drops it on its canvas."""
    encoded = [[name, base64.b64encode(data).decode("ascii")] for name, data in traces]
    return ("<script>\n(() => {\n"
            f"const TRACES = {json.dumps(encoded)};\n"
            "const drop = () => {\n"
            "  const canvas = document.querySelector('canvas');\n"
            "  if (!canvas) { setTimeout(drop, 200); return; }\n"
            "  setTimeout(() => {\n"
            "    const dt = new DataTransfer();\n"
            "    for (const [name, b64] of TRACES) {\n"
            "      const bin = atob(b64);\n"
            "      const bytes = new Uint8Array(bin.length);\n"
            "      for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);\n"
            "      const type = name.endsWith('.ktz') ? 'application/octet-stream' : 'application/gzip';\n"
            "      dt.items.add(new File([bytes], name, { type }));\n"
            "    }\n"
            "    const opts = { bubbles: true, cancelable: true, dataTransfer: dt };\n"
            "    canvas.dispatchEvent(new DragEvent('dragover', opts));\n"
            "    canvas.dispatchEvent(new DragEvent('drop', opts));\n"
            "  }, 1000);\n"
            "};\n"
            "drop();\n"
            "})();\n</script>\n")


def write_index_from_runs(root: Path, runs: list[dict[str, Any]], *, extra_html: str = "",
                          model_label: str | None = None, save_monitoring_overlay: bool = True,
                          compact_header: bool = False, tool_sections: dict[str, str] | None = None,
                          campaign: dict[str, Any] | None = None,
                          logs_root: Path | None = None) -> None:
    """Render selected runs into one portable AIPerf report."""
    renderer_path = support_file("gen_interactivity_chart.py")
    module_spec = importlib.util.spec_from_file_location("agentx_v2_charts", renderer_path)
    if module_spec is None or module_spec.loader is None:
        raise SystemExit(f"Missing shared chart renderer: {renderer_path}")
    renderer = importlib.util.module_from_spec(module_spec)
    module_spec.loader.exec_module(renderer)

    if campaign is not None:
        extra_html = campaign_banner(campaign, root) + extra_html
    if not runs:
        if campaign is None:
            raise SystemExit(f"No completed live AIPerf runs in {root}")
        title = model_label or f"Campaign {campaign['id']}"
        chrome, body = campaign_tabs(tool_sections or {})
        page = document(title, f'<div class="campaign-titlebar"><h1>{html.escape(title)}</h1>{chrome}</div>'
                        '<section class="campaign-overview">' + extra_html + body + '</section>')
        (root / "index.html").write_text(insert_before_close(page, '</head>', preview_header_css()),
                                         encoding="utf-8")
        return

    configs: dict[str, dict[str, Any]] = {}
    metric_units: dict[str, str] = {}
    case_kv_cache: dict[str, dict[str, Any] | None] = {}
    for data in runs:
        metadata = data["metadata"]
        config_name = series_key(data)
        counts = gpu_counts(data)
        repeat = repeat_number(data)
        source_label = str(metadata.get("campaign_label") or source_ref(metadata))
        if repeat is not None:
            source_label += f" — rerun {repeat}"
        config = configs.setdefault(config_name, {
            "label": source_label,
            "decode_gpus": counts["decode_gpus"],
            "prefill_gpus": counts["prefill_gpus"],
            "total_gpus": counts["total_gpus"],
            "pods": str(metadata.get("topology", "live deployment")),
            "runs": {},
            "version": vllm_version(metadata),
            "yamls": {name: text for name, text in data["yamls"].items() if text.strip()},
        })
        try:
            concurrency = int(metadata["concurrency"])
        except (KeyError, TypeError, ValueError):
            continue
        profile = {
            key: value for key, value in data["profile"].items()
            if isinstance(value, dict) and any(isinstance(item, (int, float)) for item in value.values())
        }
        profile.setdefault("concurrency", {"avg": concurrency, "unit": "requests"})
        output_rate = profile.get("output_token_throughput", {}).get("avg")
        if ("output_token_throughput_per_user" not in profile and concurrency > 0
                and isinstance(output_rate, (int, float))):
            profile["output_token_throughput_per_user"] = {
                "avg": output_rate / concurrency, "unit": "tokens/s/user"}
        rate = prompt_cache_hit_rate(profile)
        if rate is not None:
            profile["prompt_cache_hit_rate"] = rate
        if logs_root is not None and data["metadata"].get("case"):
            case = data["metadata"]["case"]
            if case not in case_kv_cache:
                case_kv_cache[case] = kv_cache_tokens(logs_root / case)
            if case_kv_cache[case]:
                profile["_kv_cache_tokens"] = case_kv_cache[case]
        config["runs"][concurrency] = profile
        if data["dashboard"] is not None:
            # Strip the per-run Plotly copy before embedding: the page loads
            # the single bundled copy, and each dashboard iframe borrows it
            # through the parent-Plotly shim.
            stripped = COMMON.strip_plotly(data["dashboard"].decode("utf-8"))
            config.setdefault("dashboards", {})[f"c{concurrency}"] = base64.b64encode(
                stripped.encode("utf-8")).decode("ascii")
        for key, value in profile.items():
            if key.startswith("_"):
                # Underscore keys are renderer hints riding on the profile,
                # not chartable metrics.
                continue
            metric_units.setdefault(key, str(value.get("unit", "")))

    first_metadata = runs[0]["metadata"]
    output = root / "index.html"
    tools_with_runs = {series_tool(data) for data in runs}
    initial_tool = next((name.lower() for name in (tool_sections or {})
                         if name.lower() in tools_with_runs), "")
    charted = [data for data in runs if not initial_tool or series_tool(data) == initial_tool]
    # Each tool's tab opens with its own defaults: a tool that does not produce
    # the opening tab's metrics would otherwise render empty charts.
    tool_chart_defaults = {
        tool: chart_defaults_for_runs([data for data in runs if series_tool(data) == tool], configs)
        for tool in sorted(tools_with_runs)
    }
    chart_defaults = tool_chart_defaults.get(initial_tool) or chart_defaults_for_runs(charted, configs)
    renderer.generate_html(
        configs, str(output), str(root), metric_units,
        model_label=model_label or str(first_metadata.get("model_label", "Live llm-d")),
        chart_defaults=chart_defaults,
        plotly_tag=COMMON.plotly_tag(),
        tool_chart_defaults=tool_chart_defaults,
    )
    page = output.read_text(encoding="utf-8")
    source_rows = "".join(
        source_row(data)
        for data in sorted({sweep_key(data): data for data in runs}.values(), key=sweep_key)
    )
    source = ('<details class="campaign-detail"><summary>Run identity</summary>' + source_rows + '</details>'
              if compact_header else '<div class="subtitle">' + source_rows + '</div>')
    if compact_header:
        title = html.escape(model_label or str(first_metadata.get("model_label", "Live llm-d")))
        rendered_title = f'<h1>{title} Disaggregated Serving — Interactivity vs Throughput</h1>'
        page = page.replace(rendered_title, f'<h1>{title}</h1>', 1)
        subtitle_start = page.find('<div class="subtitle">', page.find(f'<h1>{title}</h1>'))
        if subtitle_start >= 0:
            subtitle_end = page.find('</div>', subtitle_start)
            page = page[:subtitle_start] + page[subtitle_end + len('</div>'):]
        page = insert_before_close(page, '</head>', preview_header_css())
        sections = dict(tool_sections or {})
        sections["Config"] = sections.get("Config", "") + source
        results_tools = {name: name.lower() for name in sections if name.lower() in tools_with_runs}
        for name, tool in results_tools.items():
            tool_overlay = monitoring_overlay(
                root, [data for data in runs if series_tool(data) == tool],
                save_file=save_monitoring_overlay, save_name=f"monitoring-overlay-{tool}.html")
            if tool_overlay:
                sections[name] += ('<div class="campaign-actions">'
                                   + overlay_control_html(f"monitoring-overlay-{tool}", tool_overlay)
                                   + "</div>")
        tabs_chrome, tabs_body = campaign_tabs(sections, results_tools)
        page = page.replace(f'<h1>{title}</h1>',
                            f'<div class="campaign-titlebar"><h1>{title}</h1>{tabs_chrome}</div>', 1)
        header = f'<section class="campaign-overview">{extra_html}{tabs_body}</section>'
        # Without a results-bearing tab no tab can ever select the region, so
        # only a flat single-section header leaves it reachable.
        if initial_tool:
            results_attrs = f' data-initial-tool="{html.escape(initial_tool)}"'
        elif len(sections) > 1:
            results_attrs = " hidden"
        else:
            results_attrs = ""
    else:
        overlay_html = monitoring_overlay(root, runs, save_file=save_monitoring_overlay)
        overlay_control = ""
        if overlay_html:
            overlay_control = f'<p>{overlay_control_html("monitoring-overlay", overlay_html)}</p>'
        header = extra_html + "".join((tool_sections or {}).values()) + source + overlay_control
        results_attrs = ""
    page = page.replace('<div id="results-root">', f'{header}<div id="results-root"{results_attrs}>', 1)
    page = insert_before_close(page, RESULTS_END_MARKER, pareto_section_html() + "\n")
    output.write_text(page, encoding="utf-8")


LATENCY_CHART_CHOICES = (
    ("time_per_output_token", "p90"),
    ("inter_token_latency", "p99"),
    ("time_to_first_token", "p90"),
    ("request_latency", "p90"),
    ("inter_token_latency", "avg"),
    ("time_to_first_token", "avg"),
)


def chart_defaults_for_runs(runs: list[dict[str, Any]],
                            configs: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Opening chart axes for one tool's runs: every default must be a metric
    those runs actually produce, or the chart renders empty."""
    keys = {series_key(data) for data in runs}
    disaggregated = bool(runs) and all(
        configs[key]["decode_gpus"] > 0 and configs[key]["prefill_gpus"] > 0 for key in keys)

    def input_rate(data: dict[str, Any]) -> bool:
        # An input rate of zero is a tool that never counted prompt tokens
        # (nyann), not a measured prefill throughput.
        avg = data["profile"].get("input_token_throughput", {}).get("avg")
        return isinstance(avg, (int, float)) and avg > 0

    if disaggregated and all(input_rate(data) for data in runs):
        return {
            "throughput": {"xMetric": "output_token_throughput_per_user",
                           "yMetric": "output_token_throughput", "yNorm": "decode"},
            "latency": {"xMetric": "output_token_throughput_per_user",
                        "yMetric": "input_token_throughput", "yNorm": "prefill"},
        }
    latency_metric, latency_stat = next(
        ((metric, stat) for metric, stat in LATENCY_CHART_CHOICES
         if all(isinstance(data["profile"].get(metric, {}).get(stat), (int, float)) for data in runs)),
        ("request_throughput", "avg"),
    )
    return {
        "throughput": {"xMetric": "output_token_throughput_per_user",
                       "yMetric": "output_token_throughput",
                       "yNorm": "decode" if disaggregated else "total"},
        "latency": {"xMetric": "output_token_throughput_per_user",
                    "yMetric": latency_metric, "yStat": latency_stat, "yNorm": "none"},
    }


def pareto_section_html() -> str:
    """Return the built-in rerun-reduced concurrency Pareto view."""
    return r'''<section id="pareto-front-section" style="margin:24px 0">
<h2 style="font-size:18px;font-weight:500;margin:16px 0 4px">Interactivity vs throughput: Pareto frontier</h2>
<p class="subtitle">Blue points form the Pareto frontier across the selected benchmark's repeated runs and concurrencies. Orange points select one rerun at each concurrency; an orange point may be dominated. Different benchmark workloads (aiperf, nyann) are never aggregated together.</p>
<div id="pareto-controls" class="axis-controls" style="display:flex;flex-wrap:wrap;gap:8px;align-items:end"></div>
<div id="pareto-range-controls" style="display:flex;flex-wrap:wrap;gap:8px;align-items:end;margin:4px 0 8px"></div>
<p id="pareto-summary" class="subtitle" aria-live="polite"></p>
<div id="pareto-plot" class="plot" style="height:580px;cursor:pointer" role="img" aria-label="Interactivity versus throughput Pareto frontier"></div>
<div class="summary" style="overflow-x:auto">
<h3>Pareto frontier</h3>
<table id="pareto-front-table">
<thead><tr><th>Configuration</th><th>Concurrency</th><th>X value</th><th>Y value</th></tr></thead>
<tbody></tbody>
</table>
<h3>Best rerun per concurrency</h3>
<table id="pareto-table">
<thead><tr><th>Concurrency</th><th>Selected rerun</th><th>X value</th><th>Y value</th></tr></thead>
<tbody></tbody>
</table>
</div>
</section>
''' + COMMON.inline_script("pareto.js")


def monitoring_overlay(root: Path, runs: list[dict[str, Any]], *, save_file: bool = True,
                       save_name: str = "monitoring-overlay.html") -> bytes | None:
    """Build one relative-time dashboard comparison from all saved concurrencies."""
    paths: list[tuple[int, str, Path]] = []
    for data in runs:
        try:
            concurrency = int(data["metadata"]["concurrency"])
        except (KeyError, TypeError, ValueError):
            continue
        path = data["directory"] / "dashboard.html"
        if path.is_file():
            # The concurrency alone is not a unique identity in a merged
            # Prometheus view: reruns (and even separate sweeps) can contain
            # the same c<N>. Keep both the sweep and c<N>-r<M> visible so
            # colors, legend items, and filters cannot collide.
            source = sweep_key(data)
            paths.append((concurrency, f"{source} / {run_label(data)}", path))
    if len(paths) < 2:
        return None
    overlay_path = support_file("overlay_dashboards.py")
    spec = importlib.util.spec_from_file_location("agentx_dashboard_overlay", overlay_path)
    if spec is None or spec.loader is None:
        return None
    overlay = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(overlay)
    file_data = []
    labels = []
    notes = []
    for concurrency, label, path in sorted(paths, key=lambda item: (item[0], item[1])):
        panels, rows = overlay.extract_data(path)
        queries = [query for panel in panels.values() for query in panel.get("queries", [])]
        if not any(series.get("values") for query in queries for series in query.get("series", [])):
            continue
        has_vllm_data = any(
            "vllm:" in query.get("expr", "") and
            any(series.get("values") for series in query.get("series", []))
            for query in queries
        )
        if not has_vllm_data:
            notes.append(f"{label}: no vLLM metrics were scraped; only other available monitoring series are shown.")
            label += " (no vLLM metrics)"
        file_data.append((panels, rows, label))
        labels.append(label)
    if len(file_data) < 2:
        return None
    merged = overlay.merge(file_data)
    page = overlay.generate_html(merged, file_data[0][1], labels, notes=notes)
    if save_file:
        (root / save_name).write_text(page, encoding="utf-8")
    return page.encode("utf-8")


def main() -> None:
    if len(sys.argv) != 3 or sys.argv[1] not in {"run", "index"}:
        raise SystemExit("Usage: aiperf_report.py {run|index} DIRECTORY")
    directory = Path(sys.argv[2])
    if sys.argv[1] == "run":
        write_run(directory)
    else:
        write_index(directory)


if __name__ == "__main__":
    main()
