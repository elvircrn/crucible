#!/usr/bin/env python3
"""Run a sequence of Kustomize overlays and benchmark each deployed model."""
from __future__ import annotations

import argparse
import base64
import io
from collections import Counter
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager, nullcontext
import copy
import csv
import getpass
import gzip
import hashlib
import html
import importlib.util
import json
import math
import os
from pathlib import Path
import re
import secrets
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tarfile
import time
import tempfile
import threading
import queue
import urllib.error
import urllib.request
from urllib.parse import urlsplit
from datetime import datetime, timezone
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parent
# Laptop-side working directory for campaign-output; the in-cluster runner never dereferences it.
CHECKOUT_ROOT = Path.cwd()
REPORT_SPEC = importlib.util.spec_from_file_location("live_aiperf_report", ROOT / "live-aiperf" / "report.py")
if REPORT_SPEC is None or REPORT_SPEC.loader is None:
    raise RuntimeError("Could not load the live AIPerf report reader")
AIPERF_REPORT = importlib.util.module_from_spec(REPORT_SPEC)
REPORT_SPEC.loader.exec_module(AIPERF_REPORT)
TRANSFER_SPEC = importlib.util.spec_from_file_location("campaign_transfer", Path(__file__).with_name("transfer.py"))
if TRANSFER_SPEC is None or TRANSFER_SPEC.loader is None:
    raise RuntimeError("Could not load campaign artifact transfer")
TRANSFER = importlib.util.module_from_spec(TRANSFER_SPEC)
TRANSFER_SPEC.loader.exec_module(TRANSFER)
NAME = re.compile(r"^[a-z0-9](?:[-a-z0-9]*[a-z0-9])?$")
LABEL_KEY = re.compile(r"^(?:(?:[a-z0-9](?:[-a-z0-9]*[a-z0-9])?\.)+[a-z0-9](?:[-a-z0-9]*[a-z0-9])?/)?"
                       r"[A-Za-z0-9](?:[-._A-Za-z0-9]*[A-Za-z0-9])?$")
LABEL_VALUE = re.compile(r"^[A-Za-z0-9](?:[-._A-Za-z0-9]*[A-Za-z0-9])?$")
NODE_NAME = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?$")
DIMENSION_NAME = re.compile(r"^[a-z][a-z0-9_]{0,39}$")
JOB_LINE = re.compile(r"^Job queued: ([a-z0-9-]+) ", re.MULTILINE)
GIT_REF = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,199}$")
BUILD_ACTION = re.compile(r"^(?:checkout|merge|cherry-pick|cherry-pick-parent1|cherry-pick-m[1-9][0-9]*)$")
FAILURE_LOG_TAIL = 200
# The serving mirror's cadence and bounds: one listing/events/log pass per
# interval, reconnect backoff after a dropped stream, and a dead in-place
# container instance's tail capped in lines.
MIRROR_INTERVAL_SECONDS = 10
MIRROR_RECONNECT_SECONDS = 2
MIRROR_PREVIOUS_TAIL = 2000
TRACEBACK_HEADER = "Traceback (most recent call last):"
FAILURE_EXCERPT_LINES = 60
FAILURE_EXCERPT_CHARS = 4000
IMAGE_PULL_EVENT_REASONS = {"ErrImagePull", "ImagePullBackOff"}
IMAGE_PULL_EVENT_MARKERS = ("Failed to pull image", "Back-off pulling image")
SCHEDULING_EVENT_REASONS = {"FailedScheduling", "Unschedulable", "Evicted", "Preempted"}
CRASH_WAITING_REASONS = {"CrashLoopBackOff"}
IMAGE_PULL_WAITING_REASONS = {"ErrImagePull", "ImagePullBackOff"}
# Defaults for a campaign-managed EPP router, mirroring guides/env.sh in llm-d.
ROUTER_CHART = "oci://ghcr.io/llm-d/charts/llm-d-router-standalone"
CAMPAIGN_ID_LABEL = "nm-hard.io/campaign-id"
ROUTER_CHART_VERSION = "v0"
# The runner image bakes helm in at build time (Dockerfile). The
# ensure-helm init container below only downloads it when the running image
# predates that, so the currently published image keeps working; delete the
# container after the next real image rebuild. Keep the checksums in sync with
# the ARGs in Dockerfile.
HELM_VERSION = "v3.22.0"
HELM_SHA256 = {
    "amd64": "1e4ab49e429626cf6c6958d914248b78c9730803c2751b87627e171dc800e7bb",
    "arm64": "f14e804dfee240f55525b667488fe9adca349e63e00c9af634c0beb1421ac310",
}
# The monitoring action installs the standalone Grafana chart, not
# kube-prometheus-stack: a namespace tenant cannot create the ClusterRoles the
# stack renders, and Prometheus comes from the cluster operator instead.
GRAFANA_CHART_VERSION = "10.5.15"
GRAFANA_CHART_REPO = "https://grafana.github.io/helm-charts"
# kube-prometheus-stack's conventional datasource uid; the llm-d dashboards
# hardcode it in panel datasource refs, and the report exporter only resolves
# by type, so a different uid would render in Grafana but not in reports.
PROMETHEUS_DATASOURCE_UID = "PBFA97CFB590B2093"
CAMPAIGN_SOURCE_FILES = (
    "run.py", "transfer.py", "vllm-wheel-build.sh",
    "vllm-source-build.sh", "deepep-wheel-build.sh", "build-lib.sh",
    "live-aiperf/submit.sh", "live-aiperf/report.py",
    "live-aiperf/reset-prefix-caches.py",
    "live-aiperf/capture-llmd-resources.sh",
    "live-aiperf/crucible-fonts.css.gz",
    "live-nyann/submit.sh", "live-lm-eval/submit.sh",
    "live-lib.sh", "serving_discovery.py", "vllm_profile.py",
    "dashboard_common.py", "export_dashboard.py", "gen_interactivity_chart.py", "overlay_dashboards.py",
)
# Every report asset is provenance: the bundle picks up whatever the renderer
# reads, so a new asset cannot ship without its digest being recorded.
CAMPAIGN_SOURCE_FILES += tuple(
    sorted(str(path.relative_to(ROOT)) for path in (ROOT / "report_assets").iterdir()
           if path.suffix in {".js", ".css"}))
# Kinds a campaign may not create (cluster-scoped) in overlays or the router chart.
CLUSTER_SCOPED = {"Namespace", "CustomResourceDefinition", "ClusterRole", "ClusterRoleBinding",
                  "StorageClass", "PersistentVolume", "Node", "ResourceFlavor", "ClusterQueue"}
PROFILE_ARTIFACT_ROOT = "/workload/profiling-agentx"
PROFILE_TRACE_DIR = "/tmp/vllm-profile"
# The serving engine's own rule for a profile prefix; a longer or oddly
# punctuated one is refused by /start_profile, so refuse it at validation.
PROFILE_PREFIX_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
PROFILE_ROLES = ("prefill", "decode", "aggregate")
# Each worker rank leaves one chrome trace under these names plus a
# same-prefixed profiler_out.txt summary, which must not count as a trace.
TRACE_SUFFIXES = (".pt.trace.json.gz", ".pt.trace.json")
# ktz losslessly compresses a Kineto trace ~8x; the collection stages this
# static build into serving pods so traces cross the exec channel as .ktz.
# x86-64 only — any other pod arch, or a runner image without the binary,
# falls back to raw per-file transfers.
KTZ_BINARY = Path("/usr/local/bin/ktz")
KTZ_REMOTE_DIR = "/tmp/.campaign-ktz"
# Static musl builds shipped beside run.py; a helper pod's uname -m picks one.
KTZ_BUILDS = {"x86_64": "ktz-linux-amd64", "amd64": "ktz-linux-amd64",
              "aarch64": "ktz-linux-arm64", "arm64": "ktz-linux-arm64"}
# The exec stream cuts mid-file under load with a zero exit code, so every
# fetch retries until its byte count matches the pod-side size.
TRACE_FETCH_ATTEMPTS = 6
# A settled trace file repeats its size across two of these, which is the
# mid-sweep collector's signal that its writer finished.
LIVE_TRACE_POLL_SECONDS = 60
class CleanupError(RuntimeError):
    """A running child workload or deployment might still exist."""


class CampaignNotStarted(RuntimeError):
    """The campaign's PVC directory does not exist yet (queued or starting)."""


class CampaignNotFound(RuntimeError):
    """No campaign of this ID ever ran: no runner Job and no PVC directory."""


class CampaignStopped(BaseException):
    """SIGTERM asked the in-cluster runner to stop; unwind and cancel.

    Not an ``Exception`` on purpose: the case loop and ``submit_benchmark``
    catch ``Exception`` to record benchmark failures, and a stop must not be
    misrecorded as one.
    """


class PodChurnError(RuntimeError):
    """A serving Pod was replaced repeatedly while the overlay never became ready."""

    def __init__(self, overlay_name: str, pod: str, replacements: int) -> None:
        super().__init__(
            f"{overlay_name}: serving Pod {pod} was replaced {replacements} times "
            "without the overlay becoming ready (crash loop; the mirrored logs and "
            "events under the case directory hold the crashed incarnations)")
        self.pod = pod
        self.replacements = replacements


class DeploymentChangedError(RuntimeError):
    """Serving Pods or the namespace's build marker changed while a benchmark
    ran, so the case's later benchmarks would measure Pods it never verified."""


def call(args: list[str], *, input_text: str | None = None, env: dict[str, str] | None = None,
         check: bool = True, timeout: int | None = None,
         errors: str = "strict") -> subprocess.CompletedProcess[str]:
    result = subprocess.run(args, input=input_text, text=True, encoding="utf-8", errors=errors,
                            capture_output=True, env=env, timeout=timeout)
    if check and result.returncode:
        raise RuntimeError(f"{' '.join(args)} failed ({result.returncode}): {result.stderr.strip() or result.stdout.strip()}")
    return result


def required_name(value: Any, field: str) -> str:
    if not isinstance(value, str) or len(value) > 63 or not NAME.fullmatch(value):
        raise ValueError(f"{field} must be a Kubernetes name (at most 63 characters)")
    return value


def router_release(campaign_id: str) -> str:
    """The campaign's router release name.

    The chart truncates the release to 40 characters in every object name
    (llm-d-router.name), and campaign ids differ only in their trailing
    timestamp, so a long id is shortened with a hash of the full id instead
    of truncated.
    """
    if len(campaign_id) <= 40:
        return campaign_id
    return f"{campaign_id[:31].rstrip('-')}-{hashlib.sha256(campaign_id.encode()).hexdigest()[:8]}"


def epp_service_url(campaign_id: str, namespace: str) -> str:
    return f"http://{router_release(campaign_id)}-epp.{namespace}.svc.cluster.local/v1"


def bounded_int(value: Any, field: str, low: int, high: int) -> int:
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f"{field} must be an integer from {low} to {high}")
    return value


def memory_quantity_mib(value: Any, field: str) -> int:
    if not isinstance(value, str) or not (match := re.fullmatch(r"([1-9][0-9]*)(Mi|Gi|Ti)", value)):
        raise ValueError(f"{field} must be a memory quantity such as 64Gi")
    factors = {"Mi": 1, "Gi": 1024, "Ti": 1024 * 1024}
    return int(match.group(1)) * factors[match.group(2)]


def git_repo(value: Any, field: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field} must be an HTTPS Git URL")
    parsed = urlsplit(value)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError(f"{field} must be an HTTPS Git URL without credentials")
    return value


def git_branch(value: Any, field: str) -> str:
    if not isinstance(value, str) or not GIT_REF.fullmatch(value) or ".." in value or value.endswith(".lock"):
        raise ValueError(f"{field} must be a Git branch name")
    return value


def validate_steps(steps: Any, field: str) -> None:
    if not isinstance(steps, list) or len(steps) > 32:
        raise ValueError(f"{field} needs 0-32 entries")
    for index, step in enumerate(steps):
        if not isinstance(step, dict) or set(step) - {"ref", "action", "commit"} or not {"ref", "action"} <= set(step):
            raise ValueError(f"{field}[{index}] needs ref and action, optionally commit")
        git_branch(step["ref"], f"{field}[{index}].ref")
        if "commit" in step and not (isinstance(step["commit"], str) and re.fullmatch(r"[0-9a-f]{40}", step["commit"])):
            raise ValueError(f"{field}[{index}].commit must be a full 40-character Git SHA")
        action = step["action"]
        if not isinstance(action, str) or not BUILD_ACTION.fullmatch(action) or (index == 0) != (action == "checkout"):
            raise ValueError(f"{field}[{index}].action is invalid")


def validate_deepep(value: Any, field: str) -> None:
    if not isinstance(value, dict) or set(value) != {"repo", "ref"}:
        raise ValueError(f"{field} needs repo and ref")
    git_repo(value["repo"], f"{field}.repo")
    git_branch(value["ref"], f"{field}.ref")


def validate_build_arch(value: Any, field: str) -> None:
    if not isinstance(value, str) or not re.fullmatch(r"\d+\.\d+a?", value):
        raise ValueError(f"{field} must be a CUDA compute arch such as 9.0 or 10.0a")


def validate_native(build: dict[str, Any], field: str) -> None:
    """A native recipe changes csrc and must be compiled, not reassembled."""
    if type(build.get("native", False)) is not bool:
        raise ValueError(f"{field}.native must be a boolean")
    if build.get("native") and not build.get("steps"):
        raise ValueError(f"{field}.native needs a source recipe with steps")


def image_reference(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value or len(value) > 512 or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/@-]*", value):
        raise ValueError(f"{field} must be an explicit container image reference")
    return value


def validate_benchmark_entry(bench: Any, field: str) -> str:
    """Validate one aiperf/nyann/lm-eval entry and return its tool."""
    if not isinstance(bench, dict):
        raise ValueError(f"{field} must be an object")
    tool = bench.get("tool")
    fields = {"tool", "concurrencies", "duration_seconds"}
    optional: set[str] = set()
    if tool == "nyann":
        fields |= {"isl", "osl", "warmup_seconds"}
    elif tool == "aiperf":
        optional = {"max_context_length", "tokenizer", "tokenizer_revision",
                    "agentic_cache_warmup_duration_seconds",
                    "agentic_cache_warmup_requests_per_lane",
                    "agentic_warmup_grace_period_seconds"}
    elif tool == "lm-eval":
        fields = {"tool", "tasks", "concurrencies", "num_fewshot", "max_gen_toks", "timeout_seconds"}
        optional = {"lm_eval_args"}
    else:
        raise ValueError("tool must be aiperf, nyann, or lm-eval")
    if not fields <= set(bench) or set(bench) - fields - optional:
        raise ValueError(f"{tool}: missing/extra fields")
    values = bench["concurrencies"]
    if not isinstance(values, list) or not values or len(values) > 256:
        raise ValueError("concurrencies must contain 1-256 values")
    for value in values:
        bounded_int(value, "concurrency", 1, 2048 if tool in {"aiperf", "lm-eval"} else 16384)
    if tool == "aiperf":
        for key in ("tokenizer", "tokenizer_revision"):
            if key in bench and (not isinstance(bench[key], str) or not bench[key]):
                raise ValueError(f"aiperf: {key} must be a non-empty string")
        if "tokenizer_revision" in bench and "tokenizer" not in bench:
            raise ValueError("aiperf: tokenizer_revision requires tokenizer")
        if "agentic_cache_warmup_duration_seconds" in bench:
            bounded_int(bench["agentic_cache_warmup_duration_seconds"],
                        "aiperf: agentic_cache_warmup_duration_seconds", 1, 300)
        if "agentic_cache_warmup_requests_per_lane" in bench:
            bounded_int(bench["agentic_cache_warmup_requests_per_lane"],
                        "aiperf: agentic_cache_warmup_requests_per_lane", 1, 100)
        if {"agentic_cache_warmup_duration_seconds",
            "agentic_cache_warmup_requests_per_lane"} <= set(bench):
            raise ValueError("aiperf: cache warmup duration and requests per lane are mutually exclusive")
        if "agentic_warmup_grace_period_seconds" in bench:
            bounded_int(bench["agentic_warmup_grace_period_seconds"],
                        "aiperf: agentic_warmup_grace_period_seconds", 1, 3600)
    return tool


def validate_profiler_config(value: Any, field: str) -> dict[str, Any]:
    """Validate a vllm-profile entry's profiler_config, torch session settings only.

    Launch-time scheduling knobs (delay/max iterations) live on the entry's
    point, and capture_torch_profiler and the proton/cuda profilers have no
    in-campaign bracket, so none of them are recipe-settable here.
    """
    if not isinstance(value, dict):
        raise ValueError(f"{field} must be an object")
    allowed = {"torch_profiler_dir", "torch_profiler_activities", "torch_profiler_with_stack",
               "torch_profiler_with_flops", "torch_profiler_dump_cuda_time_total",
               "torch_profiler_record_shapes", "torch_profiler_with_memory",
               "detailed_trace_annotation", "ignore_frontend"}
    if set(value) - allowed:
        raise ValueError(f"{field} allows only torch profiler settings: {sorted(allowed)}")
    settings: dict[str, Any] = dict(value)
    trace_dir = settings.get("torch_profiler_dir", PROFILE_TRACE_DIR)
    if not isinstance(trace_dir, str) or not trace_dir.startswith("/") or ".." in Path(trace_dir).parts or len(trace_dir) > 200:
        raise ValueError(f"{field}.torch_profiler_dir must be an absolute path")
    if trace_dir == "/" or trace_dir.startswith("/workload"):
        raise ValueError(f"{field}.torch_profiler_dir must be pod-local storage; "
                         "GPU nodes mount the results PVC read-only")
    settings["torch_profiler_dir"] = trace_dir
    activities = settings.get("torch_profiler_activities")
    if activities is not None and (not isinstance(activities, list) or not activities or
                                   any(activity not in ("CPU", "CUDA") for activity in activities)):
        raise ValueError(f"{field}.torch_profiler_activities must list CPU and/or CUDA")
    for key in ("torch_profiler_with_stack", "torch_profiler_with_flops",
                "torch_profiler_dump_cuda_time_total", "torch_profiler_record_shapes",
                "torch_profiler_with_memory", "detailed_trace_annotation", "ignore_frontend"):
        if key in settings and type(settings[key]) is not bool:
            raise ValueError(f"{field}.{key} must be a boolean")
    # The frontend CPU profiler ignores the session's iteration bounds, so it
    # traces the API server for the whole bracket and its stop blocks on that
    # trace; the campaign's evidence is engine-side, so it stays off unless a
    # recipe asks for it.
    settings.setdefault("ignore_frontend", True)
    return settings


def validate_profile_entry(entry: Any, field: str) -> None:
    """Validate one vllm-profile entry, normalizing defaults in place."""
    if not isinstance(entry, dict):
        raise ValueError(f"{field} must be an object")
    if set(entry) - {"tool", "benchmarks", "point", "role", "profiler_config", "label"} or \
            not {"tool", "benchmarks", "point", "role"} <= set(entry):
        raise ValueError(f"{field} needs tool, benchmarks, point, and role; profiler_config and label are optional")
    role = entry["role"]
    if role not in PROFILE_ROLES:
        raise ValueError(f"vllm-profile role must be one of {list(PROFILE_ROLES)} (got {role!r})")
    if "label" in entry:
        label = entry["label"]
        if not isinstance(label, str) or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,24}", label):
            raise ValueError(f"{field}.label must be lowercase letters, digits and dashes")
    nested = entry["benchmarks"]
    if not isinstance(nested, list) or not 1 <= len(nested) <= 3:
        raise ValueError("vllm-profile benchmarks must contain 1-3 entries")
    nested_tools = [validate_benchmark_entry(bench, f"vllm-profile benchmarks[{index}]")
                    for index, bench in enumerate(nested)]
    if len(set(nested_tools)) != len(nested_tools):
        raise ValueError(f"vllm-profile benchmarks duplicate a tool: {nested_tools}")
    point = entry["point"]
    if not isinstance(point, dict) or set(point) - {"benchmark", "sample", "max_iterations", "delay_iterations",
                                                   "delay_seconds"}:
        raise ValueError("vllm-profile point allows benchmark, sample, max_iterations, delay_iterations, "
                         "and delay_seconds; omit sample to profile every sample of the sweep")
    benchmark = point.get("benchmark", nested_tools[0] if len(nested_tools) == 1 else None)
    if benchmark is None:
        raise ValueError("vllm-profile point.benchmark is required with several nested benchmarks")
    if benchmark not in nested_tools:
        raise ValueError(f"vllm-profile point.benchmark must be one of the nested tools: {nested_tools}")
    point["benchmark"] = benchmark
    point_bench = nested[nested_tools.index(benchmark)]
    names = sample_names(point_bench["concurrencies"])
    if "sample" in point and benchmark == "nyann":
        raise ValueError("vllm-profile point.sample is not defined for a nyann point: its whole "
                         "sweep runs inside one process, and the bracket covers the whole Job")
    if "sample" in point and point["sample"] not in names:
        raise ValueError(f"vllm-profile point.sample must be one of the {benchmark} sweep's sample names: {names}")
    for key, low, high in (("max_iterations", 1, 1000000), ("delay_iterations", 0, 1000000),
                           ("delay_seconds", 1, 86400)):
        if key in point:
            bounded_int(point[key], f"vllm-profile point.{key}", low, high)
    if "delay_seconds" in point:
        if benchmark != "aiperf":
            raise ValueError("vllm-profile point.delay_seconds is only defined for an aiperf point, "
                             "whose per-sample load length is known in advance")
        duration = point_bench["duration_seconds"]
        if point["delay_seconds"] >= duration:
            raise ValueError(f"vllm-profile point.delay_seconds {point['delay_seconds']} must land inside the "
                             f"aiperf load, whose duration_seconds is {duration}; the remainder "
                             f"(duration - delay) is the window the capture must complete in")
    entry["profiler_config"] = validate_profiler_config(
        entry.get("profiler_config", {}), f"vllm-profile[{role}] profiler_config")


def profile_suffix(entry: dict[str, Any]) -> str:
    """The entry's label, or nothing, so same-role entries get distinct roots."""
    label = entry.get("label")
    return f"-{label}" if label else ""


def profile_run_id(campaign_id: str, case: str, entry: dict[str, Any]) -> str:
    return f"{campaign_id}-{case}-vllm-profile-{entry['role']}{profile_suffix(entry)}"


def validate_config(config: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(config, dict):
        raise ValueError("campaign must be a JSON object")
    allowed = {"id", "namespace", "source", "vllm_image", "vllm_images", "build_repo", "builds", "monitoring", "base_url", "results_pvc", "results_pvc_provisioning", "job_node_selector", "excluded_nodes", "job_run_as_user", "aiperf_resources", "hf_secret", "runner_image", "benchmark_queue",
               "campaign_queue", "overlays", "benchmarks", "rollout_timeout_seconds",
               "admission_timeout_seconds", "cleanup_timeout_seconds", "continue_on_failure",
               "require_monitoring", "router", "admission", "node_hardware", "deployment",
               "concurrent_campaigns"}
    if set(config) - allowed:
        raise ValueError(f"unknown campaign fields: {sorted(set(config) - allowed)}")
    for key in ("id", "namespace", "results_pvc"):
        required_name(config.get(key), key)
    concurrent = config.get("concurrent_campaigns", [])
    if not isinstance(concurrent, list) or any(
            not isinstance(item, str) or not item.startswith("campaign-")
            for item in concurrent):
        raise ValueError("concurrent_campaigns must contain campaign Job names")
    runner_image = config.get("runner_image")
    if runner_image is not None and (not isinstance(runner_image, str) or not runner_image.strip()):
        raise ValueError("runner_image must be an image reference like "
                         "quay.io/rh-ee-ecrncevi/campaign-orchestrator:arm64")
    provisioning = config.get("results_pvc_provisioning")
    if provisioning is not None:
        if not isinstance(provisioning, dict) or set(provisioning) != {"storage", "storage_class"}:
            raise ValueError("results_pvc_provisioning needs storage and storage_class")
        if not isinstance(provisioning["storage"], str) \
                or not re.fullmatch(r"[1-9][0-9]*(?:\.[0-9]+)?[kMGTPE]i?", provisioning["storage"]):
            raise ValueError("results_pvc_provisioning.storage must be a storage quantity like 20Gi")
        required_name(provisioning["storage_class"], "results_pvc_provisioning.storage_class")
    job_selector = config.get("job_node_selector")
    if job_selector is not None:
        if not isinstance(job_selector, dict) or not job_selector or not all(
                isinstance(key, str) and len(key) <= 316 and LABEL_KEY.fullmatch(key) and
                isinstance(value, str) and len(value) <= 63 and LABEL_VALUE.fullmatch(value)
                for key, value in job_selector.items()):
            raise ValueError("job_node_selector must map node label names to values")
    excluded_nodes = config.get("excluded_nodes")
    if excluded_nodes is not None:
        if not isinstance(excluded_nodes, list) or not excluded_nodes \
                or len(set(excluded_nodes)) != len(excluded_nodes) or not all(
                    isinstance(node, str) and NODE_NAME.fullmatch(node) for node in excluded_nodes):
            raise ValueError("excluded_nodes must be a list of unique node names like gpu-node-1.example.com")
    run_as_user = config.get("job_run_as_user")
    if run_as_user is not None:
        bounded_int(run_as_user, "job_run_as_user", 1, 2147483647)
    aiperf_resources = config.get("aiperf_resources")
    if aiperf_resources is not None:
        expected = {"requests", "limits"}
        if not isinstance(aiperf_resources, dict) or set(aiperf_resources) != expected \
                or any(not isinstance(aiperf_resources[key], dict)
                       or set(aiperf_resources[key]) != {"memory"} for key in expected):
            raise ValueError("aiperf_resources needs requests.memory and limits.memory")
        request = memory_quantity_mib(aiperf_resources["requests"]["memory"],
                                      "aiperf_resources.requests.memory")
        limit = memory_quantity_mib(aiperf_resources["limits"]["memory"],
                                    "aiperf_resources.limits.memory")
        if request > limit:
            raise ValueError("aiperf_resources.requests.memory must not exceed limits.memory")
    hf_secret = config.get("hf_secret")
    if hf_secret is not None:
        if not isinstance(hf_secret, dict) or set(hf_secret) != {"source_namespace", "name"}:
            raise ValueError("hf_secret needs exactly source_namespace and name")
        required_name(hf_secret["name"], "hf_secret.name")
        required_name(hf_secret["source_namespace"], "hf_secret.source_namespace")
    admission = config.get("admission", "kueue")
    if admission not in ("kueue", "direct"):
        raise ValueError(f"admission must be kueue or direct (got {admission!r})")
    config["admission"] = admission
    if admission == "direct":
        if "benchmark_queue" in config or "campaign_queue" in config:
            raise ValueError("benchmark_queue and campaign_queue require admission kueue; "
                             "direct admission schedules Jobs without a queue")
    else:
        for key in ("benchmark_queue", "campaign_queue"):
            required_name(config.get(key), key)
    hardware = config.get("node_hardware")
    if hardware is not None:
        if not isinstance(hardware, dict) or not all(
                isinstance(node, str) and node and isinstance(facts, dict) and facts
                and set(facts) <= {"gpu_product", "gpu_memory", "gpus"}
                for node, facts in hardware.items()):
            raise ValueError("node_hardware must map node names to gpu_product, "
                             "gpu_memory, and gpus facts")
        for node, facts in hardware.items():
            for key in ("gpu_product", "gpu_memory"):
                if key in facts and not isinstance(facts[key], str):
                    raise ValueError(f"node_hardware[{node}].{key} must be the node's label value")
            if "gpus" in facts and (type(facts["gpus"]) is not int or facts["gpus"] < 1):
                raise ValueError(f"node_hardware[{node}].gpus must be the node's allocatable GPU count")
    router = config.get("router")
    if router is not None:
        if "release" in router:
            raise ValueError("router.release is not configurable; the release name is "
                             "derived from the campaign id")
        if not isinstance(router, dict) or "values" not in router or set(router) - {"chart", "version", "values"}:
            raise ValueError("router needs a values list; chart and version are optional")
        chart = router.get("chart", ROUTER_CHART)
        if not isinstance(chart, str) or len(chart) > 512 or not re.fullmatch(r"(?:oci|https)://\S+|\./?\S+", chart):
            raise ValueError("router.chart must be an OCI or HTTPS chart reference or a path inside the llm-d checkout")
        if "@sha256:" in chart and "version" in router:
            raise ValueError("router.version cannot combine with a digest-pinned router.chart")
        version = router.get("version", ROUTER_CHART_VERSION)
        if not isinstance(version, str) or not version or len(version) > 63 or re.search(r"\s", version):
            raise ValueError("router.version must be a chart version")
        values = router["values"]
        if not isinstance(values, list) or not 1 <= len(values) <= 8:
            raise ValueError("router.values must contain 1-8 entries")
        for path in values:
            if not isinstance(path, str) or not path or len(path) > 512 or Path(path).is_absolute() \
                    or ".." in Path(path).parts or not path.endswith((".yaml", ".yml")):
                raise ValueError("router.values entries must be relative .yaml paths inside the llm-d checkout")
    deployment = config.get("deployment", "managed")
    if deployment not in ("managed", "external"):
        raise ValueError(f"deployment must be managed or external (got {deployment!r})")
    config["deployment"] = deployment
    if deployment == "external" and router is not None:
        raise ValueError("router requires deployment managed; deployment external benchmarks "
                         "the endpoint named by base_url")
    images = config.get("vllm_images")
    if deployment == "external":
        for key in ("vllm_image", "vllm_images", "builds", "build_repo"):
            if key in config:
                raise ValueError(f"{key} requires deployment managed; deployment external "
                                 "deploys no serving Pods")
    elif images is not None:
        if "vllm_image" in config:
            raise ValueError("vllm_images cannot be combined with vllm_image")
        if "builds" in config or "build_repo" in config:
            raise ValueError("vllm_images cannot be combined with builds or build_repo")
    else:
        image_reference(config.get("vllm_image"), "vllm_image")
    if "base_url" in config:
        url = config["base_url"]
        if not isinstance(url, str) or len(url) > 512:
            raise ValueError("base_url must be an HTTP(S) model API URL")
        parsed = urlsplit(url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment or not parsed.path.endswith("/v1"):
            raise ValueError("base_url must be an HTTP(S) model API URL ending in /v1 without credentials")
    elif router is not None:
        # A campaign-managed router owns its own service, so the benchmark
        # endpoint is derived from the campaign's release name instead of a
        # shared install.
        config["base_url"] = epp_service_url(config["id"], config["namespace"])
    if deployment == "external" and "base_url" not in config:
        raise ValueError("deployment external needs base_url naming the existing "
                         "deployment's model API URL")
    if "monitoring" in config:
        monitoring = config["monitoring"]
        remote_keys = {"grafana_url", "auth_secret", "dashboard_uid"}
        local_keys = {"grafana_namespace", "grafana_service", "auth_secret", "dashboard_uid"}
        local_keys_with_prometheus = local_keys | {"prometheus_service"}
        if not isinstance(monitoring, dict) or set(monitoring) not in (
                remote_keys, local_keys, local_keys_with_prometheus):
            raise ValueError("monitoring needs either grafana_url or grafana_namespace/grafana_service, plus auth_secret and dashboard_uid")
        if "grafana_url" in monitoring:
            url = monitoring["grafana_url"]
            if not isinstance(url, str) or len(url) > 512:
                raise ValueError("monitoring.grafana_url must be an HTTP(S) URL")
            parsed = urlsplit(url)
            if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
                raise ValueError("monitoring.grafana_url must be an HTTP(S) URL without credentials")
        else:
            required_name(monitoring["grafana_namespace"], "monitoring.grafana_namespace")
            required_name(monitoring["grafana_service"], "monitoring.grafana_service")
            if "prometheus_service" in monitoring:
                required_name(monitoring["prometheus_service"], "monitoring.prometheus_service")
            elif monitoring["grafana_namespace"] == config["namespace"]:
                raise ValueError("monitoring.prometheus_service is required when monitoring.grafana_namespace "
                                 "matches the campaign namespace")
        required_name(monitoring["auth_secret"], "monitoring.auth_secret")
        uid = monitoring["dashboard_uid"]
        if not isinstance(uid, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", uid):
            raise ValueError("monitoring.dashboard_uid must be a Grafana dashboard UID")
    source = config.get("source")
    if not isinstance(source, dict) or set(source) != {"repo", "ref"}:
        raise ValueError("source needs repo and ref")
    git_repo(source["repo"], "source.repo")
    ref = source["ref"]
    if not isinstance(ref, str) or not GIT_REF.fullmatch(ref) or ".." in ref or ref.endswith(".lock"):
        raise ValueError("source.ref must be a branch, tag, or commit")
    for key, default, low, high in (("rollout_timeout_seconds", 3600, 60, 21600),
                                    ("admission_timeout_seconds", 3600, 60, 21600),
                                    ("cleanup_timeout_seconds", 600, 60, 3600)):
        config[key] = bounded_int(config.get(key, default), key, low, high)
    if type(config.get("continue_on_failure", False)) is not bool:
        raise ValueError("continue_on_failure must be a boolean")
    config.setdefault("continue_on_failure", False)
    if type(config.get("require_monitoring", "monitoring" in config)) is not bool:
        raise ValueError("require_monitoring must be a boolean")
    config.setdefault("require_monitoring", "monitoring" in config)
    if config["require_monitoring"] and "monitoring" not in config:
        raise ValueError("require_monitoring needs a monitoring block")
    overlays = config.get("overlays")
    benchmarks = config.get("benchmarks")
    if not isinstance(overlays, list) or not overlays or len(overlays) > 32:
        raise ValueError("overlays must contain 1-32 entries")
    if not isinstance(benchmarks, list) or len(benchmarks) > 8:
        raise ValueError("benchmarks must contain 0-8 entries")
    if not benchmarks and deployment == "external":
        raise ValueError("deployment external needs at least one benchmark entry")
    builds = config.get("builds")
    if builds is not None:
        if not isinstance(builds, list) or not 1 <= len(builds) <= 16:
            raise ValueError("builds must contain 1-16 entries")
        has_vllm_steps = any(isinstance(build, dict) and bool(build.get("steps")) for build in builds)
        if has_vllm_steps or "build_repo" in config:
            git_repo(config.get("build_repo"), "build_repo")
        build_names = set()
        for build in builds:
            if not isinstance(build, dict) or "name" not in build or set(build) - {"name", "steps", "deepep", "native", "arch"}:
                raise ValueError("each build needs a name; steps, deepep, native, and arch are optional")
            name = required_name(build["name"], "build.name")
            if name in build_names:
                raise ValueError(f"duplicate build: {name}")
            build_names.add(name)
            if "steps" in build:
                validate_steps(build["steps"], f"build {name}.steps")
            validate_native(build, f"build {name}")
            if "deepep" in build:
                validate_deepep(build["deepep"], f"build {name}.deepep")
            if "arch" in build:
                validate_build_arch(build["arch"], f"build {name}.arch")
        if len(builds) * len(overlays) > 128:
            raise ValueError("builds x overlays may not exceed 128 combinations")
    elif "build_repo" in config:
        raise ValueError("build_repo requires builds")
    if images is not None:
        if not isinstance(images, list) or not 1 <= len(images) <= 16:
            raise ValueError("vllm_images must contain 1-16 entries")
        image_names = set()
        for entry in images:
            if not isinstance(entry, dict) or set(entry) != {"name", "image"}:
                raise ValueError("each vllm_images entry needs exactly a name and an image")
            name = required_name(entry["name"], "vllm_images.name")
            if name in image_names:
                raise ValueError(f"duplicate vllm_images entry: {name}")
            image_names.add(name)
            image_reference(entry["image"], f"vllm_images {name} image")
        if len(images) * len(overlays) > 128:
            raise ValueError("vllm_images x overlays may not exceed 128 combinations")
    seen = set()
    for overlay in overlays:
        if deployment == "external":
            required = {"name", "model_label", "pod_selector", "expected_pods"}
            optional = {"dimensions", "model_label_key"}
            shape = ("deployment external overlays need name, model_label, pod_selector, and "
                     "expected_pods; dimensions and model_label_key are optional")
        else:
            required = {"name", "path", "model_label", "pod_selector", "expected_pods"}
            optional = {"build", "dimensions", "vllm_cli_args", "vllm_env", "lws_groups", "model_label_key", "manifest_yaml"}
            shape = ("each overlay needs name, path, model_label, pod_selector, expected_pods; "
                     "build/dimensions/vllm_cli_args/vllm_env/lws_groups/model_label_key/manifest_yaml are optional")
        if not isinstance(overlay, dict) or not required.issubset(overlay) or set(overlay) - required - optional:
            raise ValueError(shape)
        name = required_name(overlay["name"], "overlay.name")
        if name in seen:
            raise ValueError(f"duplicate overlay: {name}")
        seen.add(name)
        if "manifest_yaml" in overlay:
            if not isinstance(overlay["manifest_yaml"], str):
                raise ValueError(f"overlay {name}.manifest_yaml must contain YAML text")
            validate_manifest(overlay["manifest_yaml"], config["namespace"])
        if "path" in overlay:
            path = overlay["path"]
            if not isinstance(path, str) or not path or Path(path).is_absolute() or ".." in Path(path).parts:
                raise ValueError(f"overlay {name} path must be relative to the llm-d repository")
        for key in ("model_label", "pod_selector"):
            if not isinstance(overlay[key], str) or not overlay[key].strip() or "\n" in overlay[key]:
                raise ValueError(f"overlay {name} requires {key}")
        if deployment == "managed":
            owner = f"{CAMPAIGN_ID_LABEL}={config['id']}"
            selectors = [part.strip() for part in overlay["pod_selector"].split(",")
                         if not part.strip().startswith(f"{CAMPAIGN_ID_LABEL}=")]
            overlay["pod_selector"] = ",".join([*selectors, owner])
        if "model_label_key" in overlay and (not isinstance(overlay["model_label_key"], str)
                                             or not re.fullmatch(r"(?:[a-z0-9]([-a-z0-9.]{0,61}[a-z0-9])?/)?"
                                                                 r"[A-Za-z0-9]([-A-Za-z0-9_.]{0,61}[A-Za-z0-9])?",
                                                                 overlay["model_label_key"])):
            raise ValueError(f"overlay {name} model_label_key must be a Kubernetes label key")
        # 0 admits build-only overlay variants whose serving is scaled to
        # zero: readiness passes with no Pods and the case fails at the
        # benchmark instead of burning the rollout timeout.
        bounded_int(overlay["expected_pods"], "expected_pods",
                    1 if deployment == "external" or not benchmarks else 0, 1000)
        if "lws_groups" in overlay:
            groups = overlay["lws_groups"]
            if not isinstance(groups, dict) or not groups or len(groups) > 8:
                raise ValueError(f"overlay {name}.lws_groups must map serving roles to replica counts and group sizes")
            for role, group in groups.items():
                if not isinstance(role, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,62}", role):
                    raise ValueError(f"overlay {name}.lws_groups has an invalid role")
                if not isinstance(group, dict) or set(group) != {"replicas", "size"}:
                    raise ValueError(f"overlay {name}.lws_groups.{role} needs replicas and size")
                bounded_int(group["replicas"], f"overlay {name}.lws_groups.{role}.replicas", 1, 1000)
                bounded_int(group["size"], f"overlay {name}.lws_groups.{role}.size", 1, 1000)
        if "vllm_cli_args" in overlay:
            role_args = overlay["vllm_cli_args"]
            if not isinstance(role_args, dict) or not role_args or len(role_args) > 8:
                raise ValueError(f"overlay {name}.vllm_cli_args must map serving roles to CLI arguments")
            for role, args in role_args.items():
                if not isinstance(role, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,62}", role):
                    raise ValueError(f"overlay {name}.vllm_cli_args has an invalid role")
                if not isinstance(args, list) or not args or len(args) > 16 or any(
                    not isinstance(arg, str)
                    # vLLM flags such as --compilation-config carry JSON
                    # values, so brackets and a longer body are allowed.
                    or not re.fullmatch(r"-{1,2}[A-Za-z0-9][A-Za-z0-9_.=:\"{}\[\],-]{0,1023}", arg)
                    for arg in args
                ):
                    raise ValueError(f"overlay {name}.vllm_cli_args.{role} must contain simple CLI flags")
        if "vllm_env" in overlay:
            role_env = overlay["vllm_env"]
            if not isinstance(role_env, dict) or not role_env or len(role_env) > 8:
                raise ValueError(f"overlay {name}.vllm_env must map serving roles to environment variables")
            for role, values in role_env.items():
                if not isinstance(role, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,62}", role):
                    raise ValueError(f"overlay {name}.vllm_env has an invalid role")
                if not isinstance(values, dict) or not values or len(values) > 32 or any(
                    not isinstance(key, str) or not re.fullmatch(r"[A-Z_][A-Z0-9_]{0,127}", key) or
                    not isinstance(value, str) or len(value) > 1024
                    for key, value in values.items()
                ):
                    raise ValueError(f"overlay {name}.vllm_env.{role} must map environment names to strings")
        dimensions = overlay.get("dimensions", {})
        reserved = {"build", "image", "overlay", "tool", "sample", "concurrency", "status", "requests_per_s",
                    "output_tokens_per_s", "ttft_p90", "itl_p90", "artifacts", "error",
                    "successful_requests", "error_requests", "requests_unit", "output_tokens_unit",
                    "ttft_unit", "itl_unit", "report", "llm_d_commit", "vllm_commits",
                    "deepep_commit", "vllm_image"}
        if not isinstance(dimensions, dict) or len(dimensions) > 16 or any(
            not isinstance(key, str) or not DIMENSION_NAME.fullmatch(key) or key in reserved or
            not isinstance(value, (str, int, float, bool)) or len(str(value)) > 80
            for key, value in dimensions.items()
        ):
            raise ValueError(f"overlay {name}.dimensions must map short names to scalar values")
        if (builds is not None or images is not None) and "build" in overlay:
            raise ValueError("top-level builds or vllm_images cannot be combined with per-overlay build")
        if "build" in overlay:
            build = overlay["build"]
            if not isinstance(build, dict) or not build or set(build) - {"repo", "steps", "deepep", "native", "arch", "vendor_deepgemm", "vendor_flashmla"}:
                raise ValueError(f"overlay {name} build may contain repo, steps, deepep, native, arch, vendor_deepgemm, or vendor_flashmla")
            if "steps" in build:
                validate_steps(build["steps"], f"overlay {name} build.steps")
                git_repo(build.get("repo"), f"overlay {name} build.repo")
            elif "repo" in build:
                git_repo(build["repo"], f"overlay {name} build.repo")
            validate_native(build, f"overlay {name} build")
            if "deepep" in build:
                validate_deepep(build["deepep"], f"overlay {name} build.deepep")
            if "arch" in build:
                validate_build_arch(build["arch"], f"overlay {name} build.arch")
    tools: set[str] = set()
    profile_roles: list[str] = []
    for bench in benchmarks:
        if not isinstance(bench, dict):
            raise ValueError("benchmark entries must be objects")
        if bench.get("tool") == "vllm-profile":
            # Nested tools may repeat across entries: profiling prefill and
            # decode in one campaign runs the same load twice under distinct
            # role-scoped run IDs.
            validate_profile_entry(bench, "vllm-profile entry")
            profile_roles.append(bench["role"])
            continue
        tool = validate_benchmark_entry(bench, "benchmark entry")
        if tool in tools:
            raise ValueError(f"duplicate benchmark tool: {tool}")
        tools.add(tool)
    if "aggregate" in profile_roles and len(profile_roles) > 1:
        raise ValueError("vllm-profile role aggregate cannot be combined with prefill or decode entries")
    if len("campaign-" + config["id"]) > 63:
        raise ValueError("campaign ID is too long for Kubernetes Job/ConfigMap names")
    combined_names = set()
    variants = builds if builds is not None else images
    if not benchmarks:
        planned = len(variants) * len(overlays) if variants else len(overlays)
        if planned != 1:
            raise ValueError(f"a deploy-only campaign (empty benchmarks) deploys exactly one "
                             f"case and keeps it; this recipe plans {planned} cases")
    run_id_tools = set(tools)
    seen_labels: set[tuple[str, str]] = set()
    for entry in benchmarks:
        if entry.get("tool") == "vllm-profile":
            suffix = profile_suffix(entry)
            run_id_tools |= {f"vllm-profile-{entry['role']}{suffix}-{nested['tool']}"
                             for nested in entry["benchmarks"]}
            label_key = (entry["role"], entry.get("label") or "")
            if label_key in seen_labels:
                raise ValueError(f"vllm-profile entries repeat the {entry['role']} label "
                                 f"{entry.get('label')!r}; give each entry its own label")
            seen_labels.add(label_key)
    for overlay in overlays:
        names = [f"{variant['name']}-{overlay['name']}" for variant in variants] if variants else [overlay["name"]]
        for name in names:
            if name in combined_names:
                raise ValueError(f"build/overlay combination name collides: {name}")
            combined_names.add(name)
            if any(len(f"{config['id']}-{name}-{tool}") > 120 for tool in run_id_tools):
                raise ValueError("campaign/build/overlay names produce a run ID longer than 120 characters")
            for entry in benchmarks:
                if entry.get("tool") != "vllm-profile":
                    continue
                for prefix in session_prefixes(config["id"], name, entry):
                    if not PROFILE_PREFIX_RE.fullmatch(prefix):
                        raise ValueError(f"campaign/build/overlay names produce a profile prefix over 128 "
                                         f"characters for the {entry['role']} vllm-profile entry")
    return config


def load_config(path: Path, follow: bool = False) -> dict[str, Any]:
    """The campaign config at ``path``, validated unless it names a past run.

    Follow actions (watch, stop, download) read the config of record for a run
    that already happened; it was validated at submit time, and rules that
    changed since must not make old campaigns impossible to stop or download.
    """
    config = json.loads(path.read_text())
    if follow:
        for key in ("id", "namespace"):
            if not isinstance(config.get(key), str) or not config[key]:
                raise ValueError(f"campaign config {path} has no {key}")
        return config
    return validate_config(config)


def sweep_variants(config: dict[str, Any]) -> list[dict[str, Any] | None]:
    """The vLLM runtime cases to deploy: build variants, image variants, or one plain case."""
    if "builds" in config:
        return list(config["builds"])
    return list(config.get("vllm_images") or [None])


def sample_names(concurrencies: list[int]) -> list[str]:
    """Sweep sample names: c<N>, or c<N>-r<M> when a concurrency repeats."""
    counts = Counter(concurrencies)
    seen: Counter[int] = Counter()
    names = []
    for concurrency in concurrencies:
        seen[concurrency] += 1
        names.append(f"c{concurrency}" if counts[concurrency] == 1 else f"c{concurrency}-r{seen[concurrency]}")
    return names


def session_prefixes(campaign_id: str, case: str, entry: dict[str, Any]) -> list[str]:
    """Per-sample session prefixes a vllm-profile bracket opens on one case.

    The point's named sample only, or one per sample of the point benchmark's
    sweep when the point names none; the launchers compose the same strings
    stage by stage.
    """
    point = entry["point"]
    if point["benchmark"] == "nyann":
        # A nyann Job runs every stage in one process, so its trace names
        # carry no stage.
        names = [f"{campaign_id}-{case}-{entry['role']}"]
    else:
        point_bench = next(bench for bench in entry["benchmarks"] if bench["tool"] == point["benchmark"])
        stages = [point["sample"]] if "sample" in point else sample_names(point_bench["concurrencies"])
        names = [f"{campaign_id}-{case}-{stage}-{entry['role']}" for stage in stages]
    suffix = profile_suffix(entry)
    return [name + suffix for name in names]


def run_profile_script(config: dict[str, Any], overlay: dict[str, Any], entry: dict[str, Any],
                       action: str, prefix: str) -> None:
    """Post one start or stop of the entry's role session from the runner."""
    env = os.environ.copy()
    env.update({"VLLM_PROFILE_NAMESPACE": config["namespace"],
                "VLLM_PROFILE_MODEL_LABEL": overlay["model_label"],
                "VLLM_PROFILE_ROLE": entry["role"],
                "VLLM_PROFILE_PREFIX": prefix})
    # Without the overlay's selector the discovery falls back to the model
    # label alone and demands every campaign's pods ready at once.
    env["LIVE_SERVING_SELECTOR"] = serving_selector(overlay)
    for point_key, env_key in (("max_iterations", "VLLM_PROFILE_MAX_ITERATIONS"),
                               ("delay_iterations", "VLLM_PROFILE_DELAY_ITERATIONS")):
        if point_key in entry["point"]:
            env[env_key] = str(entry["point"][point_key])
    call([sys.executable, str(ROOT / "vllm_profile.py"), action], env=env)


@contextmanager
def driver_profile_session(config: dict[str, Any], overlay: dict[str, Any],
                           entry: dict[str, Any], prefix: str) -> Iterator[None]:
    """Bracket one whole Job with a single profiler session on the entry's role."""
    run_profile_script(config, overlay, entry, "start", prefix)
    try:
        yield
    finally:
        run_profile_script(config, overlay, entry, "stop", prefix)


def profile_entries(config: dict[str, Any]) -> list[dict[str, Any]]:
    """The campaign's vllm-profile entries, in configured order."""
    return [bench for bench in config["benchmarks"] if bench.get("tool") == "vllm-profile"]


def effective_benchmarks(config: dict[str, Any]) -> list[dict[str, Any]]:
    """Benchmarks with vllm-profile entries expanded to their nested loads."""
    flattened: list[dict[str, Any]] = []
    for bench in config["benchmarks"]:
        flattened.extend(bench["benchmarks"] if bench.get("tool") == "vllm-profile" else [bench])
    return flattened


def iter_cases(config: dict[str, Any]) -> Iterator[tuple[dict[str, Any] | None, dict[str, Any], str]]:
    """Yield (variant, overlay, case name) for every planned deployment."""
    for variant in sweep_variants(config):
        for overlay in config["overlays"]:
            name = f"{variant['name']}-{overlay['name']}" if variant else overlay["name"]
            yield variant, overlay, name


def make_case_record(variant: dict[str, Any] | None, overlay: dict[str, Any], name: str,
                     status: str) -> dict[str, Any]:
    """Initialize one deployment record for the campaign summary."""
    record: dict[str, Any] = {"name": name, "overlay": overlay["name"],
                              "dimensions": overlay.get("dimensions", {}),
                              "status": status, "benchmarks": []}
    if variant:
        if "image" in variant:
            record["image"] = variant["name"]
            record["vllm_image"] = variant["image"]
        else:
            record["build"] = variant["name"]
    return record


def case_label(record: dict[str, Any], summary: dict[str, Any]) -> str:
    """One human identity for a case, used by charts and the run identity table."""
    build = record.get("vllm_build_inputs", {})
    steps = build.get("steps", [])
    identity = " + ".join(f"{step['ref']}@{step['commit'][:12]}" for step in steps)
    dimensions = ", ".join(f"{key}={value}" for key, value in sorted(record.get("dimensions", {}).items()))
    if "external_deployment" in record:
        label = f"external deployment / {record.get('overlay', record['name'])}"
        label += f" — {record['external_deployment']}"
    else:
        label = f"{record.get('build') or record.get('image') or 'nightly'} / {record.get('overlay', record['name'])}"
        label += f" — vLLM {identity or record.get('vllm_image') or summary.get('vllm_image', 'nightly image')}"
    if dimensions:
        label += f" ({dimensions})"
    return label


def fetch_source(source: dict[str, str]) -> tuple[Path, str]:
    """Resolve one fork/ref once, so every overlay uses the same exact commit."""
    checkout = Path(tempfile.mkdtemp(prefix="llmd-campaign-"))
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    try:
        call(["git", "init", "-q", str(checkout)], env=env, timeout=60)
        call(["git", "-C", str(checkout), "remote", "add", "origin", source["repo"]], env=env, timeout=60)
        call(["git", "-C", str(checkout), "fetch", "--depth", "1", "origin", source["ref"]], env=env, timeout=600)
        call(["git", "-C", str(checkout), "checkout", "-q", "--detach", "FETCH_HEAD"], env=env, timeout=120)
        commit = call(["git", "-C", str(checkout), "rev-parse", "HEAD"], env=env, timeout=60).stdout.strip()
        if not re.fullmatch(r"[0-9a-f]{40}", commit):
            raise RuntimeError("could not resolve source commit")
        return checkout, commit
    except Exception:
        shutil.rmtree(checkout)
        raise


def resolve_build(build: dict[str, Any], pins: dict[tuple[str, str], str] | None = None) -> dict[str, Any]:
    """Pin requested source branches; an empty list uses the runtime image."""
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    if pins is None:
        pins = {}
    steps = build.get("steps", [])
    repo = build.get("repo")
    for step in steps:
        if "commit" in step:
            pins[(repo, f"refs/heads/{step['ref']}")] = step["commit"]
    refs = [f"refs/heads/{step['ref']}" for step in steps]
    unresolved = list(dict.fromkeys(ref for ref in refs if (repo, ref) not in pins))
    if unresolved:
        result = call(["git", "ls-remote", "--exit-code", "--heads", repo, *unresolved], env=env, timeout=120)
        resolved = {}
        for line in result.stdout.strip().splitlines():
            fields = line.split("\t")
            if len(fields) != 2 or not re.fullmatch(r"[0-9a-f]{40}", fields[0]) or fields[1] not in unresolved:
                raise RuntimeError("vLLM branch resolution returned an unexpected ref")
            resolved[fields[1]] = fields[0]
        if any(ref not in resolved for ref in unresolved):
            raise RuntimeError(f"could not resolve vLLM branches: {', '.join(ref for ref in unresolved if ref not in resolved)}")
        pins.update({(repo, ref): commit for ref, commit in resolved.items()})
    result = {"mode": "source" if steps else "nightly", "steps": [
        {"ref": step["ref"], "action": step["action"], "commit": pins[(repo, f"refs/heads/{step['ref']}")]}
        for step in steps]}
    if steps:
        result["repo"] = repo
    if build.get("native"):
        result["native"] = True
    if build.get("arch"):
        result["arch"] = build["arch"]
    if build.get("vendor_deepgemm"):
        result["vendor_deepgemm"] = True
    if build.get("vendor_flashmla"):
        result["vendor_flashmla"] = True
    if "deepep" in build:
        recipe = build["deepep"]
        ref = f"refs/heads/{recipe['ref']}"
        if (recipe["repo"], ref) not in pins:
            remote = call(["git", "ls-remote", "--exit-code", "--heads", recipe["repo"], ref], env=env, timeout=120).stdout.strip()
            match = re.fullmatch(r"([0-9a-f]{40})\t" + re.escape(ref), remote)
            if not match:
                raise RuntimeError(f"could not resolve DeepEP branch {recipe['ref']}")
            pins[(recipe["repo"], ref)] = match.group(1)
        result["deepep"] = {"repo": recipe["repo"], "ref": recipe["ref"], "commit": pins[(recipe["repo"], ref)]}
    return result


def validate_manifest(rendered: str, namespace: str) -> None:
    documents = list(yaml.safe_load_all(rendered))
    if not documents:
        raise ValueError("overlay rendered no resources")
    for item in documents:
        if not isinstance(item, dict) or not item.get("kind") or not isinstance(item.get("metadata"), dict):
            raise ValueError("overlay contains a malformed resource")
        kind = item["kind"]
        if kind in CLUSTER_SCOPED:
            raise ValueError(f"cluster-scoped {kind} is not allowed in a campaign overlay")
        metadata = item["metadata"]
        if not metadata.get("name") or metadata.get("namespace", namespace) != namespace:
            raise ValueError(f"{kind} must have a name and stay in namespace {namespace}")


def kube(namespace: str, *args: str, **kwargs: Any) -> subprocess.CompletedProcess[str]:
    if args and args[0] == "logs":
        # Workload progress output can contain arbitrary bytes from a model
        # response; decoding must not abort campaign monitoring or previews.
        kwargs.setdefault("errors", "replace")
    return call(["kubectl", "-n", namespace, *args], **kwargs)


# How long a poll-loop kubectl call keeps retrying through transient failures
# (laptop Wi-Fi blips, API-server hiccups) before giving up for real.
TRANSIENT_KUBECTL_SECONDS = 300
# Laptop-side watch/download kubectl calls are bounded so a wedged connection
# (VPN drop, half-open TCP) surfaces as a retryable failure, not a silent hang.
WATCH_KUBECTL_SECONDS = 300
# The single watch sync exec also carries the payload, so it gets the transfer
# bound rather than the metadata one.
SYNC_KUBECTL_SECONDS = 1800
# A scheduled serving Pod whose containers were never created for this long
# sits on a node whose kubelet stopped servicing pods; the node still reports
# Ready, so only the age of the missing containers exposes it.
STALLED_CONTAINER_WARN_SECONDS = 900
# kubectl errors that are real answers, not blips: the object is gone, or a
# wait condition legitimately timed out. Retrying these would only add delay.
NON_RETRYABLE_KUBECTL = ("(NotFound)", "timed out waiting for the condition")


def kube_eventually(namespace: str, *args: str, timeout: int = TRANSIENT_KUBECTL_SECONDS,
                    **kwargs: Any) -> subprocess.CompletedProcess[str]:
    """kubectl for poll loops: transient API failures retry, real errors raise.

    Retries with 5-to-60-second backoff while consecutive failures stay under
    ``timeout`` seconds, so a seconds-long connectivity blip cannot fail a
    healthy in-flight benchmark (the failure mode that orphaned a full day of
    serving GPUs).
    """
    deadline = time.monotonic() + timeout
    delay = 5.0
    while True:
        try:
            return kube(namespace, *args, **kwargs)
        except RuntimeError as exc:
            if any(marker in str(exc) for marker in NON_RETRYABLE_KUBECTL) or time.monotonic() >= deadline:
                raise
            print(f"kubectl {' '.join(args)} failed; retrying in {int(delay)}s: {exc}",
                  file=sys.stderr, flush=True)
            time.sleep(delay)
            delay = min(delay * 2, 60.0)


# A create that the API server times out on may still have committed, so a
# retry has to recognize its own earlier attempt rather than fail on it.
RETRYABLE_CREATE_KUBECTL = ("(Timeout)", "context deadline exceeded", "connection refused",
                            "connection reset", "Unable to connect", "i/o timeout", "EOF",
                            "TLS handshake timeout", "Client.Timeout exceeded")
SOURCE_SHA_ANNOTATION = "benchmark.llm-d.ai/source-sha256"


def kube_create(namespace: str, item: dict[str, Any], *,
                timeout: int = TRANSIENT_KUBECTL_SECONDS) -> None:
    """kubectl create for one object, retrying through API-server stalls.

    AlreadyExists is accepted only when the stored object carries this
    submission's source digest; an object from a different submission is
    refused rather than reused.
    """
    kind, name = item["kind"], item["metadata"]["name"]
    expected = item.get("metadata", {}).get("annotations", {}).get(SOURCE_SHA_ANNOTATION)
    if not expected:
        raise ValueError(f"{kind} {name} carries no {SOURCE_SHA_ANNOTATION} "
                         "to verify an AlreadyExists against")
    deadline = time.monotonic() + timeout
    delay = 5.0
    while True:
        result = kube(namespace, "create", "-f", "-", input_text=json.dumps(item),
                      check=False, timeout=WATCH_KUBECTL_SECONDS)
        if not result.returncode:
            return
        error = (result.stderr + result.stdout).strip()
        if "(AlreadyExists)" in error:
            stored = json.loads(kube(namespace, "get", kind.lower(), name, "-o", "json",
                                     timeout=WATCH_KUBECTL_SECONDS).stdout)
            digest = stored.get("metadata", {}).get("annotations", {}).get(SOURCE_SHA_ANNOTATION)
            if digest == expected:
                return
            raise RuntimeError(f"kubectl create {kind} {name} found an existing object whose "
                               f"{SOURCE_SHA_ANNOTATION} is {digest or 'absent'}; refusing to reuse it")
        if not any(marker in error for marker in RETRYABLE_CREATE_KUBECTL) or time.monotonic() >= deadline:
            raise RuntimeError(f"kubectl -n {namespace} create -f - failed "
                               f"({result.returncode}): {error}")
        print(f"kubectl create {kind} {name} stalled; retrying in {int(delay)}s: {error}",
              file=sys.stderr, flush=True)
        time.sleep(delay)
        delay = min(delay * 2, 60.0)


def kube_apply(namespace: str, manifest: Path, *,
               timeout: int = TRANSIENT_KUBECTL_SECONDS) -> None:
    """Apply a manifest, retrying transient API and admission failures."""
    deadline = time.monotonic() + timeout
    delay = 5.0
    while True:
        result = kube(namespace, "apply", "-f", str(manifest), check=False,
                      timeout=WATCH_KUBECTL_SECONDS)
        if not result.returncode:
            return
        error = (result.stderr + result.stdout).strip()
        if not any(marker in error for marker in RETRYABLE_CREATE_KUBECTL) \
                or time.monotonic() >= deadline:
            raise RuntimeError(f"kubectl -n {namespace} apply -f {manifest} failed "
                               f"({result.returncode}): {error}")
        print(f"kubectl apply {manifest} stalled; retrying in {int(delay)}s: {error}",
              file=sys.stderr, flush=True)
        time.sleep(delay)
        delay = min(delay * 2, 60.0)


def snapshot(namespace: str, selector: str) -> list[str]:
    data = json.loads(kube_eventually(namespace, "get", "pods", "-l", selector, "-o", "json").stdout)
    return sorted(f"{pod['metadata']['name']}:{pod['metadata']['uid']}" for pod in data["items"])


def build_configmap_names(campaign_id: str | None) -> tuple[str, str]:
    """Names of the injected vLLM build ConfigMaps, in (script, ref) order.

    Concurrent campaigns share a namespace, so fixed names would collide at
    the pre-apply ownership check and let one campaign read another's build
    inputs; a campaign-derived suffix keeps every recipe its own. ``None``
    keeps the unsuffixed names for callers outside a campaign."""
    if campaign_id is None:
        return "vllm-build", "vllm-build-ref"
    suffix = hashlib.sha256(campaign_id.encode()).hexdigest()[:8]
    return f"vllm-build-{suffix}", f"vllm-build-ref-{suffix}"


def build_commit(namespace: str, ref_configmap: str = "vllm-build-ref") -> str | None:
    output = kube(namespace, "get", "configmap", ref_configmap, "--ignore-not-found", "-o", "json").stdout.strip()
    if not output:
        return None
    data = json.loads(output)
    commit = data.get("data", {}).get("VLLM_BUILD_COMMIT", "")
    if not commit:
        return None
    if not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise RuntimeError(f"{ref_configmap} has no valid commit")
    return commit


def worker_pods(documents: list[Any]):
    """Yield (role, pod spec, serving container name) per serving Pod template:
    DisaggregatedSet roles by their role name, bare LeaderWorkerSets,
    Deployments and StatefulSets by their pods' llm-d.ai/role label (the label
    every runtime path selects on), falling back to the object name when the
    overlay labels no role. An RHOAI LLMInferenceService template carries no labels and names
    its serving container "main"; the operator injects the vllm serve command
    into exactly that container."""
    for item in documents:
        if not isinstance(item, dict):
            continue
        if item.get("kind") == "LeaderWorkerSet":
            spec = item.get("spec", {})
            template = spec.get("leaderWorkerTemplate", {}).get("workerTemplate", {})
            label = template.get("metadata", {}).get("labels", {}).get("llm-d.ai/role")
            roles = [(label or item.get("metadata", {}).get("name", ""), spec)]
        elif item.get("kind") == "DisaggregatedSet":
            roles = [(role.get("name", ""), role.get("spec", {})) for role in item.get("spec", {}).get("roles", [])
                     if isinstance(role, dict)]
        elif item.get("kind") in {"Deployment", "StatefulSet"}:
            template = item.get("spec", {}).get("template", {})
            label = template.get("metadata", {}).get("labels", {}).get("llm-d.ai/role")
            pod = template.get("spec")
            if isinstance(pod, dict):
                yield label or item.get("metadata", {}).get("name", ""), pod, "vllm"
            continue
        elif item.get("kind") == "LLMInferenceService":
            # spec.template is the bare pod spec itself; kubectl explain and the
            # serving.kserve.io/v1alpha2 webhook both reject a template.spec
            # or template.metadata underneath it
            spec = item.get("spec", {})
            pod = spec.get("template")
            if isinstance(pod, dict):
                prefill = spec.get("prefill")
                template = prefill.get("template") if isinstance(prefill, dict) else None
                if isinstance(template, dict):
                    # A P/D pair is two roles: the operator labels these pods
                    # llm-d.ai/role=prefill and =decode, which is what a profile
                    # entry targets and what trace collection selects on.
                    yield "prefill", template, "main"
                    yield "decode", pod, "main"
                    continue
                yield item.get("metadata", {}).get("name", ""), pod, "main"
            continue
        else:
            continue
        for role, spec in roles:
            pod = spec.get("leaderWorkerTemplate", {}).get("workerTemplate", {}).get("spec")
            if isinstance(pod, dict):
                yield role, pod, "vllm"


def apply_vllm_image(rendered: str, image: str) -> str:
    """Use the campaign's explicit runtime image in every vLLM worker."""
    documents = list(yaml.safe_load_all(rendered))
    workers = 0
    for _, pod, serving in worker_pods(documents):
        for container in pod.get("containers", []):
            if container.get("name") == serving:
                container["image"] = image
                workers += 1
    if not workers:
        raise ValueError("overlay has no serving container for vllm_image "
                         "(vllm container, or LLMInferenceService main)")
    return yaml.safe_dump_all(documents, sort_keys=False)


def apply_vllm_cli_args(rendered: str, role_args: dict[str, list[str]] | None) -> str:
    """Append explicit vLLM flags to selected serving roles, including DisaggregatedSet roles."""
    if not role_args:
        return rendered
    documents = list(yaml.safe_load_all(rendered))
    matched = set()
    for role, pod, serving in worker_pods(documents):
        if role not in role_args:
            continue
        containers = [container for container in pod.get("containers", []) if container.get("name") == serving]
        if len(containers) != 1:
            raise ValueError(f"role {role} needs exactly one vllm container for vllm_cli_args")
        container = containers[0]
        args = container.get("args")
        if container.get("command", [])[-2:] == ["/bin/bash", "-c"] and isinstance(args, list) and len(args) == 1:
            script = args[0]
            if not isinstance(script, str):
                raise ValueError(f"role {role} has no supported vllm serve command")
            # Shell-quote each flag so JSON values (e.g. --rope-scaling={...})
            # survive the bash -c script as a single argument.
            quoted = " ".join(shlex.quote(arg) for arg in role_args[role])
            wrapper = [index for index, line in enumerate(script.splitlines())
                       if line.lstrip().startswith("exec ") and '"$@"' in line]
            if "exec vllm serve" in script:
                args[0] = script.rstrip() + " " + quoted
            elif wrapper:
                # The disaggregated overlays build the serve arguments with
                # `set --` and re-exec vllm serve through their THP wrapper;
                # an exec never returns to the script tail, so the flags join
                # the positional arguments the wrapper passes on.
                lines = script.splitlines()
                lines.insert(wrapper[-1], f'set -- "$@" {quoted}')
                args[0] = "\n".join(lines)
            else:
                raise ValueError(f"role {role} has no supported vllm serve command")
        elif isinstance(args, list) and all(isinstance(arg, str) for arg in args):
            args.extend(role_args[role])
        else:
            raise ValueError(f"role {role} has no supported vllm arguments")
        matched.add(role)
    if matched != set(role_args):
        raise ValueError(f"vllm_cli_args roles missing from overlay: {sorted(set(role_args) - matched)}")
    return yaml.safe_dump_all(documents, sort_keys=False)


def apply_vllm_env(rendered: str, role_env: dict[str, dict[str, str]] | None) -> str:
    """Set explicit environment variables on selected vLLM serving roles."""
    if not role_env:
        return rendered
    documents = list(yaml.safe_load_all(rendered))
    matched = set()
    for role, pod, serving in worker_pods(documents):
        if role not in role_env:
            continue
        containers = [container for container in pod.get("containers", []) if container.get("name") == serving]
        if len(containers) != 1:
            raise ValueError(f"role {role} needs exactly one vllm container for vllm_env")
        environment = containers[0].setdefault("env", [])
        for key, value in role_env[role].items():
            environment[:] = [entry for entry in environment if entry.get("name") != key]
            environment.append({"name": key, "value": value})
        matched.add(role)
    if matched != set(role_env):
        raise ValueError(f"vllm_env roles missing from overlay: {sorted(set(role_env) - matched)}")
    return yaml.safe_dump_all(documents, sort_keys=False)


def apply_lws_groups(rendered: str, groups: dict[str, dict[str, int]] | None) -> str:
    """Set explicit LeaderWorkerSet replica and worker counts by serving role."""
    if not groups:
        return rendered
    documents = list(yaml.safe_load_all(rendered))
    matched: set[str] = set()
    for item in documents:
        if not isinstance(item, dict) or item.get("kind") != "LeaderWorkerSet":
            continue
        spec = item.get("spec", {})
        template = spec.get("leaderWorkerTemplate", {})
        role = (template.get("workerTemplate", {}).get("metadata", {}).get("labels", {})
                .get("llm-d.ai/role"))
        if role not in groups:
            continue
        if role in matched:
            raise ValueError(f"lws_groups role {role} matches multiple LeaderWorkerSets")
        spec["replicas"] = groups[role]["replicas"]
        template["size"] = groups[role]["size"]
        matched.add(role)
    if matched != set(groups):
        raise ValueError(f"lws_groups roles missing from overlay: {sorted(set(groups) - matched)}")
    return yaml.safe_dump_all(documents, sort_keys=False)


def profiler_flags(settings: dict[str, Any]) -> list[str]:
    """Render profiler_config as --profiler-config.* launch flags.

    The engine's argument parser rewrites these dotted flags into one JSON
    object, taking a single value token per flag: booleans and paths as
    ``key=value``, list fields as the comma-split ``key+=v1,v2`` form.
    """
    flags = ["--profiler-config.profiler=torch"]
    for key, value in settings.items():
        if key == "torch_profiler_activities":
            flags.append(f"--profiler-config.{key}+={','.join(value)}")
        elif isinstance(value, bool):
            flags.append(f"--profiler-config.{key}={'true' if value else 'false'}")
        else:
            flags.append(f"--profiler-config.{key}={value}")
    return flags


def apply_profiling(rendered: str, entries: list[dict[str, Any]]) -> str:
    """Arm the serving roles each vllm-profile entry targets.

    Every entry renders its own profiler_config as launch flags and sets
    VLLM_ENABLE_MULTINODE_PROFILING so a session start on any rank reaches
    every DP rank of that engine on the same step.
    """
    documents = list(yaml.safe_load_all(rendered))
    roles = sorted({role for role, _, _ in worker_pods(documents)})
    if not roles:
        raise ValueError("vllm-profile needs an overlay that serves vllm pods")
    disaggregated = any(isinstance(item, dict) and item.get("kind") == "DisaggregatedSet"
                        for item in documents)
    role_args: dict[str, list[str]] = {}
    role_env: dict[str, dict[str, str]] = {}
    for entry in entries:
        role = entry["role"]
        targets = roles if role == "aggregate" else [role]
        if disaggregated and role == "aggregate":
            raise ValueError(f"vllm-profile role aggregate cannot target the disaggregated "
                             f"roles {roles}; add one entry per role instead")
        missing = [target for target in targets if target not in roles]
        if missing:
            raise ValueError(f"vllm-profile role {missing[0]} is not served by this overlay; "
                             f"the overlay serves: {roles}")
        for target in targets:
            role_args[target] = profiler_flags(entry["profiler_config"])
            role_env[target] = {"VLLM_ENABLE_MULTINODE_PROFILING": "1"}
    rendered = apply_vllm_cli_args(rendered, role_args)
    return apply_vllm_env(rendered, role_env)


def prepare_overlay_manifest(rendered: str, config: dict[str, Any], overlay: dict[str, Any],
                             image: str | None = None) -> str:
    selected = image or config.get("vllm_image")
    if not selected:
        raise ValueError("campaign needs vllm_image or a per-case image")
    rendered = apply_lws_groups(rendered, overlay.get("lws_groups"))
    rendered = apply_vllm_image(rendered, selected)
    rendered = apply_vllm_cli_args(rendered, overlay.get("vllm_cli_args"))
    rendered = apply_vllm_env(rendered, overlay.get("vllm_env"))
    if profile_entries(config):
        rendered = apply_profiling(rendered, profile_entries(config))
    if config.get("excluded_nodes"):
        rendered = apply_node_exclusion(rendered, config["excluded_nodes"])
    return apply_campaign_ownership(rendered, config["id"])


def exclusion_affinity(spec: dict[str, Any], excluded: list[str]) -> None:
    """Keep a pod spec off the nodes the campaign config bans."""
    affinity = spec.setdefault("affinity", {})
    node_affinity = affinity.setdefault("nodeAffinity", {})
    required = node_affinity.setdefault("requiredDuringSchedulingIgnoredDuringExecution", {})
    terms = required.setdefault("nodeSelectorTerms", [])
    if not terms:
        terms.append({"matchExpressions": []})
    for term in terms:
        expressions = term.setdefault("matchExpressions", [])
        if not any(expression.get("key") == "kubernetes.io/hostname"
                   and expression.get("operator") == "NotIn" for expression in expressions):
            expressions.append({"key": "kubernetes.io/hostname", "operator": "NotIn",
                                "values": list(excluded)})


def apply_node_exclusion(rendered: str, excluded: list[str]) -> str:
    documents = list(yaml.safe_load_all(rendered))
    for _, pod, _ in worker_pods(documents):
        if isinstance(pod.get("containers"), list):
            exclusion_affinity(pod, excluded)
    workloads = {"Pod", "Job", "Deployment", "StatefulSet", "DaemonSet", "ReplicaSet"}
    for item in documents:
        if not isinstance(item, dict) or item.get("kind") not in workloads:
            continue
        spec = item.get("spec")
        if not isinstance(spec, dict):
            continue
        template = spec.get("template")
        pod_spec = spec if item["kind"] == "Pod" else (
            template.get("spec") if isinstance(template, dict) else None)
        if isinstance(pod_spec, dict) and isinstance(pod_spec.get("containers"), list):
            exclusion_affinity(pod_spec, excluded)
    return "\n---\n".join(yaml.safe_dump(item, sort_keys=False) for item in documents) + "\n"


def apply_campaign_ownership(rendered: str, campaign_id: str) -> str:
    documents = list(yaml.safe_load_all(rendered))

    def label_templates(value: Any) -> None:
        if isinstance(value, list):
            for item in value:
                label_templates(item)
            return
        if not isinstance(value, dict):
            return
        spec = value.get("spec")
        if isinstance(spec, dict) and isinstance(spec.get("containers"), list):
            value.setdefault("metadata", {}).setdefault("labels", {})[CAMPAIGN_ID_LABEL] = campaign_id
        template = value.get("template")
        if isinstance(template, dict) and isinstance(template.get("spec"), dict):
            template.setdefault("metadata", {}).setdefault("labels", {})[CAMPAIGN_ID_LABEL] = campaign_id
        selector = value.get("selector")
        if isinstance(selector, dict):
            match_labels = selector.get("matchLabels")
            if isinstance(match_labels, dict):
                match_labels[CAMPAIGN_ID_LABEL] = campaign_id
            elif all(isinstance(key, str) and isinstance(item, str)
                     for key, item in selector.items()):
                selector[CAMPAIGN_ID_LABEL] = campaign_id
        for item in value.values():
            label_templates(item)

    for item in documents:
        if not isinstance(item, dict) or not item.get("kind") or not isinstance(item.get("metadata"), dict):
            raise ValueError("campaign manifest contains a malformed resource")
        item["metadata"].setdefault("labels", {})[CAMPAIGN_ID_LABEL] = campaign_id
        if item.get("kind") == "LLMInferenceService":
            # The operator rejects template.metadata on this kind, so it reads
            # the pod labels off spec.labels and spec.prefill.labels instead.
            spec = item.get("spec")
            if not isinstance(spec, dict):
                raise ValueError("campaign manifest contains a malformed LLMInferenceService")
            spec.setdefault("labels", {})[CAMPAIGN_ID_LABEL] = campaign_id
            prefill = spec.get("prefill")
            if isinstance(prefill, dict):
                prefill.setdefault("labels", {})[CAMPAIGN_ID_LABEL] = campaign_id
        label_templates(item)
    return "\n---\n".join(yaml.safe_dump(item, sort_keys=False) for item in documents) + "\n"


def inject_vllm_build_script(rendered: str, build: dict[str, Any] | None = None,
                             cache_pvc: str | None = None, campaign_id: str | None = None) -> str:
    """Use the versioned campaign build recipe in both builder and serving Pods."""
    build = build or {"mode": "nightly", "steps": []}
    source_build = bool(build.get("steps"))
    deepep_build = "deepep" in build
    script_configmap, ref_configmap = build_configmap_names(campaign_id)
    documents = list(yaml.safe_load_all(rendered))
    candidates = []
    for item in documents:
        if not isinstance(item, dict) or item.get("kind") != "ConfigMap":
            continue
        for key, value in item.get("data", {}).items():
            if key.endswith(".sh") and isinstance(value, str) and all(
                marker in value for marker in ("VLLM_BUILD_COMMIT", "BUILD_VARIANT=", "/shared/vllm-build")
            ):
                candidates.append((item, key))
    if not candidates:
        if source_build or deepep_build:
            return inject_generic_build(documents, build, cache_pvc, campaign_id)
        return rendered
    if len(candidates) != 1:
        raise ValueError("overlay contains multiple vLLM wheel build scripts")
    script_map, old_key = candidates[0]
    old_name = script_map["metadata"]["name"]
    if old_name != script_configmap and any(
        isinstance(item, dict) and item.get("kind") == "ConfigMap" and item.get("metadata", {}).get("name") == script_configmap
        for item in documents
    ):
        raise ValueError("overlay already contains a conflicting vllm-build ConfigMap")
    script_map["metadata"]["name"] = script_configmap
    script_map["data"] = {
        "vllm-wheel-build.sh": (ROOT / "vllm-wheel-build.sh").read_text(),
        "deepep-wheel-build.sh": (ROOT / "deepep-wheel-build.sh").read_text(),
        "build-lib.sh": (ROOT / "build-lib.sh").read_text(),
    }
    ref_map = next((item for item in documents if isinstance(item, dict) and item.get("kind") == "ConfigMap" and
                    item.get("metadata", {}).get("name") in {"vllm-build-ref", ref_configmap}), None)
    if ref_map is None and source_build:
        raise ValueError("vLLM build script requires a vllm-build-ref ConfigMap")
    if ref_map is None and deepep_build:
        ref_map = {"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": ref_configmap}, "data": {}}
        documents.append(ref_map)
    elif ref_map is not None:
        ref_map["metadata"]["name"] = ref_configmap
    if ref_map is not None:
        data = ref_map.setdefault("data", {})
        for key in ("VLLM_BUILD_REF", "VLLM_BUILD_COMMIT", "VLLM_BUILD_REPO", "VLLM_BUILD_REFS",
                    "VLLM_BUILD_ACTIONS", "VLLM_BUILD_SHAS", "DEEPEP_BUILD_REPO", "DEEPEP_BUILD_REF",
                    "DEEPEP_BUILD_COMMIT", "VLLM_BUILD_ARCH", "VLLM_BUILD_VENDOR_DEEPGEMM",
                    "VLLM_BUILD_VENDOR_FLASHMLA"):
            data.pop(key, None)
        data["DEEPEP_BUILD_ENABLED"] = "1" if deepep_build else "0"
        data["VLLM_BUILD_ARCH"] = build.get("arch", "9.0")
        data["VLLM_BUILD_VENDOR_DEEPGEMM"] = "1" if build.get("vendor_deepgemm") else "0"
        data["VLLM_BUILD_VENDOR_FLASHMLA"] = "1" if build.get("vendor_flashmla") else "0"
    if source_build:
        steps = build["steps"]
        ref_map.setdefault("data", {}).update({
            "VLLM_BUILD_REF": steps[0]["ref"], "VLLM_BUILD_COMMIT": steps[0]["commit"],
            "VLLM_BUILD_REPO": build["repo"],
            "VLLM_BUILD_REFS": " ".join(step["ref"] for step in steps),
            "VLLM_BUILD_ACTIONS": " ".join(step["action"] for step in steps),
            "VLLM_BUILD_SHAS": " ".join(step["commit"] for step in steps),
        })
    if deepep_build:
        deepep = build["deepep"]
        ref_map["data"].update({
            "DEEPEP_BUILD_REPO": deepep["repo"],
            "DEEPEP_BUILD_REF": deepep["ref"], "DEEPEP_BUILD_COMMIT": deepep["commit"],
        })
    references = 0
    for _, pod, _ in worker_pods(documents):
        old_volumes = set()
        for volume in pod.get("volumes", []):
            if volume.get("configMap", {}).get("name") == old_name:
                old_volumes.add(volume["name"])
                volume["name"] = "vllm-build"
                volume["configMap"]["name"] = script_configmap
        for container in pod.get("containers", []):
            for mount in container.get("volumeMounts", []):
                if mount.get("name") in old_volumes:
                    mount["name"] = "vllm-build"
            for field in ("command", "args"):
                if field in container:
                    references += sum(old_key in part for part in container[field])
                    container[field] = [part.replace(old_key, "vllm-wheel-build.sh") for part in container[field]]
            if any("vllm-wheel-build.sh" in part for field in ("command", "args") for part in container.get(field, [])):
                env = container.setdefault("env", [])
                managed = {"VLLM_BUILD_REF", "VLLM_BUILD_COMMIT", "VLLM_BUILD_REPO", "VLLM_BUILD_REFS",
                           "VLLM_BUILD_ACTIONS", "VLLM_BUILD_SHAS", "VLLM_BUILD_MODE", "DEEPEP_BUILD_ENABLED",
                           "DEEPEP_BUILD_REPO", "DEEPEP_BUILD_REF", "DEEPEP_BUILD_COMMIT", "VLLM_BUILD_BASE_IMAGE_ID",
                           "VLLM_BUILD_ARCH", "VLLM_BUILD_VENDOR_DEEPGEMM", "VLLM_BUILD_VENDOR_FLASHMLA"}
                env[:] = [item for item in env if item.get("name") not in managed]
                existing = {item.get("name") for item in env}
                env.append({"name": "VLLM_BUILD_MODE", "value": "source" if source_build else "nightly"})
                if source_build:
                    for key in ("VLLM_BUILD_REF", "VLLM_BUILD_COMMIT", "VLLM_BUILD_REPO", "VLLM_BUILD_REFS",
                                "VLLM_BUILD_ACTIONS", "VLLM_BUILD_SHAS"):
                        env.append({"name": key, "valueFrom": {"configMapKeyRef": {"name": ref_configmap, "key": key}}})
                image = container.get("image", "")
                image_id = image.split("@", 1)[1] if "@sha256:" in image else image
                env.append({"name": "VLLM_BUILD_BASE_IMAGE_ID", "value": image_id})
                if "VLLM_BUILD_ROLE" not in existing:
                    env.append({"name": "VLLM_BUILD_ROLE", "value": "prefill"})
                env.append({"name": "DEEPEP_BUILD_ENABLED", "value": "1" if deepep_build else "0"})
                if ref_map is not None:
                    env.append({"name": "VLLM_BUILD_ARCH",
                                "valueFrom": {"configMapKeyRef": {"name": ref_configmap, "key": "VLLM_BUILD_ARCH"}}})
                    env.append({"name": "VLLM_BUILD_VENDOR_DEEPGEMM",
                                "valueFrom": {"configMapKeyRef": {"name": ref_configmap, "key": "VLLM_BUILD_VENDOR_DEEPGEMM"}}})
                    env.append({"name": "VLLM_BUILD_VENDOR_FLASHMLA",
                                "valueFrom": {"configMapKeyRef": {"name": ref_configmap, "key": "VLLM_BUILD_VENDOR_FLASHMLA"}}})
                if deepep_build:
                    for key in ("DEEPEP_BUILD_REPO", "DEEPEP_BUILD_REF", "DEEPEP_BUILD_COMMIT"):
                        env.append({"name": key, "valueFrom": {"configMapKeyRef": {"name": ref_configmap, "key": key}}})
    if not references:
        raise ValueError("vLLM build script is not sourced by a serving container")
    return yaml.safe_dump_all(documents, sort_keys=False)


def inject_generic_build(documents: list[Any], build: dict[str, Any], cache_pvc: str | None,
                         campaign_id: str | None = None) -> str:
    """Add a pinned wheel build to overlays without an embedded build recipe."""
    if not cache_pvc:
        raise ValueError("source builds without an overlay build script need results_pvc as a shared cache")
    script_configmap, ref_configmap = build_configmap_names(campaign_id)
    if any(isinstance(item, dict) and item.get("kind") == "ConfigMap" and
           item.get("metadata", {}).get("name") in {script_configmap, ref_configmap} for item in documents):
        raise ValueError("overlay has a conflicting vLLM build ConfigMap")
    steps = build.get("steps", [])
    deepep = build.get("deepep")
    data = {"DEEPEP_BUILD_ENABLED": "1" if deepep else "0",
            "VLLM_BUILD_ARCH": build.get("arch", "9.0"),
            "VLLM_BUILD_VENDOR_DEEPGEMM": "1" if build.get("vendor_deepgemm") else "0",
            "VLLM_BUILD_VENDOR_FLASHMLA": "1" if build.get("vendor_flashmla") else "0"}
    if steps:
        data.update({"VLLM_BUILD_REF": steps[0]["ref"], "VLLM_BUILD_COMMIT": steps[0]["commit"],
                     "VLLM_BUILD_REPO": build["repo"],
                     "VLLM_BUILD_REFS": " ".join(step["ref"] for step in steps),
                     "VLLM_BUILD_ACTIONS": " ".join(step["action"] for step in steps),
                     "VLLM_BUILD_SHAS": " ".join(step["commit"] for step in steps)})
    if deepep:
        data.update({"DEEPEP_BUILD_REPO": deepep["repo"], "DEEPEP_BUILD_REF": deepep["ref"],
                     "DEEPEP_BUILD_COMMIT": deepep["commit"]})
    # A native recipe changes csrc: its wheel must be compiled from the merged
    # tree instead of reusing the first ref's precompiled native artifacts.
    build_script = ROOT / ("vllm-wheel-build.sh" if build.get("native") else "vllm-source-build.sh")
    documents.extend([
        {"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": script_configmap}, "data": {
            "vllm-wheel-build.sh": build_script.read_text(),
            "deepep-wheel-build.sh": (ROOT / "deepep-wheel-build.sh").read_text(),
            "build-lib.sh": (ROOT / "build-lib.sh").read_text()}},
        {"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": ref_configmap}, "data": data},
    ])
    workers = 0
    for role, pod, serving in worker_pods(documents):
        for container in pod.get("containers", []):
            if container.get("name") != serving:
                continue
            workers += 1
            volumes = pod.setdefault("volumes", [])
            mounts = container.setdefault("volumeMounts", [])
            if any(volume.get("name") in {"vllm-build", "build-cache"} for volume in volumes):
                raise ValueError("overlay has a conflicting vLLM build volume")
            # Two volume entries for one PVC deadlock kubelet's mount
            # operations, so reuse an overlay mount of the cache PVC.
            cache_volume = next((volume["name"] for volume in volumes
                                 if volume.get("persistentVolumeClaim", {}).get("claimName") == cache_pvc), None)
            if cache_volume is not None:
                unusable = [mount.get("mountPath") for mount in mounts
                            if mount.get("name") == cache_volume and (mount.get("subPath") or mount.get("readOnly"))]
                if unusable:
                    raise ValueError(f"overlay mounts the cache PVC at {', '.join(unusable)} with subPath or readOnly; "
                                     "the wheel cache needs the PVC root read-write")
            volumes.append({"name": "vllm-build", "configMap": {"name": script_configmap}})
            if cache_volume is None:
                volumes.append({"name": "build-cache", "persistentVolumeClaim": {"claimName": cache_pvc}})
                cache_volume = "build-cache"
            if any(mount.get("name") in {"vllm-build", "build-cache"} or
                   mount.get("mountPath") in {"/opt/build-scripts", "/shared/vllm-build"} for mount in mounts):
                raise ValueError("overlay has a conflicting vLLM build mount")
            mounts.extend([{"name": "vllm-build", "mountPath": "/opt/build-scripts", "readOnly": True},
                           {"name": cache_volume, "mountPath": "/shared/vllm-build"}])
            if container.get("command", [])[:2] != ["/bin/bash", "-c"] or len(container.get("args", [])) != 1:
                raise ValueError("generic vLLM build needs a bash -c serving command")
            container["args"][0] = "source /opt/build-scripts/vllm-wheel-build.sh\n" + container["args"][0]
            env = container.setdefault("env", [])
            env.extend([{"name": "VLLM_BUILD_MODE", "value": "source" if steps else "nightly"},
                        {"name": "VLLM_BUILD_BASE_IMAGE_ID", "value": container["image"]},
                        {"name": "VLLM_BUILD_ROLE", "value": role or "worker"},
                        {"name": "DEEPEP_BUILD_ENABLED", "value": "1" if deepep else "0"}])
            for key in (["VLLM_BUILD_REF", "VLLM_BUILD_COMMIT", "VLLM_BUILD_REPO", "VLLM_BUILD_REFS",
                         "VLLM_BUILD_ACTIONS", "VLLM_BUILD_SHAS"] if steps else []) + ([
                         "DEEPEP_BUILD_REPO", "DEEPEP_BUILD_REF", "DEEPEP_BUILD_COMMIT"] if deepep else []):
                env.append({"name": key, "valueFrom": {"configMapKeyRef": {"name": ref_configmap, "key": key}}})
            env.append({"name": "VLLM_BUILD_ARCH",
                        "valueFrom": {"configMapKeyRef": {"name": ref_configmap, "key": "VLLM_BUILD_ARCH"}}})
            env.append({"name": "VLLM_BUILD_VENDOR_DEEPGEMM",
                        "valueFrom": {"configMapKeyRef": {"name": ref_configmap, "key": "VLLM_BUILD_VENDOR_DEEPGEMM"}}})
            env.append({"name": "VLLM_BUILD_VENDOR_FLASHMLA",
                        "valueFrom": {"configMapKeyRef": {"name": ref_configmap, "key": "VLLM_BUILD_VENDOR_FLASHMLA"}}})
    if not workers:
        raise ValueError("overlay has no vLLM worker for source build")
    return yaml.safe_dump_all(documents, sort_keys=False)


def _serving_builder(documents: list[dict[str, Any]]) -> tuple[dict[str, Any], dict[str, Any]] | None:
    """The worker Pod and container whose build recipe a prebuild Job mirrors."""
    candidates = []
    for _, pod, _ in worker_pods(documents):
        for container in pod.get("containers", []):
            if any("vllm-wheel-build.sh" in part for field in ("command", "args") for part in container.get(field, [])):
                role = next((env.get("value") for env in container.get("env", []) if env.get("name") == "VLLM_BUILD_ROLE"), "")
                candidates.append((role == "prefill", pod, container))
    if not candidates:
        return None
    _, pod, serving = next((candidate for candidate in candidates if candidate[0]), candidates[0])
    return pod, serving


def _builder_volumes(pod: dict[str, Any], serving: dict[str, Any],
                     script_configmap: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """The script and shared-cache volumes a prebuild Job mirrors, named however
    the serving overlay named them (the cache may be an overlay's own mount)."""
    cache_mount = next((mount for mount in serving.get("volumeMounts", [])
                        if mount.get("mountPath") == "/shared/vllm-build"), None)
    cache_volume = next((volume for volume in pod.get("volumes", [])
                         if cache_mount and volume.get("name") == cache_mount.get("name")), None)
    if cache_mount is None or cache_volume is None or "persistentVolumeClaim" not in cache_volume:
        raise ValueError("vLLM build needs a PVC-backed volume mounted at /shared/vllm-build")
    script_mount = next((mount for mount in serving.get("volumeMounts", [])
                         if mount.get("name") == "vllm-build"), None)
    script_volume = next((volume for volume in pod.get("volumes", [])
                          if volume.get("name") == "vllm-build"), None)
    if script_mount is None or script_volume is None:
        raise ValueError("vLLM build needs the vllm-build script volume mounted")
    if script_volume.get("configMap", {}).get("name") != script_configmap:
        raise ValueError("vLLM script volume must use the rendered ConfigMap")
    return [script_volume, cache_volume], [script_mount, cache_mount]


def _build_configmaps(documents: list[Any]) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """The rendered build ConfigMaps, discovered by content: campaign-scoped
    names cannot be matched by a fixed string."""
    script_map = next((item for item in documents if isinstance(item, dict) and item.get("kind") == "ConfigMap"
                       and "vllm-wheel-build.sh" in (item.get("data") or {})), None)
    ref_map = next((item for item in documents if isinstance(item, dict) and item.get("kind") == "ConfigMap"
                    and "DEEPEP_BUILD_ENABLED" in (item.get("data") or {})), None)
    return script_map, ref_map


def prebuild_identity(rendered: str) -> str | None:
    """Digest of everything that determines which wheel a prebuild Job produces.

    Overlays with the same identity compile the exact same wheel into the same
    shared-cache directory, so one prebuild Job can warm the cache for all of
    them. The digest covers the resolved vLLM and DeepEP refs and actions, the
    bundled build scripts, the image the builder runs in (which pins the build
    architecture), and the cache volumes the builder mounts; None when the
    rendered overlay has no vLLM or DeepEP build that needs prebuilding.
    """
    documents = [item for item in yaml.safe_load_all(rendered) if isinstance(item, dict)]
    script_map, ref_map = _build_configmaps(documents)
    if not script_map:
        return None
    builder = _serving_builder(documents)
    if builder is None:
        return None
    pod, serving = builder
    serving_env = {item.get("name"): item for item in serving.get("env", [])}
    if serving_env.get("VLLM_BUILD_MODE", {}).get("value", "source") == "nightly" and \
            serving_env.get("DEEPEP_BUILD_ENABLED", {}).get("value") != "1":
        return None
    volumes, mounts = _builder_volumes(pod, serving, script_map["metadata"]["name"])
    identity = {
        "scripts": {key: hashlib.sha256(value.encode()).hexdigest()
                    for key, value in sorted(script_map.get("data", {}).items()) if key.endswith(".sh")},
        "refs": (ref_map or {}).get("data", {}),
        "env": {item.get("name"): item.get("value", item.get("valueFrom"))
                for item in serving.get("env", []) if item.get("name", "").startswith(("VLLM_BUILD_", "DEEPEP_BUILD_"))},
        "image": serving.get("image", ""),
        "base_image_id": serving_env.get("VLLM_BUILD_BASE_IMAGE_ID", {}).get("value", ""),
        "volumes": sorted(volumes, key=lambda volume: volume.get("name", "")),
        "mounts": sorted(mounts, key=lambda mount: mount.get("name", "")),
    }
    return hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()


def vllm_prebuild(rendered: str, config: dict[str, Any], overlay: dict[str, Any], folder: Path,
                  *, preview_only: bool = False, identity: str | None = None) -> str | None:
    """Build or preview the exact cache-warming Job for a serving worker.

    ``identity`` (from :func:`prebuild_identity`) names the Job after the wheel
    it produces instead of the overlay, so callers can recognize one Job per
    distinct build.
    """
    documents = [item for item in yaml.safe_load_all(rendered) if isinstance(item, dict)]
    script_map, ref_map = _build_configmaps(documents)
    if not script_map:
        return None
    builder = _serving_builder(documents)
    if builder is None:
        raise ValueError("vLLM build needs a worker container that sources the script")
    pod, serving = builder
    serving_env = {item.get("name"): item for item in serving.get("env", [])}
    mode = serving_env.get("VLLM_BUILD_MODE", {}).get("value", "source")
    deepep_enabled = serving_env.get("DEEPEP_BUILD_ENABLED", {}).get("value") == "1"
    if mode not in {"source", "nightly"}:
        raise ValueError(f"unknown vLLM build mode: {mode}")
    if mode == "nightly" and not deepep_enabled:
        return None
    if not ref_map or (mode == "source" and not re.fullmatch(
        r"[0-9a-f]{40}", ref_map.get("data", {}).get("VLLM_BUILD_COMMIT", ""))):
        raise ValueError("vLLM build requires a vllm-build-ref ConfigMap with an immutable commit")
    volumes, mounts = _builder_volumes(pod, serving, script_map["metadata"]["name"])
    volumes = [copy.deepcopy(volume) for volume in volumes]
    mounts = [copy.deepcopy(mount) for mount in mounts]
    env = [copy.deepcopy(e) for e in serving.get("env", []) if e.get("name", "").startswith(("VLLM_BUILD_", "DEEPEP_BUILD_"))]
    required_env = {"VLLM_BUILD_MODE", "VLLM_BUILD_BASE_IMAGE_ID", "VLLM_BUILD_ROLE"}
    if mode == "source":
        required_env |= {"VLLM_BUILD_REF", "VLLM_BUILD_COMMIT"}
    if deepep_enabled:
        required_env |= {"DEEPEP_BUILD_REPO", "DEEPEP_BUILD_REF", "DEEPEP_BUILD_COMMIT"}
    if not required_env.issubset({e["name"] for e in env}):
        raise ValueError("vLLM prefill worker is missing build identity")
    env = [item for item in env if item["name"] not in {"VLLM_BUILD_ROLE", "LWS_WORKER_INDEX"}]
    env.extend(({"name": "VLLM_BUILD_ROLE", "value": "prefill"}, {"name": "LWS_WORKER_INDEX", "value": "0"},
                {"name": "VLLM_BUILD_PREBUILD", "value": "1"}))
    # The build needs nothing like a serving Pod's shape: its accelerator- and
    # node-sized requests would keep the build off the nodes where the shared
    # cache mounts read-write.
    builder = {"name": "build", "image": serving["image"], "imagePullPolicy": serving.get("imagePullPolicy", "IfNotPresent"),
               "command": ["/bin/bash", "-c"], "args": ["source /opt/build-scripts/vllm-wheel-build.sh"],
               "env": env, "volumeMounts": mounts}
    if "securityContext" in serving:
        builder["securityContext"] = copy.deepcopy(serving["securityContext"])
    name = "campaign-build-" + hashlib.sha256(f"{config['id']}/{identity or overlay['name']}".encode()).hexdigest()[:16]
    job = {"apiVersion": "batch/v1", "kind": "Job",
           "metadata": {"name": name, "namespace": config["namespace"],
                        "labels": {"benchmark.llm-d.ai/campaign": config["id"],
                                   CAMPAIGN_ID_LABEL: config["id"]}},
           "spec": {"backoffLimit": 0, "activeDeadlineSeconds": config["rollout_timeout_seconds"],
                    "template": {"spec": {"restartPolicy": "Never", "serviceAccountName": pod.get("serviceAccountName", "default"),
                                          "volumes": volumes, "containers": [builder]}}}}
    # job_node_selector overrides the serving Pod's: the shared cache PVC
    # mounts read-only on some nodes, and the build must write to it.
    if config.get("job_node_selector"):
        job["spec"]["template"]["spec"]["nodeSelector"] = dict(config["job_node_selector"])
    elif "nodeSelector" in pod:
        job["spec"]["template"]["spec"]["nodeSelector"] = copy.deepcopy(pod["nodeSelector"])
    if config.get("excluded_nodes"):
        exclusion_affinity(job["spec"]["template"]["spec"], config["excluded_nodes"])
    for field in ("tolerations", "imagePullSecrets", "runtimeClassName", "priorityClassName"):
        if field in pod:
            job["spec"]["template"]["spec"][field] = copy.deepcopy(pod[field])
    if preview_only:
        (folder / "prebuild-job.yaml").write_text(yaml.safe_dump(job, sort_keys=False))
        return ref_map["data"]["VLLM_BUILD_COMMIT"] if mode == "source" else "nightly"
    # These are owned by the saved overlay manifest and deleted with it on failure.
    service_account = next((item for item in documents if item.get("kind") == "ServiceAccount" and
                            item.get("metadata", {}).get("name") == pod.get("serviceAccountName")), None)
    created = []
    try:
        for item in (script_map, ref_map, service_account):
            if item is None:
                continue
            kube(config["namespace"], "create", "-f", "-", input_text=json.dumps(item))
            created.append(item)
        kube(config["namespace"], "create", "-f", "-", input_text=json.dumps(job))
        # kubectl wait --for=condition=complete never returns on a failed Job,
        # so poll both terminal conditions and fail fast instead of parking
        # the runner until the rollout timeout.
        deadline = time.monotonic() + config["rollout_timeout_seconds"]
        completed, failure = False, ""
        while time.monotonic() < deadline:
            probed = kube(config["namespace"], "get", "job", name, "-o",
                          "jsonpath={range .status.conditions[*]}{.type}={.status} {end}", check=False)
            states = probed.stdout.split()
            if "Complete=True" in states:
                completed = True
                break
            if "Failed=True" in states:
                failure = f"job/{name} failed"
                break
            if probed.returncode and "not found" in probed.stderr.lower():
                failure = f"job/{name} disappeared while waiting"
                break
            time.sleep(10)
        logs = kube(config["namespace"], "logs", f"job/{name}", check=False)
        (folder / "build.log").write_text(logs.stdout + logs.stderr)
        if not completed:
            reason = failure or (f"job/{name} did not reach a terminal state within "
                                 f"{config['rollout_timeout_seconds']}s")
            raise RuntimeError(f"vLLM prebuild failed: {reason}; see {folder / 'build.log'}")
    finally:
        errors = []
        for kind, resource_name in [("job", name)] + [
            (item["kind"].lower(), item["metadata"]["name"]) for item in reversed(created)
        ]:
            deleted = kube(config["namespace"], "delete", kind, resource_name, "--ignore-not-found", "--wait=true",
                           f"--timeout={config['cleanup_timeout_seconds']}s", check=False)
            if deleted.returncode:
                errors.append(f"{kind}/{resource_name}: {deleted.stderr.strip()}")
        if errors:
            raise CleanupError("prebuild resource cleanup failed: " + "; ".join(errors))
    return ref_map["data"]["VLLM_BUILD_COMMIT"] if mode == "source" else "nightly"


def utc_stamp() -> str:
    """Runner-clock UTC stamp for mirrored lines; sortable as plain text."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


# kubectl --timestamps prefixes every line with a container-clock RFC3339
# timestamp; the mirror re-uses it verbatim as the reconnect --since-time.
CONTAINER_LOG_TIMESTAMP = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z$")


def follow_container_logs(namespace: str, pod: str, container: str,
                          since_time: str | None) -> subprocess.Popen[str] | None:
    """kubectl logs -f for one container; None when the process cannot start."""
    # A nonzero --request-timeout makes kubectl (v1.37.x) apply config
    # overrides and skip its in-cluster fallback, dialing localhost:8080
    # instead of the API; the follow must rely on the in-cluster config and
    # runs unbounded, exiting on its own when the stream breaks.
    argv = ["kubectl", "-n", namespace, "logs", pod, "-c", container,
            "--timestamps=true", "--follow"]
    if since_time:
        argv += ["--since-time", since_time]
    try:
        return subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                 text=True, errors="replace")
    except OSError as exc:
        print(f"campaign: could not follow logs of {pod}/{container}: {exc}",
              file=sys.stderr, flush=True)
        return None


def manifest_object_names(rendered: str) -> list[str]:
    """Names of every object a rendered manifest declares, for event filtering."""
    names = []
    for item in yaml.safe_load_all(rendered):
        if isinstance(item, dict) and isinstance(item.get("metadata"), dict) \
                and item["metadata"].get("name"):
            names.append(item["metadata"]["name"])
    return names


def exclude_manifest_objects(rendered: str, excluded: str) -> str:
    """Return ``rendered`` without objects identified by ``excluded``."""
    excluded_names = {
        (item.get("kind"), item.get("metadata", {}).get("name"))
        for item in yaml.safe_load_all(excluded)
        if isinstance(item, dict) and isinstance(item.get("metadata"), dict)
    }
    documents = [
        item for item in yaml.safe_load_all(rendered)
        if isinstance(item, dict)
        and (item.get("kind"), item.get("metadata", {}).get("name")) not in excluded_names
    ]
    return "\n---\n".join(yaml.safe_dump(item, sort_keys=False) for item in documents) + "\n"


class ServingMirror:
    """Persist one overlay case's serving Pod logs, events, and churn.

    A crashed engine's only durable output is node-local container logs keyed
    by Pod UID, and LWS RecreateGroup destroys that UID when it replaces the
    group; the runner is the only component that outlives every incarnation,
    so it mirrors evidence continuously from the moment the overlay is
    applied until the case tears it down. Best effort: a mirror failure is
    reported and never fails the campaign it observes.
    """

    def __init__(self, config: dict[str, Any], overlay: dict[str, Any], folder: Path,
                 object_names: Iterable[str] = (),
                 interval: float = MIRROR_INTERVAL_SECONDS) -> None:
        self._namespace = config["namespace"]
        self._selector = overlay["pod_selector"]
        self._folder = folder
        self._logs_root = folder / "logs"
        self._names = set(object_names)
        self._interval = interval
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._incarnations: dict[str, dict[str, Any]] = {}
        self._followers: dict[tuple[str, str, str], dict[str, Any]] = {}
        self._event_counts: dict[str, int] = {}
        self._artifacts: list[dict[str, Any]] = []
        self._events_forbidden = False
        self._events_warned = False
        self._listing_warned = False
        self._state_written = False
        self.replacements = 0
        self.restarts = 0
        self.ever_ready = False

    def start(self) -> None:
        self._logs_root.mkdir(parents=True, exist_ok=True)
        self._thread = threading.Thread(target=self._run, name="serving-mirror", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        """Stop mirroring and persist the final state; safe to call twice."""
        if self._thread is None:
            return
        self._stop.set()
        with self._lock:
            followers = list(self._followers.values())
        for follower in followers:
            if follower["proc"] is not None and follower["proc"].poll() is None:
                follower["proc"].terminate()
        self._thread.join(timeout=60)
        for follower in followers:
            follower["thread"].join(timeout=30)
        self._write_state()

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self.cycle()
            except Exception as exc:
                print(f"campaign: serving mirror cycle failed: {exc}", file=sys.stderr, flush=True)
            self._stop.wait(self._interval)

    def cycle(self) -> None:
        """One listing/events pass; the synchronous unit of the mirror."""
        listing = kube(self._namespace, "get", "pods", "-l", self._selector, "-o", "json",
                       check=False, timeout=WATCH_KUBECTL_SECONDS)
        if listing.returncode:
            if not self._listing_warned:
                self._listing_warned = True
                print(f"campaign: serving mirror cannot list pods ({listing.stderr.strip()}); "
                      "retrying each cycle", file=sys.stderr, flush=True)
            return
        self._listing_warned = False
        pods = json.loads(listing.stdout).get("items", [])
        present = {pod["metadata"]["name"] for pod in pods}
        with self._lock:
            for pod in pods:
                self._observe(pod)
            for name, state in self._incarnations.items():
                if name not in present and state.get("present", False):
                    state["present"] = False
                    self._vanish(name, state)
        self._poll_events(set(self._incarnations) | present)

    def _observe(self, pod: dict[str, Any]) -> None:
        name = pod["metadata"]["name"]
        uid = pod["metadata"]["uid"]
        statuses = {status["name"]: status for status in
                    pod.get("status", {}).get("containerStatuses", [])}
        spec = pod.get("spec", {})
        containers = ([item["name"] for item in spec.get("initContainers", [])]
                      + [item["name"] for item in spec.get("containers", [])])
        state = {
            "uid": uid, "present": True, "containers": containers,
            "phase": pod.get("status", {}).get("phase"),
            "ready": any(condition.get("type") == "Ready" and condition.get("status") == "True"
                         for condition in pod.get("status", {}).get("conditions", [])),
            "restarts": {container: status.get("restartCount", 0)
                         for container, status in statuses.items()},
            "waiting": {container: (status.get("state", {}).get("waiting") or {}).get("reason")
                        for container, status in statuses.items()},
            "terminated": {container: {"exit_code": terminated.get("exitCode"),
                                       "reason": terminated.get("reason")}
                           for container, status in statuses.items()
                           if (terminated := status.get("lastState", {}).get("terminated"))},
        }
        if state["ready"]:
            self.ever_ready = True
        previous = self._incarnations.get(name)
        if previous is not None and previous["uid"] != uid:
            self.replacements += 1
            self._append("churn.jsonl", {
                "received_at": utc_stamp(), "kind": "replacement", "pod": name,
                "from_uid": previous["uid"], "to_uid": uid,
                "last_status": {key: previous[key] for key in ("phase", "ready", "restarts", "waiting")},
            })
        elif previous is not None:
            for container, count in state["restarts"].items():
                if count > previous["restarts"].get(container, 0):
                    self._capture_restart(name, uid, container, count, statuses.get(container))
        self._incarnations[name] = state
        for container in containers:
            if (name, uid, container) not in self._followers:
                self._start_follower(name, uid, container)

    def _vanish(self, name: str, state: dict[str, Any]) -> None:
        self._append("churn.jsonl", {
            "received_at": utc_stamp(), "kind": "vanish", "pod": name, "uid": state["uid"],
            "last_status": {key: state[key] for key in ("phase", "ready", "restarts", "waiting")},
        })

    def _capture_restart(self, name: str, uid: str, container: str, count: int,
                         status: dict[str, Any] | None) -> None:
        """Persist the tail of the container instance that just died in place.

        The follower stream ends when its container terminates, so the lines
        between the last mirrored byte and the crash only exist behind
        kubectl's --previous.
        """
        self.restarts += 1
        terminated = (status or {}).get("lastState", {}).get("terminated") or {}
        record: dict[str, Any] = {
            "received_at": utc_stamp(), "kind": "restart", "pod": name, "uid": uid,
            "container": container, "restarts": count,
            "terminated": {"exit_code": terminated.get("exitCode"),
                           "reason": terminated.get("reason")},
        }
        tail = kube(self._namespace, "logs", name, "-c", container, "--previous",
                    f"--tail={MIRROR_PREVIOUS_TAIL}", "--timestamps=true", check=False,
                    timeout=WATCH_KUBECTL_SECONDS)
        if tail.returncode == 0 and tail.stdout:
            target = self._logs_root / f"{name}-{uid}" / f"{container}-restart-{count}.log"
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("a", encoding="utf-8") as output:
                for line in tail.stdout.splitlines():
                    if line:
                        output.write(f"{utc_stamp()} {line}\n")
            relative = str(target.relative_to(self._folder))
            record["previous_tail"] = relative
            self._artifacts.append({"pod": name, "uid": uid, "container": container,
                                    "restarts": count, "path": relative})
        self._append("churn.jsonl", record)

    def _start_follower(self, name: str, uid: str, container: str) -> None:
        follower: dict[str, Any] = {"proc": None, "pod": name, "uid": uid, "container": container}
        follower["thread"] = threading.Thread(target=self._follow, args=(follower,),
                                              name=f"mirror-{name}-{container}", daemon=True)
        self._followers[(name, uid, container)] = follower
        follower["thread"].start()

    def _current(self, pod: str, uid: str, container: str) -> bool:
        with self._lock:
            state = self._incarnations.get(pod)
            return (state is not None and state.get("present", False) and state["uid"] == uid
                    and container in state["containers"])

    def _follow(self, follower: dict[str, Any]) -> None:
        pod, uid, container = follower["pod"], follower["uid"], follower["container"]
        target = self._logs_root / f"{pod}-{uid}" / f"{container}.log"
        target.parent.mkdir(parents=True, exist_ok=True)
        self._artifacts.append({"pod": pod, "uid": uid, "container": container,
                                "path": str(target.relative_to(self._folder))})
        since_time: str | None = None
        last_line: str | None = None
        failures = 0
        warned = False
        with target.open("a", encoding="utf-8") as output:
            while not self._stop.is_set() and self._current(pod, uid, container):
                proc = follow_container_logs(self._namespace, pod, container, since_time)
                follower["proc"] = proc
                if proc is None:
                    if self._stop.wait(MIRROR_RECONNECT_SECONDS):
                        break
                    continue
                started = time.monotonic()
                wrote = False
                skip_boundary = last_line is not None
                try:
                    for raw in proc.stdout:
                        line = raw.rstrip("\n")
                        if not line:
                            continue
                        if skip_boundary:
                            skip_boundary = False
                            # --since-time is inclusive: the boundary line
                            # arrives again on every reconnect.
                            if line == last_line:
                                continue
                        output.write(f"{utc_stamp()} {line}\n")
                        output.flush()
                        wrote = True
                        last_line = line
                        candidate = line.split(" ", 1)[0]
                        if CONTAINER_LOG_TIMESTAMP.fullmatch(candidate):
                            since_time = candidate
                finally:
                    if proc.poll() is None:
                        proc.terminate()
                proc.wait()
                if not self._current(pod, uid, container):
                    break
                if time.monotonic() - started < 5 and not wrote:
                    failures += 1
                    if failures >= 5 and not warned:
                        warned = True
                        print(f"campaign: serving mirror cannot follow logs of {pod}/{container}",
                              file=sys.stderr, flush=True)
                else:
                    failures = 0
                if self._stop.wait(MIRROR_RECONNECT_SECONDS):
                    break

    def _poll_events(self, names: set[str]) -> None:
        if self._events_forbidden:
            return
        result = kube(self._namespace, "get", "events", "-o", "json", check=False,
                      timeout=WATCH_KUBECTL_SECONDS)
        if result.returncode:
            if "(Forbidden)" in result.stderr:
                self._events_forbidden = True
            if not self._events_warned:
                self._events_warned = True
                print(f"campaign: serving mirror cannot read events ({result.stderr.strip()}); "
                      "mirroring logs only", file=sys.stderr, flush=True)
            return
        for event in json.loads(result.stdout).get("items", []):
            involved = event.get("involvedObject", {})
            if involved.get("name") not in names and involved.get("name") not in self._names:
                continue
            uid = event.get("metadata", {}).get("uid")
            count = event.get("count", 1)
            if uid is None or self._event_counts.get(uid) == count:
                continue
            self._event_counts[uid] = count
            self._append("events.jsonl", {
                "received_at": utc_stamp(), "uid": uid, "count": count,
                "type": event.get("type"), "reason": event.get("reason"),
                "message": event.get("message"),
                "involved_object": {"kind": involved.get("kind"), "name": involved.get("name")},
                "first_timestamp": event.get("firstTimestamp"),
                "last_timestamp": event.get("lastTimestamp"),
            })

    def _append(self, name: str, record: dict[str, Any]) -> None:
        with (self._folder / name).open("a", encoding="utf-8") as output:
            output.write(json.dumps(record) + "\n")

    def _write_state(self) -> None:
        if self._state_written:
            return
        self._state_written = True
        with self._lock:
            state = {"selector": self._selector, "stopped_at": utc_stamp(),
                     "ever_ready": self.ever_ready, "replacements": self.replacements,
                     "restarts": self.restarts,
                     "pods": [{"pod": name, "uid": item["uid"], "phase": item["phase"],
                               "ready": item["ready"]}
                              for name, item in sorted(self._incarnations.items())],
                     "log_files": sorted(self._artifacts, key=lambda item: item["path"])}
        (self._folder / "mirror-state.json").write_text(json.dumps(state, indent=2) + "\n")


def wait_ready(config: dict[str, Any], overlay: dict[str, Any]) -> list[str]:
    """Wait for the overlay's serving Pods to become ready.

    A Pod whose UID changes was replaced. A replacement counts toward the
    churn abort only when the vanished incarnation last showed crash evidence
    — container restarts, a terminated container, CrashLoopBackOff, or a
    Failed phase; operator deletes and node evictions replace Pods that never
    crashed and must not abort the stage. Two crash-evidenced replacements of
    the same Pod fail the stage instead of burning the readiness window on a
    crash loop.
    """
    deadline = time.monotonic() + config["rollout_timeout_seconds"]
    namespace, selector = config["namespace"], overlay["pod_selector"]
    model_key = overlay.get("model_label_key", "llm-d.ai/model")
    incarnations: dict[str, str] = {}
    last_states: dict[str, bool] = {}
    replacements: dict[str, int] = {}
    stalled_since: dict[tuple[str, str], float] = {}
    warned_stalled: set[tuple[str, str]] = set()
    while time.monotonic() < deadline:
        pods = json.loads(kube_eventually(namespace, "get", "pods", "-l", selector, "-o", "json").stdout)["items"]
        if len(pods) == overlay["expected_pods"] and all(
            pod.get("metadata", {}).get("labels", {}).get(model_key) == overlay["model_label"] and
            pod.get("status", {}).get("phase") == "Running" and any(
                condition.get("type") == "Ready" and condition.get("status") == "True"
                for condition in pod.get("status", {}).get("conditions", [])) for pod in pods
        ):
            return snapshot(namespace, selector)
        for pod in pods:
            name = pod["metadata"]["name"]
            uid = pod["metadata"]["uid"]
            statuses = pod.get("status", {}).get("containerStatuses") or []
            waiting = {(item.get("state", {}).get("waiting") or {}).get("reason")
                       for item in statuses}
            crashed = (any(item.get("restartCount", 0) for item in statuses)
                       or any(item.get("lastState", {}).get("terminated") for item in statuses)
                       or pod.get("status", {}).get("phase") == "Failed"
                       or "CrashLoopBackOff" in waiting)
            previous = incarnations.get(name)
            if previous is not None and previous != uid:
                if last_states.get(name):
                    replacements[name] = replacements.get(name, 0) + 1
                    print(f"Overlay {overlay['name']}: serving Pod {name} was replaced "
                          f"after crashing (incarnation {replacements[name] + 1})", flush=True)
                    if replacements[name] >= 2:
                        raise PodChurnError(overlay["name"], name, replacements[name])
                else:
                    print(f"Overlay {overlay['name']}: serving Pod {name} was replaced without "
                          f"crash evidence (operator delete or node eviction)", flush=True)
            incarnations[name] = uid
            last_states[name] = crashed
            scheduled = pod.get("spec", {}).get("nodeName")
            stalled = (name, uid)
            if scheduled and (not statuses or waiting & {"ContainerCreating", "PodInitializing"}):
                now = time.monotonic()
                first = stalled_since.setdefault(stalled, now)
                age = now - first
                if age >= STALLED_CONTAINER_WARN_SECONDS and stalled not in warned_stalled:
                    warned_stalled.add(stalled)
                    print(f"Warning: serving Pod {name} on node {scheduled} has not started its "
                          f"containers for {int(age)}s; if the node is wedged, add it to "
                          f"excluded_nodes and resubmit", file=sys.stderr, flush=True)
            else:
                stalled_since.pop(stalled, None)
        time.sleep(10)
    raise TimeoutError(f"{overlay['name']}: expected {overlay['expected_pods']} ready Pods for {selector}")


def wait_gone(config: dict[str, Any], selector: str) -> None:
    deadline = time.monotonic() + config["cleanup_timeout_seconds"]
    while time.monotonic() < deadline:
        if not snapshot(config["namespace"], selector):
            return
        time.sleep(5)
    raise TimeoutError(f"serving Pods still exist after cleanup: {selector}")


def capture_failure_diagnostics(config: dict[str, Any], overlay: dict[str, Any], folder: Path) -> None:
    """Snapshot serving Pod state and container logs for a failed overlay.

    The case loop tears the overlay down right after recording the failure,
    deleting the only copy of the crashed containers' output; a readiness
    timeout on its own says nothing about why the Pods never came up. Best
    effort — capture problems are reported but never mask the original error.
    """
    namespace, selector = config["namespace"], overlay["pod_selector"]
    listed = kube(namespace, "get", "pods", "-l", selector, "-o", "json", check=False)
    try:
        pods = json.loads(listed.stdout)["items"]
    except (json.JSONDecodeError, KeyError):
        print(f"campaign: failure diagnostics unavailable: {listed.stderr.strip()}", file=sys.stderr, flush=True)
        return
    report: dict[str, Any] = {"selector": selector, "pods": []}
    for pod in pods:
        name = pod["metadata"]["name"]
        statuses = pod.get("status", {}).get("containerStatuses", [])
        entry: dict[str, Any] = {
            "pod": name,
            "phase": pod.get("status", {}).get("phase"),
            "restarts": {status["name"]: status.get("restartCount", 0) for status in statuses},
            "waiting": {status["name"]: (status.get("state", {}).get("waiting") or {}).get("reason")
                        for status in statuses},
            "describe": kube(namespace, "describe", "pod", name, check=False).stdout,
            # describe's Events section can already be empty at capture time
            # (short cluster event TTL), and for a never-scheduled Pod the
            # FailedScheduling events are the only evidence of why.
            "events": kube(namespace, "get", "events", "--field-selector",
                           f"involvedObject.name={name}", "--sort-by=.metadata.creationTimestamp",
                           check=False).stdout,
            "logs": {},
        }
        for status in statuses:
            container = status["name"]
            current = kube(namespace, "logs", name, "-c", container,
                           f"--tail={FAILURE_LOG_TAIL}", check=False)
            entry["logs"][container] = current.stdout or current.stderr
            if status.get("restartCount"):
                previous = kube(namespace, "logs", name, "-c", container, "--previous",
                                f"--tail={FAILURE_LOG_TAIL}", check=False)
                entry["logs"][f"{container} (previous)"] = previous.stdout or previous.stderr
        report["pods"].append(entry)
    (folder / "failure-diagnostics.json").write_text(json.dumps(report, indent=2))
    print(f"Overlay failure diagnostics captured: {folder / 'failure-diagnostics.json'}", flush=True)


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    """JSONL records from one mirrored evidence file; a torn tail line is skipped."""
    records: list[dict[str, Any]] = []
    if not path.is_file():
        return records
    for line in path.read_text(errors="replace").splitlines():
        if not line.strip():
            continue
        try:
            records.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return records


def _read_json(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        return json.loads(path.read_text())
    except json.JSONDecodeError:
        return {}


def _line_content(line: str) -> str:
    """The logged content of one mirrored line, past its two timestamp prefixes."""
    return line.split(" ", 2)[2] if line.count(" ") >= 2 else ""


def traceback_block(lines: list[str], start: int) -> list[str]:
    """One traceback block from its header through the closing exception line."""
    block = [lines[start]]
    index = start + 1
    while index < len(lines):
        line = lines[index]
        block.append(line)
        index += 1
        content = _line_content(line)
        if not content.startswith((" ", "\t")) and not content.startswith((
                TRACEBACK_HEADER,
                "The above exception was the direct cause",
                "During handling of the above exception")):
            break
    return block


def bound_excerpt(lines: list[str]) -> str:
    """An excerpt short enough for a summary record, flagged when cut short."""
    truncated = len(lines) > FAILURE_EXCERPT_LINES
    text = "\n".join(lines[:FAILURE_EXCERPT_LINES])
    if len(text) > FAILURE_EXCERPT_CHARS:
        text = text[:FAILURE_EXCERPT_CHARS]
        truncated = True
    return text + "\n... (truncated)" if truncated else text


def mirrored_log_files(folder: Path, state: dict[str, Any]) -> list[dict[str, Any]]:
    """The mirror's log files by index, or by glob when no index was written."""
    if state.get("log_files"):
        return state["log_files"]
    if not (folder / "logs").is_dir():
        return []
    return [{"pod": None, "uid": None, "container": None, "path": str(path.relative_to(folder))}
            for path in sorted((folder / "logs").rglob("*.log"))]


def find_traceback(folder: Path, state: dict[str, Any]) -> dict[str, Any] | None:
    """The latest Python traceback across the mirrored container logs."""
    best: dict[str, Any] | None = None
    for entry in mirrored_log_files(folder, state):
        path = folder / entry["path"]
        if not path.is_file():
            continue
        lines = path.read_text(errors="replace").splitlines()
        for index, line in enumerate(lines):
            if _line_content(line) != TRACEBACK_HEADER:
                continue
            observed = line.split(" ", 1)[0]
            if best is not None and observed < best["observed_at"]:
                continue
            best = {"observed_at": observed, "pod": entry.get("pod"),
                    "container": entry.get("container"), "evidence": entry["path"],
                    "lines": [_line_content(item) for item in traceback_block(lines, index)]}
    return best


def _waiting_reasons(folder: Path, churn: list[dict[str, Any]]) -> list[tuple[str | None, str | None, str]]:
    """(pod, container, waiting reason) from churn records and failure diagnostics."""
    observed: list[tuple[str | None, str | None, str]] = []
    for record in churn:
        for container, reason in (record.get("last_status", {}).get("waiting") or {}).items():
            if reason:
                observed.append((record.get("pod"), container, reason))
    for pod in _read_json(folder / "failure-diagnostics.json").get("pods", []):
        for container, reason in (pod.get("waiting") or {}).items():
            if reason:
                observed.append((pod.get("pod"), container, reason))
    return observed


def classify_failure(folder: Path, replacements: int = 0) -> dict[str, Any] | None:
    """Classify a failed overlay case from its mirrored evidence.

    Returns the failure kind with a bounded excerpt of the matched evidence
    and the file it came from — vllm_crash, image_pull, scheduling,
    probe_timeout, or pod_churn — or None when no mirrored evidence exists
    and nothing matched. ``replacements`` carries a churn count observed
    outside the mirror for the case where the mirror missed it.
    """
    state = _read_json(folder / "mirror-state.json")
    churn = read_jsonl(folder / "churn.jsonl")
    events = read_jsonl(folder / "events.jsonl")
    mirrored_replacements = state.get("replacements")
    if mirrored_replacements is None:
        mirrored_replacements = sum(record.get("kind") == "replacement" for record in churn)
    base = {"replacements": max(mirrored_replacements, replacements),
            "ever_ready": state.get("ever_ready")}

    match = find_traceback(folder, state)
    if match:
        return {**base, "kind": "vllm_crash", "excerpt": bound_excerpt(match["lines"]),
                "pod": match["pod"], "container": match["container"],
                "observed_at": match["observed_at"], "evidence": match["evidence"]}
    for record in churn:
        if record.get("kind") != "restart":
            continue
        terminated = record.get("terminated") or {}
        if terminated.get("exit_code") not in (None, 0) or terminated.get("reason") == "OOMKilled":
            return {**base, "kind": "vllm_crash",
                    "excerpt": bound_excerpt([f"container {record['container']} exited "
                                              f"{terminated.get('exit_code')} "
                                              f"({terminated.get('reason')})"]),
                    "pod": record["pod"], "container": record["container"],
                    "observed_at": record.get("received_at"), "evidence": "churn.jsonl"}
    waiting = _waiting_reasons(folder, churn)
    crash = [item for item in waiting if item[2] in CRASH_WAITING_REASONS]
    if crash:
        pod, container, reason = crash[0]
        return {**base, "kind": "vllm_crash", "excerpt": bound_excerpt([f"container {container} "
                                                                         f"waiting: {reason}"]),
                "pod": pod, "container": container, "observed_at": None,
                "evidence": "failure-diagnostics.json"}
    pulls = [item for item in waiting if item[2] in IMAGE_PULL_WAITING_REASONS]
    pull_events = [event for event in events
                   if event.get("reason") in IMAGE_PULL_EVENT_REASONS
                   or any(marker in (event.get("message") or "") for marker in IMAGE_PULL_EVENT_MARKERS)]
    if pulls or pull_events:
        event = pull_events[0] if pull_events else None
        pod, container = ((pulls[0][0], pulls[0][1]) if pulls
                          else (event.get("involved_object", {}).get("name"), None))
        excerpt = (event.get("message") if event else f"container {container} waiting: {pulls[0][2]}")
        return {**base, "kind": "image_pull", "excerpt": bound_excerpt([excerpt]),
                "pod": pod, "container": container,
                "observed_at": event.get("received_at") if event else None,
                "evidence": "events.jsonl" if event else "failure-diagnostics.json"}
    schedule_events = [event for event in events if event.get("reason") in SCHEDULING_EVENT_REASONS]
    unschedulable = [item for item in waiting if item[2] == "PodUnschedulable"]
    if schedule_events or unschedulable:
        event = schedule_events[0] if schedule_events else None
        pod, container = ((unschedulable[0][0], unschedulable[0][1]) if unschedulable
                          else (event.get("involved_object", {}).get("name"), None))
        excerpt = (event.get("message") if event
                   else f"container {container} waiting: {unschedulable[0][2]}")
        return {**base, "kind": "scheduling", "excerpt": bound_excerpt([excerpt]),
                "pod": pod, "container": container,
                "observed_at": event.get("received_at") if event else None,
                "evidence": "events.jsonl" if event else "failure-diagnostics.json"}
    if not churn and replacements == 0 and state.get("ever_ready") is False:
        return {**base, "kind": "probe_timeout",
                "excerpt": bound_excerpt(["serving pods stayed up but never reached readiness; "
                                          "no pod was replaced"]),
                "observed_at": None, "evidence": "mirror-state.json"}
    if churn or replacements > 0:
        replacement = next((record for record in churn if record.get("kind") == "replacement"), None)
        return {**base, "kind": "pod_churn",
                "excerpt": bound_excerpt([f"serving pod {replacement['pod']} was replaced "
                                          "without a matching crash signal"
                                          if replacement else "serving pods were replaced "
                                          "without a matching crash signal"]),
                "pod": replacement["pod"] if replacement else None,
                "container": None, "observed_at": replacement.get("received_at") if replacement else None,
                "evidence": "churn.jsonl"}
    return None


def record_failure_classification(record: dict[str, Any], folder: Path,
                                  replacements: int = 0) -> None:
    """Attach the mirrored-evidence classification to a failed case record."""
    failure = classify_failure(folder, replacements)
    if failure:
        record["failure"] = failure


def router_deployment_names(router_manifest: str) -> list[str]:
    return [item["metadata"]["name"] for item in yaml.safe_load_all(router_manifest)
            if isinstance(item, dict) and item.get("kind") == "Deployment"]


def wait_router_ready(config: dict[str, Any], router_manifest: str) -> None:
    """Wait for the campaign-managed router Deployments to report Available."""
    for name in router_deployment_names(router_manifest):
        print(f"Waiting for router deployment {name}", flush=True)
        kube_eventually(config["namespace"], "wait", "--for=condition=Available", f"deployment/{name}",
                        f"--timeout={config['rollout_timeout_seconds']}s")


def remove_router_release(config: dict[str, Any], campaign_dir: Path,
                          summary: dict[str, Any]) -> str | None:
    """Delete the campaign's router release; None when nothing went wrong.

    A release that outlives its campaign leaves router Pods, an
    InferencePool, and RBAC that nothing reconciles, and a deployment this
    campaign keeps as its deliverable (or for trace salvage) still needs its
    router, so those records suppress the removal.
    """
    manifest = campaign_dir / "router-manifest.yaml"
    if "router" not in config or not manifest.is_file():
        return None
    if any(record.get("deployment_kept") or record.get("salvage_deployment")
           for record in summary.get("overlays", [])):
        return None
    deletion = kube(config["namespace"], "delete", "-f", str(manifest), "--ignore-not-found",
                    "--wait=true", f"--timeout={config['cleanup_timeout_seconds']}s", check=False)
    return deletion.stderr.strip() if deletion.returncode else None


def job_condition(job: dict[str, Any], kind: str) -> bool:
    return any(
        condition.get("type") == kind and condition.get("status") == "True"
        for condition in job.get("status", {}).get("conditions", [])
    )


def job_terminal(job: dict[str, Any]) -> bool:
    return job_condition(job, "Complete") or job_condition(job, "Failed")


def active_campaign_jobs(namespace: str, submitting: str) -> list[str]:
    """Campaign Jobs in the namespace that have not finished, excluding the
    submitting campaign's own Job so an idempotent resubmit stays possible;
    a Kueue-suspended Job counts, since it holds the namespace once admitted."""
    jobs = json.loads(kube(namespace, "get", "jobs", "-o", "json",
                           timeout=WATCH_KUBECTL_SECONDS).stdout)
    own = f"campaign-{submitting}"
    return sorted(
        item["metadata"]["name"]
        for item in jobs.get("items", [])
        if item["metadata"]["name"].startswith("campaign-")
        and item["metadata"].get("labels", {}).get("app.kubernetes.io/name") ==
        "benchmark-campaign"
        and item["metadata"]["name"] != own
        and not job_terminal(item)
    )


def selector_matches(selector: dict[str, str], labels: dict[str, str]) -> bool:
    return bool(selector) and all(labels.get(key) == value for key, value in selector.items())


def manifest_pod_labels(rendered: str) -> list[dict[str, str]]:
    """Pod label sets a manifest stamps, for the parallel-campaign overlap guard.

    LLMInferenceService carries no template.metadata: the operator stamps
    spec.labels and spec.prefill.labels onto the pods instead.
    """
    labels: list[dict[str, str]] = []

    def collect(value: Any) -> None:
        if isinstance(value, list):
            for item in value:
                collect(item)
            return
        if not isinstance(value, dict):
            return
        template = value.get("template")
        if isinstance(template, dict) and isinstance(template.get("spec"), dict):
            item = template.get("metadata", {}).get("labels", {})
            if isinstance(item, dict) and item and all(isinstance(key, str) and isinstance(label, str)
                                                      for key, label in item.items()):
                labels.append(item)
        for item in value.values():
            collect(item)

    for document in yaml.safe_load_all(rendered):
        collect(document)
        if isinstance(document, dict) and document.get("kind") == "LLMInferenceService":
            spec = document.get("spec")
            if isinstance(spec, dict):
                for group in (spec.get("labels"), (spec.get("prefill") or {}).get("labels")):
                    if isinstance(group, dict) and group:
                        labels.append(group)
    return labels


def manifest_service_selectors(rendered: str) -> list[tuple[str, dict[str, str]]]:
    selectors = []
    for item in yaml.safe_load_all(rendered):
        if not isinstance(item, dict) or item.get("kind") != "Service":
            continue
        selector = item.get("spec", {}).get("selector", {})
        if isinstance(selector, dict) and all(isinstance(key, str) and isinstance(value, str)
                                              for key, value in selector.items()):
            selectors.append((item["metadata"]["name"], selector))
    return selectors


def verify_parallel_isolation(config: dict[str, Any], rendered: str) -> None:
    namespace = config["namespace"]
    active = config.get("concurrent_campaigns", [])
    if not active:
        return
    for job in active:
        for attempt in range(6):
            record = kube(namespace, "get", "configmap", job, "-o", "json", check=False,
                          timeout=WATCH_KUBECTL_SECONDS)
            if not record.returncode:
                break
            state = kube(namespace, "get", "job", job, "-o", "json",
                         check=False, timeout=WATCH_KUBECTL_SECONDS)
            if state.returncode:
                break
            document = json.loads(state.stdout)
            if job_condition(document, "Complete") or job_condition(document, "Failed"):
                break
            if attempt == 5:
                raise RuntimeError(f"parallel campaign cannot read ownership record configmap/{job}: "
                                   f"{record.stderr.strip()}")
            time.sleep(1)

    pod_labels = manifest_pod_labels(rendered)
    if not pod_labels or any(labels.get(CAMPAIGN_ID_LABEL) != config["id"] for labels in pod_labels):
        raise RuntimeError(f"parallel campaign pod templates must carry "
                           f"{CAMPAIGN_ID_LABEL}={config['id']}")

    services = json.loads(kube(namespace, "get", "services", "-o", "json",
                               timeout=WATCH_KUBECTL_SECONDS).stdout)
    for service in services.get("items", []):
        selector = service.get("spec", {}).get("selector")
        if not isinstance(selector, dict):
            continue
        if any(selector_matches(selector, labels) for labels in pod_labels):
            name = service.get("metadata", {}).get("name", "<unnamed>")
            raise RuntimeError(f"parallel campaign pod labels overlap existing Service/{name} selector")

    pods = json.loads(kube(namespace, "get", "pods", "-o", "json",
                           timeout=WATCH_KUBECTL_SECONDS).stdout)
    existing = [(pod.get("metadata", {}).get("name", "<unnamed>"),
                 pod.get("metadata", {}).get("labels", {})) for pod in pods.get("items", [])]
    for service, selector in manifest_service_selectors(rendered):
        for pod, labels in existing:
            if selector_matches(selector, labels):
                raise RuntimeError(f"parallel campaign Service/{service} selector overlaps existing Pod/{pod}")


def wait_job(config: dict[str, Any], name: str, timeout: int) -> None:
    deadline = time.monotonic() + timeout
    namespace = config["namespace"]
    print(f"Waiting for benchmark Job {namespace}/{name}", flush=True)
    while time.monotonic() < deadline:
        job = json.loads(kube_eventually(namespace, "get", "job", name, "-o", "json").stdout)
        if job_condition(job, "Complete"):
            return
        if job_condition(job, "Failed"):
            raise RuntimeError(f"benchmark Job {name} failed; inspect kubectl logs -n {namespace} job/{name}")
        time.sleep(10)
    raise TimeoutError(f"benchmark Job {name} exceeded admission/runtime timeout")


def aiperf_measurements(artifact: Path, run_id: str, concurrencies: list[int]) -> list[dict[str, Any]]:
    expected_samples = dict(zip(sample_names(concurrencies), concurrencies))
    measurements = []
    for directory in sorted(artifact.iterdir()):
        data = AIPERF_REPORT.run_data(directory)
        if data is None:
            continue
        profile, metadata = data["profile"], data["metadata"]
        if metadata.get("run_id") != f"{run_id}-{directory.name}" or metadata.get("concurrency") != expected_samples.get(directory.name):
            raise RuntimeError(f"AIPerf artifact {directory.name} has unexpected run identity or concurrency")
        metrics = {}
        for key in ("request_throughput", "output_token_throughput", "time_to_first_token", "inter_token_latency"):
            value = profile.get(key, {})
            if isinstance(value, dict):
                metrics[key] = {field: value[field] for field in ("avg", "p90", "unit") if field in value}
        rate = AIPERF_REPORT.prompt_cache_hit_rate(profile)
        if rate is not None:
            metrics["prompt_cache_hit_rate"] = {
                field: rate[field] for field in ("avg", "unit") if field in rate
            }
        measurements.append({"concurrency": metadata["concurrency"], "sample": directory.name, "metrics": metrics})
    if {item["sample"] for item in measurements} != set(expected_samples):
        raise RuntimeError(f"AIPerf artifacts have samples {[item['sample'] for item in measurements]}, "
                           f"expected {list(expected_samples)}")
    return measurements


def lm_eval_sample_measurement(directory: Path, run_id: str, sample: str, concurrency: int,
                               tasks: list[str]) -> dict[str, Any]:
    """Parse one lm-eval sample directory, refusing anything incomplete.

    lm-eval nests results under a sanitized model-name directory, so the
    results file is located by glob. A requested group task (for example
    ``mmlu``) fans out to subtask entries plus a group aggregate; those extra
    entries are recorded, while a missing requested task is refused.
    """
    metadata = AIPERF_REPORT.read_json(directory / "benchmark-metadata.json")
    if not metadata:
        raise RuntimeError(f"lm-eval artifact {sample} has an unreadable benchmark-metadata.json")
    if metadata.get("run_id") != f"{run_id}-{sample}" or metadata.get("concurrency") != concurrency:
        raise RuntimeError(f"lm-eval artifact {sample} has unexpected run identity or concurrency")
    start_time, end_time = metadata.get("start_time"), metadata.get("end_time")
    if (not isinstance(start_time, (int, float)) or isinstance(start_time, bool)
            or not isinstance(end_time, (int, float)) or isinstance(end_time, bool) or end_time <= start_time):
        raise RuntimeError(f"lm-eval artifact {sample} has an invalid time window")
    results_files = sorted(directory.glob("**/results_*.json"))
    if len(results_files) != 1:
        raise RuntimeError(f"lm-eval artifact {sample} has {len(results_files)} results files, expected one")
    results = json.loads(results_files[0].read_text(encoding="utf-8"))
    entries = results.get("results")
    if not isinstance(entries, dict):
        raise RuntimeError(f"lm-eval artifact {sample} has no task results")
    missing = [task for task in tasks if task not in entries]
    if missing:
        raise RuntimeError(f"lm-eval results for {sample} are missing the requested tasks {missing}")
    parsed = {}
    for task, entry in entries.items():
        metrics = {key: {"avg": value, "unit": "fraction"}
                   for key, value in entry.items()
                   if isinstance(value, (int, float)) and not isinstance(value, bool)}
        if not metrics:
            raise RuntimeError(f"lm-eval task {task} in {sample} reports no numeric metrics")
        counts = results.get("n-samples", {}).get(task)
        effective = counts.get("effective") if isinstance(counts, dict) else None
        if counts is not None and (not isinstance(effective, int) or isinstance(effective, bool) or effective <= 0):
            raise RuntimeError(f"lm-eval task {task} in {sample} evaluated {effective!r} samples")
        parsed[task] = {"effective_samples": effective, "successful_requests": effective,
                        "error_requests": 0, "metrics": metrics}
    return {"concurrency": concurrency, "sample": sample,
            "lm_eval_version": results.get("lm_eval_version", ""),
            "git_hash": results.get("git_hash", ""),
            "start_time": start_time, "end_time": end_time, "tasks": parsed}


def lm_eval_measurements(artifact: Path, run_id: str, concurrencies: list[int],
                         tasks: list[str]) -> list[dict[str, Any]]:
    expected = dict(zip(sample_names(concurrencies), concurrencies))
    actual = {directory.name for directory in artifact.iterdir() if directory.is_dir()} \
        if artifact.is_dir() else set()
    if actual != set(expected):
        raise RuntimeError(f"lm-eval artifacts have samples {sorted(actual)}, expected {list(expected)}")
    return [lm_eval_sample_measurement(artifact / sample, run_id, sample, concurrency, tasks)
            for sample, concurrency in expected.items()]


def stage_summaries(log: str) -> list[dict[str, Any]]:
    """Every JSON object in a log that carries a Nyann-style stages list."""
    decoder = json.JSONDecoder()
    summaries = []
    for match in re.finditer(r"(?m)^\{", log):
        try:
            candidate, _ = decoder.raw_decode(log[match.start():])
        except json.JSONDecodeError:
            continue
        if isinstance(candidate, dict) and isinstance(candidate.get("stages"), list):
            summaries.append(candidate)
    return summaries


def nyann_summary(log: str) -> dict[str, Any] | None:
    summaries = stage_summaries(log)
    return summaries[-1] if summaries else None


def nyann_source_results(campaign_dir: Path, records: list[dict[str, Any]]) -> str:
    """Keep every stage metric and Nyann's original summaries in the portable HTML."""
    sections = []
    for record in records:
        nyann_benches = [bench for bench in record.get("benchmarks", []) if bench.get("tool") == "nyann"]
        if not nyann_benches:
            continue
        stage_tables = []
        for bench in nyann_benches:
            for measurement in bench.get("measurements", []):
                metrics = measurement.get("metrics", {})
                if not metrics:
                    continue
                title = f'c{measurement["concurrency"]} {measurement["sample"]}'
                stage_tables.append(f'<details><summary>{html.escape(title)} — all metrics</summary>'
                                    + AIPERF_REPORT.metrics_table(metrics) + '</details>')
        folder = campaign_dir / record["name"]
        source = ""
        for path in (folder / "nyann-job.log", folder / "nyann-live.log"):
            if not path.is_file():
                continue
            summary = nyann_summary(path.read_text(encoding="utf-8", errors="replace"))
            if summary is not None:
                source = ('<details><summary>Original Nyann JSON summary</summary>'
                          f'<pre>{html.escape(json.dumps(summary, indent=2))}</pre></details>')
                break
        if stage_tables or source:
            sections.append(f'<details><summary>{html.escape(record["name"])} — Nyann results</summary>'
                            + "".join(stage_tables) + source + '</details>')
    if not sections:
        return ""
    return ('<details class="campaign-detail"><summary>Complete Nyann source results '
            '(all stage and sweep fields)</summary>' + "".join(sections) + '</details>')


def lm_eval_results_section(entries: list[tuple[str, list[dict[str, Any]]]]) -> str:
    """Render per-case lm-eval accuracy tables from measurement records."""
    sections = []
    for name, measurements in entries:
        blocks = []
        for measurement in measurements:
            for task, entry in measurement["tasks"].items():
                count = entry["effective_samples"]
                samples = f"{count} samples" if isinstance(count, int) else "group aggregate"
                title = f'c{measurement["concurrency"]} {measurement["sample"]} · {task} · {samples}'
                blocks.append(f'<details><summary>{html.escape(title)} — all metrics</summary>'
                              + AIPERF_REPORT.metrics_table(entry["metrics"]) + '</details>')
        if blocks:
            sections.append(f'<details><summary>{html.escape(name)} — lm-eval results</summary>'
                            + "".join(blocks) + '</details>')
    if not sections:
        return ""
    return ('<details class="campaign-detail"><summary>Complete lm-eval source results '
            '(every task metric)</summary>' + "".join(sections) + '</details>')


def lm_eval_source_results(records: list[dict[str, Any]]) -> str:
    """Keep every lm-eval task metric in the portable HTML."""
    entries = []
    for record in records:
        measurements = [measurement for bench in record.get("benchmarks", [])
                        if bench.get("tool") == "lm-eval"
                        for measurement in bench.get("measurements") or []]
        if measurements:
            entries.append((record["name"], measurements))
    return lm_eval_results_section(entries)


def campaign_config_details(config: dict[str, Any]) -> str:
    """The persisted campaign configuration, verbatim."""
    return ('<details class="campaign-detail"><summary>Campaign configuration (campaign.json)</summary>'
            '<pre>' + html.escape(json.dumps(config, indent=2)) + '</pre></details>')


def trace_viewer_section(campaign_dir: Path, campaign_id: str | None = None) -> str:
    """Embed the Trace Viewer tab when a self-contained viewer build and
    traces are available."""
    embed = _trace_viewer_embed_page()
    if embed is None:
        return ""
    traces = _trace_viewer_embed_traces(campaign_dir, campaign_id)
    if not traces:
        return ""
    return AIPERF_REPORT.trace_viewer_section(embed, traces)


def _trace_viewer_embed_page() -> str | None:
    candidates = []
    override = os.environ.get("TRACE_VIEWER_EMBED")
    if override:
        candidates.append(Path(override))
    candidates.append(Path.home() / "trace-viewer" / "dist" / "tv-embed.html")
    candidates.append(AIPERF_REPORT.support_file("tv-embed.html"))
    for candidate in candidates:
        if candidate.is_file():
            return candidate.read_text("utf-8")
    return None


def _trace_viewer_embed_traces(campaign_dir: Path, campaign_id: str | None = None) -> list[tuple[str, bytes]]:
    """Pick which traces to inline in the report page.

    A campaign sweeps multiple runs and concurrencies, each producing one
    trace per rank — far too much to inline entirely (base64 adds ~33% and
    the report must stay a single file that works from file://). The policy:
    group traces by their run directory, embed one representative (rank 0)
    per group first so every sweep is represented as its own viewer pane,
    then spend whatever budget is left on the remaining ranks and traces,
    smallest first — sibling ranks of one sweep are what the viewer's merged
    multi-rank view combines.
    """
    budget = int(os.environ.get("TRACE_VIEWER_EMBED_TRACE_BUDGET_MB", "48")) * 1024 * 1024
    # Traces live in <output>/<campaign>/live-traces/... while the report is
    # rendered from a directory nested below that (campaigns/<campaign>/...),
    # so search the report directory, its parent, and its grandparent for
    # live-traces/ — no higher, or unrelated campaigns' trees get scanned.
    # Exact suffixes only: the wasm viewer parses .ktz, .json and .json.gz,
    # and a trailing wildcard would embed manifests and summaries.
    found: dict[Path, Path] = {}
    for root in [campaign_dir, *campaign_dir.parents][:3]:
        for trace in [*root.glob("live-traces/**/*.trace.json"),
                      *root.glob("live-traces/**/*.trace.json.gz"),
                      *root.glob("live-traces/**/*.ktz"),
                      *root.glob("*.trace.json"), *root.glob("*.trace.json.gz"),
                      *root.glob("*.ktz")]:
            # The campaign id must appear in the trace's path — its own name
            # for a session-prefixed export, its run directory for the
            # per-pod layout pull-traces writes — so a stray trace from an
            # earlier campaign can never be picked up.
            if campaign_id and campaign_id not in str(trace):
                continue
            found.setdefault(trace.resolve(), trace)
    traces = sorted(found.values())
    if not traces:
        return []
    groups: dict[Path, list[Path]] = {}
    for trace in traces:
        groups.setdefault(trace.parent, []).append(trace)
    for files in groups.values():
        files.sort(key=lambda p: (0 if "rank0" in p.name else 1, p.stat().st_size))
    # One representative per sweep first, then the rest smallest-first.
    representatives = [groups[directory][0] for directory in sorted(groups)]
    remainder = sorted((f for files in groups.values() for f in files[1:]),
                       key=lambda p: p.stat().st_size)
    picked: list[tuple[str, bytes]] = []
    used = 0
    for trace in representatives + remainder:
        size = trace.stat().st_size
        if used + size > budget:
            continue
        picked.append((trace.name, trace.read_bytes()))
        used += size
    return picked


def campaign_tool_sections(config: dict[str, Any], campaign_dir: Path, records: list[dict[str, Any]],
                           runs: list[dict[str, Any]], lm_eval_results_html: str) -> dict[str, str]:
    """Group the campaign header into the Config and per-tool result tabs."""
    sections = {
        "Config": (AIPERF_REPORT.aiperf_setup(config, campaign_dir)
                   + AIPERF_REPORT.nyann_setup(config, campaign_dir)
                   + AIPERF_REPORT.lm_eval_setup(config, campaign_dir)
                   + campaign_config_details(config)),
        "Nyann": (nyann_source_results(campaign_dir, records)
                  + AIPERF_REPORT.nyann_raw_outputs(campaign_dir, records)),
        "AIPerf": (AIPERF_REPORT.aiperf_raw_outputs(runs)
                   + AIPERF_REPORT.aiperf_source_results(runs)),
        "lm-eval": (AIPERF_REPORT.lm_eval_results_tables(campaign_dir, records)
                    + lm_eval_results_html
                    + AIPERF_REPORT.lm_eval_raw_outputs(campaign_dir, records)),
        "Trace Viewer": trace_viewer_section(campaign_dir, campaign_id=config.get("id")),
    }
    return {name: section for name, section in sections.items() if section}


def nyann_measurements(log: str, concurrencies: list[int]) -> list[dict[str, Any]]:
    summary = nyann_summary(log)
    if summary is None:
        raise RuntimeError("Nyann Job completed without a machine-readable stage summary in its logs")
    stages = summary["stages"]
    if [stage.get("concurrency") for stage in stages] != concurrencies:
        raise RuntimeError("Nyann stage concurrencies differ from the requested sweep")

    def latency_stats(values: dict[str, Any]) -> dict[str, Any]:
        result = {key: value for key, value in values.items()
                  if key in {"avg", "min", "p10", "p50", "p90", "p95", "p99", "max"}}
        if "avg" not in result and "mean" in values:
            result["avg"] = values["mean"]
        result["unit"] = "ms"
        return result

    measurements = []
    for index, stage in enumerate(stages, 1):
        successes = stage["successful_requests"]
        errors = stage["error_requests"]
        duration = stage["duration_seconds"]
        if successes <= 0 or duration <= 0:
            raise RuntimeError(f"Nyann stage {index} has no successful requests or measured duration")
        metrics = {"concurrency": {"avg": stage["concurrency"], "unit": "requests"},
                   "stage_duration": {"avg": duration, "unit": "s"},
                   "total_request_count": {"avg": stage.get("total_requests", successes + errors), "unit": "requests"},
                   "successful_request_count": {"avg": successes, "unit": "requests"},
                   "error_request_count": {"avg": errors, "unit": "requests"},
                   "request_throughput": {"avg": successes / duration, "unit": "req/s"},
                   "output_token_throughput": {"avg": stage["output_tokens_per_second"], "unit": "tokens/s"},
                   "time_to_first_token": latency_stats(stage["ttft_ms"]),
                   "inter_token_latency": latency_stats(stage["itl_ms"]),
                   "request_count": {"avg": successes, "unit": "requests"},
                   "request_error_rate": {"avg": 100 * errors / (successes + errors), "unit": "%"}}
        if isinstance(stage.get("e2e_latency_ms"), dict):
            metrics["request_latency"] = latency_stats(stage["e2e_latency_ms"])
        if "total_output_tokens" in stage:
            metrics["total_output_tokens"] = {"avg": stage["total_output_tokens"], "unit": "tokens"}
            metrics["output_tokens_per_request"] = {"avg": stage["total_output_tokens"] / successes,
                                                     "unit": "tokens/request"}
        measurements.append({"concurrency": stage["concurrency"], "sample": f"stage-{index}",
                             "successful_requests": successes, "error_requests": errors, "metrics": metrics})
    return measurements


def nyann_live_measurements(log: str, concurrencies: list[int], duration_seconds: int) -> list[dict[str, Any]]:
    """Read completed Nyann stage rows while its final JSON is still unavailable."""
    try:
        return nyann_measurements(log, concurrencies)
    except RuntimeError as exc:
        if "without a machine-readable stage summary" not in str(exc):
            raise
    stages: dict[int, dict[str, Any]] = {}
    current_stage = None

    def milliseconds(value: str) -> float:
        match = re.fullmatch(r"([\d.]+)(ms|s)", value)
        if match is None:
            raise ValueError(value)
        return float(match.group(1)) * (1000 if match.group(2) == "s" else 1)

    for line in log.splitlines():
        started = re.search(r'Stage started" stage=(\d+)/\d+ concurrency=(\d+)', line)
        if started:
            index, concurrency = map(int, started.groups())
            current_stage = index if 1 <= index <= len(concurrencies) and concurrencies[index - 1] == concurrency else None
            continue
        columns = line.split()
        if current_stage is None or len(columns) != 14 or not all(value.isdigit() for value in columns[:4]):
            continue
        try:
            concurrency, successes, errors, _ = map(int, columns[:4])
            if concurrency != concurrencies[current_stage - 1] or successes <= 0 or duration_seconds <= 0:
                continue
            throughput = float(columns[4])
            ttft = [milliseconds(value) for value in columns[5:10]]
            itl = [milliseconds(value) for value in columns[10:14]]
        except ValueError:
            continue
        stages[current_stage] = {
            "concurrency": concurrency, "sample": f"stage-{current_stage}",
            "successful_requests": successes, "error_requests": errors,
            "metrics": {
                "concurrency": {"avg": concurrency, "unit": "requests"},
                "stage_duration": {"avg": duration_seconds, "unit": "s"},
                "total_request_count": {"avg": successes + errors, "unit": "requests"},
                "successful_request_count": {"avg": successes, "unit": "requests"},
                "error_request_count": {"avg": errors, "unit": "requests"},
                "request_throughput": {"avg": successes / duration_seconds, "unit": "req/s"},
                "output_token_throughput": {"avg": throughput, "unit": "tokens/s"},
                "time_to_first_token": {**dict(zip(("avg", "p10", "p50", "p95", "p99"), ttft)), "unit": "ms"},
                "inter_token_latency": {**dict(zip(("p10", "p50", "p95", "p99"), itl)), "unit": "ms"},
                "request_count": {"avg": successes, "unit": "requests"},
                "request_error_rate": {"avg": 100 * errors / (successes + errors), "unit": "%"},
                "total_output_tokens": {"avg": int(columns[3]), "unit": "tokens"},
                "output_tokens_per_request": {"avg": int(columns[3]) / successes, "unit": "tokens/request"},
            },
        }
        current_stage = None
    return [stages[index] for index in sorted(stages)]


def nyann_distribution(values: list[float], unit: str = "ms") -> dict[str, Any]:
    ordered = sorted(values)
    result = {"avg": sum(ordered) / len(ordered), "min": ordered[0], "max": ordered[-1], "unit": unit}
    for percentile in (10, 50, 90, 95, 99):
        position = (len(ordered) - 1) * percentile / 100
        lower = math.floor(position)
        upper = math.ceil(position)
        result[f"p{percentile}"] = ordered[lower] + (ordered[upper] - ordered[lower]) * (position - lower)
    return result


def enrich_nyann_request_metrics(measurements: list[dict[str, Any]], log: str,
                                 concurrencies: list[int], duration_seconds: int,
                                 request_files: list[Path]) -> None:
    """Calculate request-level TPOT from Nyann JSONL, excluding warmup and stage crossings."""
    if not request_files or not measurements:
        return
    windows = nyann_stage_windows(log, concurrencies, measurements, duration_seconds)
    samples = {item["sample"]: item for item in measurements if item["sample"] in windows}
    values = {sample: {"count": 0, "tpot": [], "e2e": [], "prompt_tokens": [],
                       "output_tokens": [], "second_token": [], "conversations": Counter()}
              for sample in samples}
    for path in request_files:
        with path.open(encoding="utf-8", errors="replace") as source:
            for line in source:
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    continue  # A live snapshot can end in a partial JSONL line.
                if row.get("status") != "ok":
                    continue
                start, end = row.get("t0"), row.get("tend")
                if not isinstance(start, (int, float)) or not isinstance(end, (int, float)):
                    continue
                for sample in samples:
                    window_start, window_end = windows[sample]
                    if not window_start <= start < window_end or not window_start <= end < window_end:
                        continue
                    bucket = values[sample]
                    bucket["count"] += 1
                    for key in ("prompt_tokens", "output_tokens"):
                        if isinstance(row.get(key), int) and row[key] >= 0:
                            bucket[key].append(row[key])
                    if isinstance(row.get("conv_id"), str):
                        bucket["conversations"][row["conv_id"]] += 1
                    latency = row.get("latency_ms")
                    ttft = row.get("ttft_ms")
                    tokens = row.get("output_tokens")
                    itls = row.get("itls_ms")
                    if (isinstance(ttft, (int, float)) and math.isfinite(ttft) and
                            isinstance(itls, list) and itls and
                            isinstance(itls[0], (int, float)) and math.isfinite(itls[0])):
                        bucket["second_token"].append(ttft + itls[0])
                    if isinstance(latency, (int, float)) and math.isfinite(latency) and latency >= 0:
                        bucket["e2e"].append(float(latency))
                        if (isinstance(ttft, (int, float)) and math.isfinite(ttft) and
                                isinstance(tokens, int) and tokens > 1 and latency >= ttft):
                            bucket["tpot"].append((latency - ttft) / (tokens - 1))
                    break
    for sample, bucket in values.items():
        item = samples[sample]
        if bucket["count"] != item["successful_requests"]:
            continue  # Wait for a complete snapshot rather than plot a biased distribution.
        if bucket["tpot"]:
            item["metrics"]["time_per_output_token"] = nyann_distribution(bucket["tpot"])
        if "request_latency" not in item["metrics"] and bucket["e2e"]:
            item["metrics"]["request_latency"] = nyann_distribution(bucket["e2e"])
        if bucket["second_token"]:
            item["metrics"]["time_to_second_token"] = nyann_distribution(bucket["second_token"])
        for key in ("prompt_tokens", "output_tokens"):
            values = bucket[key]
            # Nyann records prompt_tokens as 0 on rows it never counts, so a
            # bucket of all zeros means the field went unreported, not that
            # every prompt was empty.
            if key == "prompt_tokens" and values and not any(values):
                continue
            if len(values) == bucket["count"]:
                item["metrics"][f"{key}_per_request"] = nyann_distribution(values, "tokens/request")
                if key == "prompt_tokens":
                    item["metrics"]["total_prompt_tokens"] = {"avg": sum(values), "unit": "tokens"}
                    duration = item["metrics"].get("stage_duration", {}).get("avg")
                    if duration:
                        item["metrics"]["input_token_throughput"] = {
                            "avg": sum(values) / duration, "unit": "tokens/s"}
        conversations = bucket["conversations"]
        if conversations:
            item["metrics"]["conversation_count"] = {"avg": len(conversations), "unit": "conversations"}
            item["metrics"]["turns_per_conversation"] = nyann_distribution(
                list(conversations.values()), "turns/conversation")


def nyann_stage_windows(log: str, concurrencies: list[int],
                        measurements: list[dict[str, Any]], duration_seconds: int) -> dict[str, tuple[float, float]]:
    """Use Nyann's recorded stage times, or completed live rows and scheduled duration."""
    for candidate in reversed(stage_summaries(log)):
        timestamps = candidate.get("timestamps", {}).get("stages", [])
        if len(timestamps) != len(concurrencies) or [stage.get("concurrency") for stage in timestamps] != concurrencies:
            raise RuntimeError("Nyann stage timestamps differ from the requested sweep")
        windows = {}
        for index, stage in enumerate(timestamps, 1):
            start, end = stage["start_time"], stage["end_time"]
            if not isinstance(start, (int, float)) or not isinstance(end, (int, float)) or end <= start:
                raise RuntimeError(f"Nyann stage {index} has invalid timestamps")
            windows[f"stage-{index}"] = (start, end)
        return windows
    starts = {}
    for match in re.finditer(
        r'(?m)^time=(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z).*?'
        r'Stage started" stage=(\d+)/\d+ concurrency=(\d+)', log):
        timestamp, index, concurrency = match.groups()
        index = int(index)
        if 1 <= index <= len(concurrencies) and concurrencies[index - 1] == int(concurrency):
            starts[index] = datetime.fromisoformat(timestamp.replace("Z", "+00:00")).timestamp()
    windows = {}
    for measurement in measurements:
        match = re.fullmatch(r"stage-(\d+)", measurement["sample"])
        if match is None:
            continue
        index = int(match.group(1))
        if index not in starts:
            continue
        start = starts[index]
        end = starts.get(index + 1, start + duration_seconds)
        if end > start:
            windows[measurement["sample"]] = (start, end)
    return windows


# A kubectl port-forward through a slow tunnel can take over a minute to
# answer its first /api/health probe; readiness must budget elapsed time,
# because a listener that is not accepting yet fails every probe instantly.
GRAFANA_FORWARD_SECONDS = 300
# A wedged export over a slow tunnel would otherwise block the preview render
# forever; a bounded one surfaces as a retryable failure on the next refresh.
GRAFANA_EXPORT_SECONDS = 900


@contextmanager
def grafana_connection(monitoring: dict[str, str]):
    """Use configured in-cluster URL or a short-lived local service tunnel."""
    if "grafana_url" in monitoring:
        user = os.environ.get("CAMPAIGN_GRAFANA_USER")
        password = os.environ.get("CAMPAIGN_GRAFANA_PASSWORD")
        if not user or not password:
            raise RuntimeError("Grafana credentials from monitoring.auth_secret are unavailable")
        yield monitoring["grafana_url"], f"{user}:{password}"
        return
    namespace = monitoring["grafana_namespace"]
    secret = json.loads(kube(namespace, "get", "secret", monitoring["auth_secret"], "-o", "json").stdout)
    try:
        user = base64.b64decode(secret["data"]["admin-user"]).decode()
        password = base64.b64decode(secret["data"]["admin-password"]).decode()
    except (KeyError, ValueError, UnicodeDecodeError) as exc:
        raise RuntimeError("Grafana Secret needs admin-user and admin-password") from exc
    if os.environ.get("KUBERNETES_SERVICE_HOST"):
        # Inside the cluster the Service is directly reachable; the runner's
        # Grant to read the Secret above comes from campaign-prepare.
        yield (f"http://{monitoring['grafana_service']}.{namespace}.svc.cluster.local",
               f"{user}:{password}")
        return
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    forward = subprocess.Popen(
        ["kubectl", "-n", namespace, "port-forward", f"svc/{monitoring['grafana_service']}", f"{port}:80"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    url = f"http://127.0.0.1:{port}"
    try:
        deadline = time.monotonic() + GRAFANA_FORWARD_SECONDS
        while time.monotonic() < deadline:
            if forward.poll() is not None:
                raise RuntimeError("Grafana port-forward exited before becoming ready")
            try:
                with urllib.request.urlopen(url + "/api/health", timeout=5):
                    break
            except (OSError, urllib.error.URLError):
                time.sleep(0.5)
        else:
            raise RuntimeError("Grafana port-forward did not become ready")
        yield url, f"{user}:{password}"
    finally:
        forward.terminate()
        try:
            forward.wait(timeout=5)
        except subprocess.TimeoutExpired:
            forward.kill()
            forward.wait()


def grafana_export_command(url: str, auth: str, monitoring: dict[str, Any]) -> tuple[dict[str, str], list[str]]:
    """Env and command prefix for one export_dashboard.py invocation; append mode args."""
    env = os.environ.copy()
    env["CAMPAIGN_GRAFANA_AUTH"] = auth
    command = [sys.executable, str(ROOT / "export_dashboard.py"),
               "--grafana-url", url, "--auth-env", "CAMPAIGN_GRAFANA_AUTH",
               "--dashboard", monitoring["dashboard_uid"]]
    return env, command


# The Prometheus Operator must reload its config and finish a first scrape of
# the fresh PodMonitor before the check can pass.
SCRAPE_CHECK_SECONDS = 180


def check_scrape_targets(config: dict[str, Any], serving_pods: list[str]) -> None:
    """Refuse to benchmark serving Pods Prometheus is not scraping."""
    names = [entry.split(":", 1)[0] for entry in serving_pods]
    if not names:
        raise RuntimeError("scrape check needs the serving Pod names")
    with grafana_connection(config["monitoring"]) as (url, auth):
        env, command = grafana_export_command(url, auth, config["monitoring"])
        command += ["--pod-regex", "|".join(re.escape(name) for name in names),
                    "--metrics-namespace", config["namespace"],
                    "scrape-check", "--timeout", str(SCRAPE_CHECK_SECONDS)]
        result = call(command, env=env, check=False, timeout=GRAFANA_EXPORT_SECONDS)
    if result.returncode:
        raise RuntimeError(f"Prometheus is not scraping the serving Pods in namespace "
                           f"{config['namespace']}: {(result.stderr or result.stdout).strip()}")


def export_campaign_monitoring(config: dict[str, Any], artifact: Path, serving_pods: list[str],
                               measurements: list[dict[str, Any]]) -> None:
    """Use the existing Grafana exporter on the completed AIPerf sweep."""
    monitoring = config.get("monitoring")
    if not monitoring:
        return
    log_path = artifact / "aiperf-job.log"
    if not log_path.is_file():
        raise RuntimeError("AIPerf job log was not persisted for the Grafana export")
    names = [entry.split(":", 1)[0] for entry in serving_pods]
    if not names:
        raise RuntimeError("Grafana export needs the saved serving Pod names")
    directories = [artifact / measurement["sample"] for measurement in measurements]
    with grafana_connection(monitoring) as (url, auth):
        env, command = grafana_export_command(url, auth, monitoring)
        command += ["--aiperf-log", str(log_path), "--pod-regex", "|".join(re.escape(name) for name in names),
                    "--metrics-namespace", config["namespace"],
                    "results", *(str(directory) for directory in directories), "--pad", "0"]
        output = call(command, env=env, timeout=GRAFANA_EXPORT_SECONDS).stdout
    (artifact / "grafana-export.log").write_text(output)
    if any(not (directory / "dashboard.html").is_file() or not (directory / "dashboard.html").stat().st_size
           for directory in directories):
        raise RuntimeError("Grafana exporter did not produce every AIPerf dashboard")


def export_nyann_monitoring(config: dict[str, Any], overlay_dir: Path, serving_pods: list[str],
                            measurements: list[dict[str, Any]], log: str, bench: dict[str, Any]) -> None:
    """Export one Grafana dashboard for each completed Nyann stage."""
    monitoring = config.get("monitoring")
    if not monitoring or not measurements:
        return
    names = [entry.split(":", 1)[0] for entry in serving_pods]
    if not names:
        raise RuntimeError("Nyann Grafana export needs the serving Pod names")
    windows = nyann_stage_windows(log, bench["concurrencies"], measurements, bench["duration_seconds"])
    if {item["sample"] for item in measurements} - set(windows):
        raise RuntimeError("Nyann log has no time window for a completed stage")
    tasks = []
    for measurement in measurements:
        sample = measurement["sample"]
        start, end = windows[sample]
        directory = overlay_dir / "nyann" / sample
        directory.mkdir(parents=True, exist_ok=True)
        dashboard = directory / "dashboard.html"
        marker = directory / "dashboard-window.json"
        identity = {"start": start, "end": end, "pods": names,
                    "dashboard_uid": monitoring["dashboard_uid"]}
        if dashboard.is_file() and dashboard.stat().st_size and AIPERF_REPORT.read_json(marker) == identity:
            continue
        tasks.append((sample, start, end, directory, dashboard, marker, identity))
    if not tasks:
        return
    with grafana_connection(monitoring) as (url, auth):
        for sample, start, end, directory, dashboard, marker, identity in tasks:
            staged = directory / "dashboard.html.tmp"
            env, command = grafana_export_command(url, auth, monitoring)
            command += ["--pod-regex", "|".join(re.escape(name) for name in names),
                        "--metrics-namespace", config["namespace"],
                        "single", "--start", str(start), "--end", str(end), "--output", str(staged)]
            try:
                call(command, env=env, timeout=GRAFANA_EXPORT_SECONDS)
                if not staged.is_file() or not staged.stat().st_size:
                    raise RuntimeError(f"Grafana exporter did not produce {sample} dashboard")
                staged.replace(dashboard)
                marker.write_text(json.dumps(identity, indent=2) + "\n")
            finally:
                staged.unlink(missing_ok=True)


def export_lm_eval_monitoring(config: dict[str, Any], overlay_dir: Path, serving_pods: list[str],
                              measurements: list[dict[str, Any]]) -> None:
    """Export one Grafana dashboard per completed lm-eval sample.

    The measurement records carry the window the eval actually ran in, so
    unlike Nyann no log re-parse is needed.
    """
    monitoring = config.get("monitoring")
    if not monitoring or not measurements:
        return
    names = [entry.split(":", 1)[0] for entry in serving_pods]
    if not names:
        raise RuntimeError("lm-eval Grafana export needs the serving Pod names")
    tasks = []
    for measurement in measurements:
        sample = measurement["sample"]
        start, end = measurement["start_time"], measurement["end_time"]
        if not isinstance(start, (int, float)) or not isinstance(end, (int, float)) or end <= start:
            raise RuntimeError(f"lm-eval sample {sample} has no usable time window")
        directory = overlay_dir / "lm-eval" / sample
        directory.mkdir(parents=True, exist_ok=True)
        dashboard = directory / "dashboard.html"
        marker = directory / "dashboard-window.json"
        identity = {"start": start, "end": end, "pods": names,
                    "dashboard_uid": monitoring["dashboard_uid"]}
        if dashboard.is_file() and dashboard.stat().st_size and AIPERF_REPORT.read_json(marker) == identity:
            continue
        tasks.append((sample, start, end, directory, dashboard, marker, identity))
    if not tasks:
        return
    with grafana_connection(monitoring) as (url, auth):
        for sample, start, end, directory, dashboard, marker, identity in tasks:
            staged = directory / "dashboard.html.tmp"
            env, command = grafana_export_command(url, auth, monitoring)
            command += ["--pod-regex", "|".join(re.escape(name) for name in names),
                        "--metrics-namespace", config["namespace"],
                        "single", "--start", str(start), "--end", str(end), "--output", str(staged)]
            try:
                call(command, env=env, timeout=GRAFANA_EXPORT_SECONDS)
                if not staged.is_file() or not staged.stat().st_size:
                    raise RuntimeError(f"Grafana exporter did not produce {sample} dashboard")
                staged.replace(dashboard)
                marker.write_text(json.dumps(identity, indent=2) + "\n")
            finally:
                staged.unlink(missing_ok=True)


def export_case_monitoring(config: dict[str, Any], record: dict[str, Any], campaign_dir: Path) -> None:
    """Export Grafana dashboards for one record's completed benchmarks.

    Runs after the serving overlay is torn down: the measurement windows, Pod
    names, and benchmark Job logs are already persisted and Prometheus keeps
    its series past the Pods, so serving GPUs do not stay allocated for the
    export. A failed export marks the bench ``monitoring: failed`` without
    failing the benchmark; campaigns with ``require_monitoring`` (the default
    when a monitoring block is present) fail instead.
    """
    for bench in record.get("benchmarks") or []:
        if bench.get("status") != "completed" or bench.get("monitoring") in {"completed", "skipped"}:
            continue
        if not config.get("monitoring"):
            bench["monitoring"] = "skipped"
            continue
        # A profiled load holds its concurrency for the capture; it records
        # no measurements, so there are no sample windows to export.
        if bench.get("profiled"):
            bench["monitoring"] = "skipped"
            continue
        folder = campaign_dir / record["name"]
        try:
            if bench["tool"] == "aiperf":
                export_campaign_monitoring(config, Path(bench["artifacts"]),
                                           record.get("serving_pods", []), bench["measurements"])
            elif bench["tool"] == "nyann":
                log = (folder / "nyann-job.log").read_text(errors="replace")
                export_nyann_monitoring(config, folder, record.get("serving_pods", []),
                                        bench["measurements"], log, bench)
            elif bench["tool"] == "lm-eval":
                export_lm_eval_monitoring(config, folder, record.get("serving_pods", []),
                                          bench["measurements"])
            bench["monitoring"] = "completed"
        except Exception as exc:
            bench["monitoring"] = "failed"
            bench["monitoring_error"] = f"Grafana export failed: {exc}"


def serving_selector(overlay: dict[str, Any]) -> str:
    """The serving labels the overlay's pods carry, minus the model label.

    Overlays spell the serving label differently (inference-serving vs
    inferenceServing); the benchmark tools must select on what the pods carry.
    """
    model_key = overlay.get("model_label_key", "llm-d.ai/model")
    parts = [part for part in overlay["pod_selector"].split(",") if not part.startswith(f"{model_key}=")]
    return ",".join(parts) or "llm-d.ai/inference-serving=true"


# The runner timeout must exceed the client grace and the profiler trace dump.
AIPERF_AGENTIC_CACHE_WARMUP_SECONDS = 5
AIPERF_AGENTIC_WARMUP_GRACE_SECONDS = 600
PROFILE_TRACE_DIGEST_SECONDS = 3600


def benchmark_runtime(bench: dict[str, Any], profiled: bool) -> int:
    """Wall-clock budget for one benchmark sweep's Job."""
    per_sample = bench["timeout_seconds"] if bench["tool"] == "lm-eval" else bench["duration_seconds"]
    samples = len(bench["concurrencies"])
    runtime = samples * per_sample + 7200
    if bench["tool"] == "nyann":
        runtime += bench["warmup_seconds"]
    if bench["tool"] == "aiperf":
        grace = bench.get("agentic_warmup_grace_period_seconds",
                          AIPERF_AGENTIC_WARMUP_GRACE_SECONDS)
        runtime += samples * grace
    if profiled:
        runtime += samples * PROFILE_TRACE_DIGEST_SECONDS
    return runtime


def submit_one_benchmark(config: dict[str, Any], overlay: dict[str, Any], bench: dict[str, Any],
                         campaign_dir: Path, baseline: list[str], commit: str | None, source_commit: str,
                         run_id: str, router_deployments: list[str] | None = None,
                         profile_env: dict[str, str] | None = None) -> dict[str, Any]:
    tool = bench["tool"]
    stem = run_id.removeprefix(f"{config['id']}-{overlay['name']}-")
    env = os.environ.copy()
    env.update({"MODEL_LABEL": overlay["model_label"],
                "MODEL_LABEL_KEY": overlay.get("model_label_key", "llm-d.ai/model"),
                "RESULTS_PVC": config["results_pvc"],
                "LIVE_AIPERF_NAMESPACE": config["namespace"], "LIVE_NYANN_NAMESPACE": config["namespace"],
                "LIVE_LM_EVAL_NAMESPACE": config["namespace"],
                "LIVE_AIPERF_RUN_ID": run_id, "LIVE_NYANN_RUN_ID": run_id,
                "LIVE_LM_EVAL_RUN_ID": run_id,
                "LIVE_BENCHMARK_CAMPAIGN": config["id"],
                "LIVE_BENCHMARK_SOURCE_REF": config["source"]["ref"],
                "LIVE_BENCHMARK_SOURCE_COMMIT": source_commit,
                "LIVE_BENCHMARK_SOURCE_KIND": "llm-d"})
    env["LIVE_SERVING_SELECTOR"] = serving_selector(overlay)
    if profile_env:
        env.update(profile_env)
    if config["admission"] == "direct":
        env["LIVE_BENCHMARK_ADMISSION"] = "direct"
    else:
        env["LIVE_BENCHMARK_QUEUE"] = config["benchmark_queue"]
    if "base_url" in config:
        env["BASE_URL"] = config["base_url"]
    if config.get("job_node_selector"):
        env["LIVE_BENCHMARK_NODE_SELECTOR"] = ",".join(
            f"{key}={value}" for key, value in config["job_node_selector"].items())
    if config.get("excluded_nodes"):
        env["LIVE_BENCHMARK_EXCLUDED_NODES"] = ",".join(config["excluded_nodes"])
    if config.get("job_run_as_user"):
        env["LIVE_BENCHMARK_RUN_AS_USER"] = str(config["job_run_as_user"])
    concurrencies = ",".join(str(value) for value in bench["concurrencies"])
    if tool == "aiperf":
        resources = config.get("aiperf_resources")
        if resources:
            env["AIPERF_MEMORY_REQUEST"] = resources["requests"]["memory"]
            env["AIPERF_MEMORY_LIMIT"] = resources["limits"]["memory"]
        if "agentic_cache_warmup_requests_per_lane" in bench:
            env.pop("AIPERF_AGENTIC_CACHE_WARMUP_DURATION_SECONDS", None)
            env["AIPERF_AGENTIC_CACHE_WARMUP_REQUESTS_PER_LANE"] = str(
                bench["agentic_cache_warmup_requests_per_lane"])
        else:
            env.pop("AIPERF_AGENTIC_CACHE_WARMUP_REQUESTS_PER_LANE", None)
            env["AIPERF_AGENTIC_CACHE_WARMUP_DURATION_SECONDS"] = str(
                bench.get("agentic_cache_warmup_duration_seconds",
                          AIPERF_AGENTIC_CACHE_WARMUP_SECONDS))
        env["AIPERF_AGENTIC_WARMUP_GRACE_PERIOD_SECONDS"] = str(
            bench.get("agentic_warmup_grace_period_seconds",
                      AIPERF_AGENTIC_WARMUP_GRACE_SECONDS))
        if "max_context_length" in bench:
            env["MAX_CONTEXT_LENGTH"] = str(bench["max_context_length"])
        if "tokenizer" in bench:
            env["AIPERF_TOKENIZER"] = bench["tokenizer"]
            if "tokenizer_revision" in bench:
                env["AIPERF_TOKENIZER_REVISION"] = bench["tokenizer_revision"]
        if "router" in config and not router_deployments:
            raise ValueError(f"{overlay['name']}: the aiperf client restarts the campaign router "
                             f"between stages, but no router Deployments were passed")
        if router_deployments:
            env["LIVE_AIPERF_ROUTER_DEPLOYMENTS"] = ",".join(router_deployments)
        cmd = ["bash", str(ROOT / "live-aiperf/submit.sh"), concurrencies, str(bench["duration_seconds"])]
    elif tool == "lm-eval":
        cmd = ["bash", str(ROOT / "live-lm-eval/submit.sh"), concurrencies,
               ",".join(bench["tasks"]), str(bench["num_fewshot"]), str(bench["max_gen_toks"]),
               str(bench["timeout_seconds"]), *bench.get("lm_eval_args", [])]
    else:
        cmd = ["bash", str(ROOT / "live-nyann/submit.sh"), concurrencies,
               str(bench["isl"]), str(bench["osl"]), str(bench["duration_seconds"]),
               str(bench["warmup_seconds"])]
    print(f"Submitting {tool} sweep for {overlay['name']}: {concurrencies}", flush=True)
    output = call(cmd, env=env).stdout
    (campaign_dir / f"{stem}-submit.log").write_text(output)
    match = JOB_LINE.search(output)
    if not match:
        raise RuntimeError(f"{tool} submit did not return a Job name")
    job_name = match.group(1)
    job = json.loads(kube(config["namespace"], "get", "job", job_name, "-o", "json").stdout)
    actual_id = job["metadata"].get("annotations", {}).get("benchmark.llm-d.ai/run-id")
    if actual_id != run_id:
        raise RuntimeError(f"{job_name} has unexpected run ID {actual_id!r}")
    runtime = benchmark_runtime(bench, profile_env is not None)
    try:
        wait_job(config, job_name, config["admission_timeout_seconds"] + runtime)
    except Exception as failure:
        diagnostics_path = campaign_dir / f"{stem}-job-failure.txt"
        diagnostics = []
        for label, args in (("Logs", ("logs", f"job/{job_name}", "--all-containers=true")),
                            ("Job", ("describe", "job", job_name)),
                            ("Pods", ("describe", "pods", "-l", f"job-name={job_name}"))):
            try:
                result = kube(config["namespace"], *args, check=False)
                diagnostics.append(f"## {label}\n{result.stdout}{result.stderr}")
            except Exception as exc:
                diagnostics.append(f"## {label}\nCould not collect diagnostics: {exc}\n")
        diagnostics_path.write_text("\n".join(diagnostics))
        deleted = kube(config["namespace"], "delete", "job", job_name, "--ignore-not-found",
                       "--cascade=foreground", "--wait=true",
                       f"--timeout={config['cleanup_timeout_seconds']}s", check=False)
        if deleted.returncode:
            raise CleanupError(f"could not remove child Job {job_name}: {deleted.stderr.strip()}") from failure
        raise RuntimeError(f"{failure}; diagnostics: {diagnostics_path}") from failure
    if snapshot(config["namespace"], overlay["pod_selector"]) != baseline or \
            build_commit(config["namespace"], build_configmap_names(config["id"])[1]) != commit:
        raise DeploymentChangedError(f"{overlay['name']}: serving deployment changed during {tool} benchmark")
    artifact_root = {"aiperf": "aiperf-agentx", "nyann": "nyann-agentx", "lm-eval": "lm-eval-agentx"}[tool]
    artifact = Path(f"/workload/{artifact_root}/{run_id}")
    if not artifact.exists():
        raise RuntimeError(f"{job_name} completed without expected artifacts: {artifact}")
    measurements = []
    if tool == "aiperf":
        # A profiled load exists to hold the engines at a concurrency while
        # the profiler captures; its e2e numbers are not evidence.
        if profile_env is None:
            measurements = aiperf_measurements(artifact, run_id, bench["concurrencies"])
        # Persisted while the benchmark Job still exists so the monitoring
        # export can run after the serving overlay is torn down.
        log = kube(config["namespace"], "logs", f"job/{job_name}", "--timestamps=true").stdout
        (artifact / "aiperf-job.log").write_text(log)
    elif tool == "lm-eval":
        measurements = lm_eval_measurements(artifact, run_id, bench["concurrencies"], bench["tasks"])
        log = kube(config["namespace"], "logs", f"job/{job_name}").stdout
        (campaign_dir / f"{stem}-job.log").write_text(log)
    else:
        log = kube(config["namespace"], "logs", f"job/{job_name}").stdout
        (campaign_dir / f"{stem}-job.log").write_text(log)
        capture_nyann_stack(config, overlay, job_name, campaign_dir)
        measurements = nyann_measurements(log, bench["concurrencies"])
        enrich_nyann_request_metrics(measurements, log, bench["concurrencies"], bench["duration_seconds"],
                                     sorted(artifact.glob("requests_*.jsonl")))
    # The Job Pods keep their containerStatuses after completion, so the
    # digest each container actually pulled survives the run.
    job_digests = pod_image_digests(json.loads(
        kube(config["namespace"], "get", "pods", "-l", f"job-name={job_name}", "-o", "json").stdout))
    # Monitoring dashboards are exported after teardown (see
    # export_case_monitoring): Prometheus keeps the series past the serving
    # Pods, so the GPUs they hold are released first.
    result = {"tool": tool, "job": job_name, "run_id": run_id, "artifacts": str(artifact),
              "report": f"{artifact}/index.html" if tool == "aiperf" and profile_env is None else None,
              "measurements": measurements, "status": "completed", "monitoring": "pending",
              "benchmark_image_digests": {name: image for images in job_digests.values()
                                          for name, image in images.items()}}
    if profile_env is not None:
        result["profiled"] = True
    if tool == "nyann":
        # The post-teardown export needs the sweep shape to recompute windows.
        result["concurrencies"] = bench["concurrencies"]
        result["duration_seconds"] = bench["duration_seconds"]
    return result


def submit_benchmark(config: dict[str, Any], overlay: dict[str, Any], bench: dict[str, Any],
                     campaign_dir: Path, baseline: list[str], commit: str | None, source_commit: str,
                     router_deployments: list[str] | None = None) -> dict[str, Any]:
    tool = bench["tool"]
    if tool != "vllm-profile":
        return submit_one_benchmark(config, overlay, bench, campaign_dir, baseline, commit, source_commit,
                                    f"{config['id']}-{overlay['name']}-{tool}",
                                    router_deployments=router_deployments)
    role = bench["role"]
    point = bench["point"]
    base = profile_run_id(config["id"], overlay["name"], bench)
    prefix_base = f"{config['id']}-{overlay['name']}{profile_suffix(bench)}"
    prefixes = session_prefixes(config["id"], overlay["name"], bench)
    target = f"sample {point['sample']}" if "sample" in point else "every sample of the sweep"
    print(f"Submitting vllm-profile {role} sweep for {overlay['name']}: "
          f"profiling {point['benchmark']} {target}", flush=True)
    nested_rows: list[dict[str, Any]] = []
    result = {"tool": "vllm-profile", "run_id": base, "role": role, "point": dict(point),
              "artifacts": f"{PROFILE_ARTIFACT_ROOT}/{base}", "report": None,
              "measurements": [], "status": "running", "monitoring": "skipped",
              "benchmarks": nested_rows}
    if bench.get("label"):
        result["label"] = bench["label"]
    collected = False
    collect_failed = False
    for nested in bench["benchmarks"]:
        profile_env = None
        bracketed = nested["tool"] == point["benchmark"]
        # A nyann Job runs its whole sweep as one process, so no hook inside
        # it can open the session; the runner opens it around the Job.
        runner_bracket = bracketed and nested["tool"] == "nyann"
        if bracketed and not runner_bracket:
            profile_env = {"LIVE_VLLM_PROFILE_ROLE": role,
                           "LIVE_VLLM_PROFILE_PREFIX": prefix_base}
            if "sample" in point:
                profile_env["LIVE_VLLM_PROFILE_SAMPLE"] = point["sample"]
            if "max_iterations" in point:
                profile_env["LIVE_VLLM_PROFILE_MAX_ITERATIONS"] = str(point["max_iterations"])
            if "delay_iterations" in point:
                profile_env["LIVE_VLLM_PROFILE_DELAY_ITERATIONS"] = str(point["delay_iterations"])
            if "delay_seconds" in point:
                profile_env["LIVE_VLLM_PROFILE_DELAY_SECONDS"] = str(point["delay_seconds"])
        if bracketed:
            clear_profile_traces(config, overlay, role,
                                 bench["profiler_config"]["torch_profiler_dir"])
        collector = (LiveTraceCollector(config, overlay, bench, base, prefixes, role,
                                        session_dir=runner_bracket)
                     if bracketed else None)
        session = (driver_profile_session(config, overlay, bench, prefixes[0])
                   if runner_bracket else nullcontext())
        try:
            if collector is not None:
                collector.start()
            with session:
                row = submit_one_benchmark(config, overlay, nested, campaign_dir, baseline, commit,
                                           source_commit, f"{base}-{nested['tool']}",
                                           router_deployments=router_deployments, profile_env=profile_env)
        except Exception as exc:
            nested_rows.append({"tool": nested["tool"], "status": "failed", "error": str(exc)})
            result["status"] = "failed"
            result["error"] = f"nested {nested['tool']} benchmark failed: {exc}"
            if isinstance(exc, CleanupError):
                result["cleanup_error"] = str(exc)
            if isinstance(exc, DeploymentChangedError):
                result["deployment_changed"] = True
            break
        finally:
            if collector is not None:
                collector.stop()
        nested_rows.append(row)
        if not bracketed:
            continue
        try:
            result["traces"] = collect_profile_traces(config, overlay, bench, campaign_dir, base, prefixes, role,
                                                      session_dir=runner_bracket)
            collected = True
        except Exception as exc:
            collect_failed = True
            result["status"] = "failed"
            result["error"] = f"trace collection failed: {exc}"
            result["traces_at_risk"] = {"pod_selector": overlay["pod_selector"],
                                        "trace_dir": bench["profiler_config"]["torch_profiler_dir"]}
            if isinstance(exc, CleanupError):
                result["cleanup_error"] = str(exc)
            break
    if not collected and not collect_failed:
        # The case teardown destroys the pod-local traces whether or not a
        # nested benchmark failed, so a failed sweep still gets one pass.
        try:
            result["traces"] = collect_profile_traces(config, overlay, bench, campaign_dir, base, prefixes, role,
                                                      session_dir=runner_bracket)
        except Exception as exc:
            result["status"] = "failed"
            failure = f"trace collection failed: {exc}"
            result["error"] = f"{result['error']}; {failure}" if result.get("error") else failure
            result["traces_at_risk"] = {"pod_selector": overlay["pod_selector"],
                                        "trace_dir": bench["profiler_config"]["torch_profiler_dir"]}
            if isinstance(exc, CleanupError):
                result["cleanup_error"] = str(exc)
    if result["status"] == "running":
        result["status"] = "completed"
    return result


def pod_rank_shape(pod: dict[str, Any]) -> tuple[int, int]:
    """(tensor parallel, local data parallel) size of the pod's vllm container.

    The profiling fork writes one trace file per worker rank per session, so
    their product is the trace count a complete per-pod capture must show.
    """
    name = pod["metadata"]["name"]
    env: dict[str, str] = {}
    launch = ""
    for container in pod.get("spec", {}).get("containers", []):
        launch = " ".join([*(container.get("command") or []), *(container.get("args") or [])])
        if container.get("name") == "vllm" or "vllm serve" in launch:
            env = {item["name"]: item.get("value") for item in container.get("env", [])}
            break
    else:
        raise RuntimeError(f"{name} has no vllm container to deduce the rank trace count from")
    # The LWS overlays export the sizes as env; the aggregate overlays state
    # them as serve flags, so fall back to the launch string.
    dp_text = env.get("DP_SIZE_LOCAL")
    if dp_text is None:
        matched = re.search(r"--data-parallel-size-local(?:\s+|=)(\d+)", launch)
        dp_text = matched.group(1) if matched else None
    tp_text = env.get("TP_SIZE")
    if tp_text is None:
        matched = re.search(r"--tensor-parallel-size(?:\s+|=)(\d+)", launch)
        tp_text = matched.group(1) if matched else None
    # An engine that states neither flag runs one rank of each.
    tp = 1 if tp_text in (None, "") else tp_text
    dp = 1 if dp_text in (None, "") else dp_text
    try:
        return int(tp), int(dp)
    except (TypeError, ValueError):
        raise RuntimeError(
            f"{name} declares neither numeric TP_SIZE/DP_SIZE_LOCAL env nor "
            f"--tensor-parallel-size/--data-parallel-size-local serve flags on "
            f"its vllm container (TP_SIZE={env.get('TP_SIZE')!r}, "
            f"DP_SIZE_LOCAL={env.get('DP_SIZE_LOCAL')!r}): cannot deduce the "
            f"rank trace count") from None


def engine_container(namespace: str, pod: str) -> str:
    """The container in a serving pod that runs vLLM.

    Overlays name it `vllm`; an operator that generates the workload may name
    it anything and wrap the serve command in a script, so the launch text
    decides when the name does not.
    """
    listing = json.loads(kube(namespace, "get", "pod", pod, "-o", "json").stdout)
    for container in listing.get("spec", {}).get("containers", []):
        launch = " ".join([*(container.get("command") or []), *(container.get("args") or [])])
        if container.get("name") == "vllm" or "vllm serve" in launch:
            return str(container.get("name"))
    raise RuntimeError(f"{pod} has no vllm container")


def pod_exec(namespace: str, pod: str, *command: str, stdin: Any = None) -> str:
    """Run one command in a serving pod's vllm container and return its stdout."""
    # kubectl exec forwards stdin only with -i; without it a piped upload
    # writes an empty file and still exits zero.
    argv = ["kubectl", "-n", namespace, "exec"]
    if stdin is not None:
        argv.append("-i")
    argv += [pod, "-c", engine_container(namespace, pod), "--", *command]
    ran = subprocess.run(argv, stdin=stdin, capture_output=True)
    if ran.returncode:
        raise RuntimeError(f"could not run {' '.join(command)} in {pod} ({ran.returncode}): "
                           f"{ran.stderr.decode(errors='replace').strip()}")
    return ran.stdout.decode(errors="replace")


def trace_retry_delay(attempt: int) -> float:
    return min(5 * 2 ** (attempt - 1), 60)


def upload_ktz(namespace: str, pod: str) -> str | None:
    """Stage the runner image's ktz into a serving pod; None means raw transfers.

    Every staging failure degrades to raw per-file transfers — compression is
    an optimization, not a correctness requirement.
    """
    if not KTZ_BINARY.is_file():
        print(f"ktz: {KTZ_BINARY} is not in the runner image — collecting raw traces", flush=True)
        return None
    try:
        arch = pod_exec(namespace, pod, "uname", "-m").strip()
        if arch not in ("x86_64", "amd64"):
            print(f"ktz: {pod} is {arch} — collecting raw traces", flush=True)
            return None
        size = KTZ_BINARY.stat().st_size
        remote = f"{KTZ_REMOTE_DIR}/ktz"
        for attempt in range(1, TRACE_FETCH_ATTEMPTS + 1):
            with KTZ_BINARY.open("rb") as binary:
                pod_exec(namespace, pod, "sh", "-c",
                         f"mkdir -p {KTZ_REMOTE_DIR} && cat > {remote} && chmod +x {remote}",
                         stdin=binary)
            if pod_exec(namespace, pod, "sh", "-c", f"wc -c < {remote}").strip() == str(size):
                return remote
            if attempt < TRACE_FETCH_ATTEMPTS:
                time.sleep(trace_retry_delay(attempt))
    except RuntimeError as exc:
        print(f"ktz: staging ktz in {pod} failed — collecting raw traces: {exc}", flush=True)
        return None
    print(f"ktz: could not stage ktz in {pod} — collecting raw traces", flush=True)
    return None


def fetch_pod_file(namespace: str, pod: str, remote: str, local: Path, size: int) -> None:
    """Stream one file out of a serving pod, retrying until the sizes match.

    The exec channel cuts mid-stream under load with a zero exit code, so the
    pod-side byte count is the only success signal kubectl offers.
    """
    for attempt in range(1, TRACE_FETCH_ATTEMPTS + 1):
        with local.open("wb") as stream:
            ran = subprocess.run(["kubectl", "-n", namespace, "exec", pod,
                                  "-c", engine_container(namespace, pod), "--",
                                  "cat", remote], stdout=stream, stderr=subprocess.PIPE)
        failure = (f"exit {ran.returncode}, got {local.stat().st_size} of {size} bytes"
                   + (f": {ran.stderr.decode(errors='replace').strip()}" if ran.stderr else ""))
        if ran.returncode == 0 and local.stat().st_size == size:
            return
        if attempt == TRACE_FETCH_ATTEMPTS:
            raise RuntimeError(f"could not fetch {remote} from {pod} after "
                               f"{TRACE_FETCH_ATTEMPTS} attempts ({failure})")
        time.sleep(trace_retry_delay(attempt))


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as content:
        for chunk in iter(lambda: content.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def fetch_pod_trace(namespace: str, pod: str, trace_dir: str, leaf: str, member: str,
                    raw_size: int, ktz: str | None, stored_root: Path) -> dict[str, Any]:
    """Move one trace-directory member from a serving pod onto the results PVC.

    Trace files become their pod-side .ktz when ktz is staged, moving the ~8x
    compression in front of the transfer; every other member (profiler
    summaries) transfers raw. The manifest entry describes the stored bytes:
    ``size`` and ``sha256`` are of the stored file, ``raw_size`` of the
    pod-side original.
    """
    remote = f"{trace_dir}/{member}"
    if ktz and member.endswith(TRACE_SUFFIXES):
        remote_ktz = f"{KTZ_REMOTE_DIR}/{member}.ktz"
        try:
            pod_exec(namespace, pod, ktz, "c", remote, remote_ktz)
            ktz_size = int(pod_exec(namespace, pod, "sh", "-c", f"wc -c < {remote_ktz}").strip())
        except (RuntimeError, ValueError) as exc:
            print(f"ktz: compressing {member} in {pod} failed — transferring it raw: {exc}", flush=True)
        else:
            stored = stored_root / f"{member}.ktz"
            fetch_pod_file(namespace, pod, remote_ktz, stored, ktz_size)
            return {"path": f"{leaf}/{member}", "stored": f"{stored_root.name}/{member}.ktz",
                    "size": ktz_size, "raw_size": raw_size, "sha256": file_sha256(stored)}
    stored = stored_root / member
    fetch_pod_file(namespace, pod, remote, stored, raw_size)
    return {"path": f"{leaf}/{member}", "stored": f"{stored_root.name}/{member}",
            "size": raw_size, "raw_size": raw_size, "sha256": file_sha256(stored)}


def serving_pods_alive(namespace: str, selector: str) -> bool:
    """Whether any serving pod matching the selector is still Running.

    An unreadable listing counts as alive: the caller is deciding whether to
    destroy pod-local data, and an API hiccup must not make that decision.
    """
    try:
        listing = json.loads(kube(namespace, "get", "pods", "-l", selector, "-o", "json").stdout)
    except (RuntimeError, json.JSONDecodeError):
        return True
    return any(pod.get("status", {}).get("phase") == "Running"
               for pod in listing.get("items", [])
               if not pod["metadata"].get("deletionTimestamp"))


class LiveTraceCollector:
    """Durability backstop streaming a profiled sweep's traces to the PVC.

    Serving pods hold their traces pod-locally until the post-sweep
    collection moves them (GPU nodes mount the results PVC read-only), so a
    pod recreated mid-sweep takes its capture with it. While the profiled
    benchmark runs, every trace file whose pod-side size repeats across two
    polls is fetched raw into the run's profiling-agentx root under a
    partial manifest. The post-sweep collection stays the authority: it
    re-fetches, enforces rank counts, and overwrites this manifest. This
    collector never fails the benchmark; its own errors degrade one poll.
    """

    def __init__(self, config: dict[str, Any], overlay: dict[str, Any], entry: dict[str, Any],
                 run_id: str, prefixes: list[str], role: str, session_dir: bool = False) -> None:
        self._namespace = config["namespace"]
        selector = overlay["pod_selector"]
        if role != "aggregate":
            selector += f",llm-d.ai/role={role}"
        self._selector = selector
        self._trace_dir = entry["profiler_config"]["torch_profiler_dir"]
        self._leaf = Path(self._trace_dir).name
        self._root = Path(PROFILE_ARTIFACT_ROOT) / run_id
        self._run_id = run_id
        self._prefixes = [""] if session_dir else prefixes
        self._session_dir = session_dir
        self._role = role
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._sizes: dict[str, int] = {}

    def start(self) -> None:
        self._thread = threading.Thread(target=self._collect, name="live-trace-collector",
                                        daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=LIVE_TRACE_POLL_SECONDS)

    def _collect(self) -> None:
        manifest: dict[str, Any] = {"run_id": self._run_id, "prefixes": self._prefixes,
                                    "role": self._role, "trace_dir": self._trace_dir,
                                    "session_dir": self._session_dir,
                                    "partial": True, "pods": []}
        while not self._stop.wait(LIVE_TRACE_POLL_SECONDS):
            try:
                self._poll(manifest)
            except Exception as exc:
                print(f"live trace collection degraded one poll ({exc})", flush=True)

    def _poll(self, manifest: dict[str, Any]) -> None:
        listing = json.loads(kube(self._namespace, "get", "pods", "-l", self._selector,
                                  "-o", "json").stdout)
        pods = sorted((pod for pod in listing.get("items", [])
                       if not pod["metadata"].get("deletionTimestamp")),
                      key=lambda pod: pod["metadata"]["name"])
        changed = False
        for pod in pods:
            name = pod["metadata"]["name"]
            try:
                for prefix in self._prefixes:
                    listed = pod_exec(self._namespace, name, "sh", "-c",
                                      f"cd {self._trace_dir} || exit 1; for file in {prefix}*; do "
                                      f"[ -f \"$file\" ] && printf '%s %s\\n' \"$(wc -c < \"$file\")\" \"$file\"; done; "
                                      f"exit 0")
                    for size_text, _, member in (line.partition(" ") for line in listed.splitlines()):
                        if not size_text.isdigit() or not member:
                            continue
                        row = self._fetch_settled(name, member, int(size_text))
                        if row is None:
                            continue
                        self._record(manifest, name, row)
                        changed = True
            except Exception as exc:
                # One unreachable pod (a restart mid-sweep) must not starve
                # the capture streaming off the pods that still run.
                print(f"live trace collection skipped {name} this poll ({exc})", flush=True)
        if changed:
            self._root.mkdir(parents=True, exist_ok=True)
            tmp = self._root / "manifest.json.tmp"
            tmp.write_text(json.dumps(manifest, indent=2) + "\n")
            tmp.replace(self._root / "manifest.json")

    def _fetch_settled(self, pod: str, member: str, size: int) -> dict[str, Any] | None:
        """Fetch one member once its size repeats across polls; None skips it.

        A repeated size means the writer finished; a stored copy smaller than
        the pod-side file is a fetch taken mid-write, so later growth
        re-fetches it.
        """
        key = f"{pod}/{member}"
        previous = self._sizes.get(key)
        self._sizes[key] = size
        if previous is None or previous != size or self._stop.is_set():
            return None
        stored = self._root / pod / member
        if stored.is_file() and stored.stat().st_size >= size:
            return None
        stored.parent.mkdir(parents=True, exist_ok=True)
        return fetch_pod_trace(self._namespace, pod, self._trace_dir, self._leaf,
                               member, size, None, self._root / pod)

    def _record(self, manifest: dict[str, Any], pod: str, file_row: dict[str, Any]) -> None:
        for pod_row in manifest["pods"]:
            if pod_row["pod"] == pod:
                pod_row["files"][:] = [row for row in pod_row["files"] if row["path"] != file_row["path"]]
                pod_row["files"].append(file_row)
                break
        else:
            manifest["pods"].append({"pod": pod, "files": [file_row]})


def clear_profile_traces(config: dict[str, Any], overlay: dict[str, Any], role: str,
                         trace_dir: str) -> None:
    """Empty the pod-local trace dir so an entry collects only its own session.

    A serving Pod keeps one trace dir across the campaign's benchmarks, and
    the session-dir collector demands exactly one session's ranks; a second
    entry in the same dir would otherwise see the first entry's traces.
    """
    namespace = config["namespace"]
    selector = overlay["pod_selector"]
    if role != "aggregate":
        selector += f",llm-d.ai/role={role}"
    listing = json.loads(kube(namespace, "get", "pods", "-l", selector, "-o", "json").stdout)
    for pod in listing.get("items", []):
        if pod["metadata"].get("deletionTimestamp"):
            continue
        name = pod["metadata"]["name"]
        pod_exec(namespace, name, "sh", "-c", f"rm -rf {trace_dir} && mkdir -p {trace_dir}")


def collect_profile_traces(config: dict[str, Any], overlay: dict[str, Any], entry: dict[str, Any],
                           campaign_dir: Path, run_id: str, prefixes: list[str], role: str,
                           session_dir: bool = False) -> dict[str, Any]:
    """Move one role's traces off every serving pod onto the results PVC.

    Traces are pod-local (GPU nodes mount the results PVC read-only), so they
    are streamed before the case teardown removes the pods, one file at a
    time with per-file retries and size verification — the exec channel cuts
    mid-stream under load, and a cut must cost one file retry, not the run.
    Trace files cross the channel as their pod-side .ktz when ktz staged.
    The manifest records every captured file, and a pod whose capture is
    short of the rank count its TP_SIZE x DP_SIZE_LOCAL spec declares fails
    the entry instead of silently recording a partially-profiled run.
    """
    namespace = config["namespace"]
    selector = overlay["pod_selector"]
    if role != "aggregate":
        selector += f",llm-d.ai/role={role}"
    listing = json.loads(kube(namespace, "get", "pods", "-l", selector, "-o", "json").stdout)
    pods = sorted((pod for pod in listing.get("items", [])
                   if not pod["metadata"].get("deletionTimestamp")),
                  key=lambda pod: pod["metadata"]["name"])
    if role == "aggregate":
        labeled = sorted(pod["metadata"]["name"] for pod in listing.get("items", [])
                         if pod["metadata"].get("labels", {}).get("llm-d.ai/role"))
        if labeled:
            raise RuntimeError(f"aggregate trace collection found role-labeled serving pods: {labeled}")
    if not pods:
        raise RuntimeError(f"no serving pods match {selector} for trace collection")
    trace_dir = entry["profiler_config"]["torch_profiler_dir"]
    leaf = Path(trace_dir).name
    root = Path(PROFILE_ARTIFACT_ROOT) / run_id
    root.mkdir(parents=True, exist_ok=True)
    manifest: dict[str, Any] = {"run_id": run_id, "prefixes": prefixes, "role": role,
                                "trace_dir": trace_dir, "pods": []}
    for pod in pods:
        name = pod["metadata"]["name"]
        tp, dp = pod_rank_shape(pod)
        # Trace exports finish on engine background threads with no completion
        # signal on the profile API, so wait until the directory stops growing
        # before streaming it: a fetch taken mid-export captures a truncated
        # file. The ceiling is an hour of continued growth, matching the stop's
        # read timeout in vllm_profile.py.
        settle = (
            f"for i in $(seq 1 360); do "
            f"[ -d {trace_dir} ] || break; "
            f"size=$(du -sb {trace_dir} 2>/dev/null | cut -f1); "
            f"[ -n \"$last\" ] && [ \"$size\" = \"$last\" ] && break; "
            f"last=$size; sleep 10; done"
        )
        settled = subprocess.run(
            ["kubectl", "-n", namespace, "exec", name,
             "-c", engine_container(namespace, name), "--",
             "sh", "-c", settle],
            capture_output=True)
        if settled.returncode:
            raise RuntimeError(f"could not settle {trace_dir} on {name} ({settled.returncode}): "
                               f"{settled.stderr.decode(errors='replace').strip()}")
        ktz = upload_ktz(namespace, name)
        stored_root = root / name
        stored_root.mkdir(parents=True, exist_ok=True)
        files: list[dict[str, Any]] = []
        for prefix in ([""] if session_dir else prefixes):
            # One "size name" line per matching file, straight from the pod:
            # the pod-side byte count is both the transfer's verification
            # target and the manifest's raw size.
            listed = pod_exec(namespace, name, "sh", "-c",
                              f"cd {trace_dir} || exit 1; for file in {prefix}*; do "
                              f"[ -f \"$file\" ] && printf '%s %s\\n' \"$(wc -c < \"$file\")\" \"$file\"; done; "
                              f"exit 0")
            captured = [fetch_pod_trace(namespace, name, trace_dir, leaf, member, int(size_text),
                                        ktz, stored_root)
                        for size_text, _, member in (line.partition(" ") for line in listed.splitlines())
                        if size_text.isdigit() and member]
            files.extend(captured)
            # The fork names each trace {session_prefix}_dp..._rank..., so the
            # underscore anchor keeps a longer prefix's files (c4-r2 under c4)
            # out of this session's count; the profiler_out.txt summary each
            # rank also writes under that prefix is not a trace, so only the
            # chrome-trace extensions count. A session-scoped directory holds
            # one session's files and the engine names them itself.
            matching = [file["path"] for file in captured
                        if Path(file["path"]).name.endswith(TRACE_SUFFIXES)
                        and (session_dir or Path(file["path"]).name.startswith(f"{prefix}_"))]
            if len(matching) != tp * dp:
                scope = (f"the session directory {trace_dir}" if session_dir
                         else f"the session prefix {prefix}")
                raise RuntimeError(
                    f"{name} captured {len(matching)} of the {tp * dp} rank traces carrying {scope} "
                    f"(TP_SIZE {tp} x DP_SIZE_LOCAL {dp}): {matching}")
        manifest["pods"].append({"pod": name, "files": files})
        if ktz:
            try:
                pod_exec(namespace, name, "rm", "-rf", KTZ_REMOTE_DIR)
            except RuntimeError as exc:
                print(f"ktz: could not reclaim {KTZ_REMOTE_DIR} on {name}: {exc}", flush=True)
    manifest_path = root / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n")
    shutil.copyfile(manifest_path, campaign_dir / f"vllm-profile-{role}{profile_suffix(entry)}-manifest.json")
    return {"files": sum(len(pod["files"]) for pod in manifest["pods"]),
            "bytes": sum(file["size"] for pod in manifest["pods"] for file in pod["files"])}


def pod_image_digests(pods: dict[str, Any]) -> dict[str, dict[str, str]]:
    """Per-Pod container image digests from a `kubectl get pods -o json` snapshot."""
    digests: dict[str, dict[str, str]] = {}
    for pod in pods.get("items", []):
        status = pod.get("status", {})
        images = {entry["name"]: entry["imageID"]
                  for entry in [*status.get("containerStatuses", []),
                                *status.get("initContainerStatuses", [])]
                  if entry.get("imageID")}
        if images:
            digests[pod["metadata"]["name"]] = images
    return digests


def node_hardware(nodes: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Accelerator facts per node, from GPU Feature Discovery labels and allocatable capacity."""
    hardware: dict[str, dict[str, Any]] = {}
    for node in nodes.get("items", []):
        labels = node.get("metadata", {}).get("labels") or {}
        allocatable = node.get("status", {}).get("allocatable") or {}
        facts: dict[str, Any] = {}
        if labels.get("nvidia.com/gpu.product"):
            facts["gpu_product"] = labels["nvidia.com/gpu.product"]
        if labels.get("nvidia.com/gpu.memory"):
            facts["gpu_memory"] = labels["nvidia.com/gpu.memory"]
        if allocatable.get("nvidia.com/gpu"):
            facts["gpus"] = int(allocatable["nvidia.com/gpu"])
        if facts:
            hardware[node["metadata"]["name"]] = facts
    return hardware


def serving_hardware(node_names: list[str], snapshot: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Accelerator facts per serving node from the submit-time snapshot, marking nodes it lacks."""
    return {name: snapshot.get(name, {"gpu_product": None, "gpu_memory": None, "gpus": None,
                                      "missing_from_snapshot": True})
            for name in node_names}


def write_provenance(destination: Path, provenance: dict[str, Any]) -> None:
    tmp = destination / "provenance.json.tmp"
    tmp.write_text(json.dumps(provenance, indent=2) + "\n")
    tmp.replace(destination / "provenance.json")


def finalize_provenance(destination: Path, status: str) -> None:
    """Stamp the final status on the provenance record written at run start."""
    provenance = json.loads((destination / "provenance.json").read_text())
    provenance["status"] = status
    provenance["finished_at"] = datetime.now(timezone.utc).isoformat()
    write_provenance(destination, provenance)


def lm_eval_score(metrics: dict[str, Any], metric: str) -> tuple[Any, str]:
    """A fixed CSV column's value: the strict-match filter when present, else the first sorted one."""
    filters = sorted(key.split(",", 1)[1] for key in metrics if key.split(",", 1)[0] == metric)
    if not filters:
        return "", ""
    preferred = "strict-match" if "strict-match" in filters else filters[0]
    entry = metrics[f"{metric},{preferred}"]
    return entry.get("avg", ""), entry.get("unit", "")


def write_summary(destination: Path, summary: dict[str, Any]) -> None:
    tmp = destination / "summary.json.tmp"
    tmp.write_text(json.dumps(summary, indent=2) + "\n")
    tmp.replace(destination / "summary.json")
    dimensions = sorted({key for record in summary["overlays"] for key in record.get("dimensions", {})})
    fields = ["build", "overlay", *dimensions, "tool", "sample", "concurrency", "status", "monitoring",
              "successful_requests", "error_requests",
              "requests_per_s", "requests_unit", "output_tokens_per_s", "output_tokens_unit",
              "ttft_p90", "ttft_unit", "itl_p90", "itl_unit", "tpot_p90", "tpot_unit",
              "e2e_p90", "e2e_unit",
              "task", "samples", "exact_match", "exact_match_unit", "acc", "acc_unit",
              "acc_norm", "acc_norm_unit", "metrics_json",
              "report", "artifacts", "trace_files", "trace_bytes", "error", "failure_kind",
              "llm_d_commit", "vllm_commits", "deepep_commit", "vllm_image"]
    rows = []
    for record in summary["overlays"]:
        build_inputs = record.get("vllm_build_inputs")
        steps = build_inputs.get("steps", []) if build_inputs else []
        vllm_commits = (
            ", ".join(f"{step['action']} {step['ref']}@{step['commit']}" for step in steps)
            if steps else "N/A (using configured image; no source commit)" if build_inputs else
            "unknown (build not resolved)"
        )
        deepep_commit = build_inputs.get("deepep", {}).get("commit", "") if build_inputs else ""
        for bench in record.get("benchmarks") or [{"tool": "", "status": record["status"], "error": record.get("error", "")}]:
            if bench.get("profiled"):
                continue
            for measurement in bench.get("measurements") or [{}]:
                # One lm-eval measurement spans every task it evaluated; each
                # task gets its own row so no metric is unreachable from the CSV.
                task_entries = measurement.get("tasks") or {"": None}
                for task, entry in task_entries.items():
                    source = entry or measurement
                    metrics = entry["metrics"] if entry else measurement.get("metrics", {})
                    exact_match, exact_match_unit = lm_eval_score(metrics, "exact_match")
                    acc, acc_unit = lm_eval_score(metrics, "acc")
                    acc_norm, acc_norm_unit = lm_eval_score(metrics, "acc_norm")
                    successful = source.get("successful_requests", "")
                    row = {"build": record.get("build", ""), "overlay": record.get("overlay", record["name"]),
                           "tool": bench["tool"], "sample": measurement.get("sample", ""),
                           "concurrency": measurement.get("concurrency", ""), "status": bench["status"],
                           "monitoring": bench.get("monitoring", ""),
                           "successful_requests": successful if isinstance(successful, int) else "",
                           "error_requests": source.get("error_requests", ""),
                           "requests_per_s": metrics.get("request_throughput", {}).get("avg", ""),
                           "requests_unit": metrics.get("request_throughput", {}).get("unit", ""),
                           "output_tokens_per_s": metrics.get("output_token_throughput", {}).get("avg", ""),
                           "output_tokens_unit": metrics.get("output_token_throughput", {}).get("unit", ""),
                           "ttft_p90": metrics.get("time_to_first_token", {}).get("p90", ""),
                           "ttft_unit": metrics.get("time_to_first_token", {}).get("unit", ""),
                           "itl_p90": metrics.get("inter_token_latency", {}).get("p90", ""),
                           "itl_unit": metrics.get("inter_token_latency", {}).get("unit", ""),
                           "tpot_p90": metrics.get("time_per_output_token", {}).get("p90", ""),
                           "tpot_unit": metrics.get("time_per_output_token", {}).get("unit", ""),
                           "e2e_p90": metrics.get("request_latency", {}).get("p90", ""),
                           "e2e_unit": metrics.get("request_latency", {}).get("unit", ""),
                           "task": task,
                           "samples": entry["effective_samples"]
                           if entry and isinstance(entry["effective_samples"], int) else "",
                           "exact_match": exact_match, "exact_match_unit": exact_match_unit,
                           "acc": acc, "acc_unit": acc_unit,
                           "acc_norm": acc_norm, "acc_norm_unit": acc_norm_unit,
                           "metrics_json": json.dumps(entry["metrics"], sort_keys=True) if entry else "",
                           "report": bench.get("report", ""),
                           "artifacts": bench.get("artifacts", ""),
                           "trace_files": bench.get("traces", {}).get("files", ""),
                           "trace_bytes": bench.get("traces", {}).get("bytes", ""),
                           "error": bench.get("error", ""),
                           "failure_kind": (record.get("failure") or {}).get("kind", ""),
                           "llm_d_commit": summary.get("source_commit", ""),
                           "vllm_commits": vllm_commits,
                           "deepep_commit": deepep_commit,
                           "vllm_image": record.get("vllm_image") or summary.get("vllm_image", "")}
                    row.update(record.get("dimensions", {}))
                    rows.append(row)
    with (destination / "comparison.csv").open("w", newline="") as output:
        writer = csv.DictWriter(output, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


def capture_nyann_stack(config: dict[str, Any], overlay: dict[str, Any], job_name: str,
                        folder: Path) -> None:
    """Persist the serving stack a Nyann sweep ran against.

    The AIPerf Job copies its stack documents into its own artifacts; the
    Nyann Job writes measurements only, so the runner keeps them instead.
    """
    (folder / "serving-pods.yaml").write_text(
        kube(config["namespace"], "get", "pods", "-l", overlay["pod_selector"], "-o", "yaml").stdout,
        encoding="utf-8")
    (folder / "nyann-job.yaml").write_text(
        kube(config["namespace"], "get", "job", job_name, "-o", "yaml").stdout, encoding="utf-8")
    llmd = call(["bash", str(ROOT / "live-aiperf/capture-llmd-resources.sh"),
                 config["namespace"], overlay["model_label"]], check=False)
    if llmd.returncode:
        print(f"nyann: llm-d resource snapshot failed: {llmd.stderr.strip() or llmd.stdout.strip()}",
              file=sys.stderr, flush=True)
    else:
        (folder / "llm-d-deployment.yaml").write_text(llmd.stdout, encoding="utf-8")


def nyann_chart_runs(destination: Path, summary: dict[str, Any], record: dict[str, Any],
                     bench: dict[str, Any], gpu_metadata: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """Shape Nyann measurements for the shared interactive chart renderer."""
    gpu_metadata = dict(gpu_metadata or {})
    overlay_dir = destination / record["name"]
    yamls: dict[str, str] = {}
    for name in ("serving-pods.yaml", "llm-d-deployment.yaml", "nyann-job.yaml"):
        captured = overlay_dir / name
        if captured.is_file():
            content = captured.read_text(encoding="utf-8")
            if content.strip():
                yamls[name] = content
    if not yamls and (overlay_dir / "manifest.yaml").is_file():
        # Sweeps that predate the runner-side captures still have the applied
        # overlay manifest, which names the same serving stack.
        yamls["manifest.yaml"] = (overlay_dir / "manifest.yaml").read_text(encoding="utf-8")
    pod_snapshot = destination / record["name"] / "serving-pods.json"
    if pod_snapshot.is_file():
        counts = AIPERF_REPORT.pod_json_gpu_counts(json.loads(pod_snapshot.read_text()))
        if counts["total_gpus"] > 0:
            gpu_metadata.update({
                "prefill_gpu_count": counts["prefill_gpus"],
                "decode_gpu_count": counts["decode_gpus"],
                "total_gpu_count": counts["total_gpus"],
            })
    build = record.get("vllm_build_inputs", {})
    steps = build.get("steps", [])
    label = case_label(record, summary)
    repeats = Counter(item["concurrency"] for item in bench["measurements"])
    seen: Counter[int] = Counter()
    runs = []
    for measurement in bench["measurements"]:
        concurrency = measurement["concurrency"]
        seen[concurrency] += 1
        directory = destination / record["name"] / "nyann" / measurement["sample"]
        dashboard = directory / "dashboard.html"
        runs.append({
            "directory": directory,
            "profile": measurement["metrics"],
            "metadata": {
                "run_id": f"{bench.get('run_id', summary['id'] + '-' + record['name'] + '-nyann')}-c{concurrency}",
                "concurrency": concurrency,
                "repeat_count": repeats[concurrency], "repeat_index": seen[concurrency],
                "campaign_label": f"{label} / Nyann",
                "case": record["name"],
                "benchmark_tool": "nyann", "model_label": summary["id"],
                "source_kind": "llm-d", "source_ref": summary.get("source_ref", "unknown"),
                "source_commit": summary.get("source_commit", ""),
                "vllm_image": record.get("vllm_image") or summary.get("vllm_image", ""),
                "vllm_build_steps": steps, "deepep_build": build.get("deepep"),
                **gpu_metadata,
            },
            "yamls": yamls,
            "dashboard": dashboard.read_bytes() if dashboard.is_file() else None,
        })
    return runs


def write_final_report(destination: Path, summary: dict[str, Any]) -> None:
    """Pass campaign samples to the existing interactive report renderer."""
    runs = []
    for record in summary["overlays"]:
        build = record.get("vllm_build_inputs", {})
        steps = build.get("steps", [])
        label = case_label(record, summary)
        gpu_metadata = {}
        for bench in record.get("benchmarks", []):
            if bench.get("tool") != "aiperf" or bench.get("profiled") \
                    or (bench.get("status") != "completed" and not bench.get("measurements")):
                continue
            artifact = Path(bench["artifacts"])
            sweep_runs = 0
            for directory in sorted(artifact.iterdir()):
                data = AIPERF_REPORT.run_data(directory)
                if data is None:
                    continue
                data["metadata"].update({
                    "campaign_label": f"{label} / AIPerf",
                    "case": record["name"],
                    "benchmark_tool": "aiperf",
                    "vllm_image": record.get("vllm_image") or summary.get("vllm_image", ""),
                    "vllm_build_steps": steps,
                    "vllm_build_commit": record.get("vllm_build_commit", steps[0]["commit"] if steps else ""),
                    "deepep_build": build.get("deepep"),
                })
                gpu_metadata = {key: data["metadata"][key] for key in
                                ("prefill_gpu_count", "decode_gpu_count", "total_gpu_count")
                                if key in data["metadata"]}
                metadata_file = directory / "benchmark-metadata.json"
                metadata_file.write_text(json.dumps(data["metadata"], indent=2) + "\n")
                runs.append(data)
                sweep_runs += 1
            if sweep_runs:
                AIPERF_REPORT.write_index(artifact)
        for bench in record.get("benchmarks", []):
            if bench.get("tool") != "nyann" or not bench.get("measurements"):
                continue
            runs.extend(nyann_chart_runs(destination, summary, record, bench, gpu_metadata))
    write_summary(destination, summary)
    campaign_config = AIPERF_REPORT.read_json(destination / "campaign.json")
    if any(bench.get("tool") == "vllm-profile" for bench in campaign_config.get("benchmarks", [])):
        # The setup sections describe the sweeps that actually ran; the
        # persisted campaign.json keeps the recipe's vllm-profile entries.
        campaign_config = dict(campaign_config, benchmarks=effective_benchmarks(campaign_config))
    AIPERF_REPORT.write_index_from_runs(destination, runs, model_label=f"Campaign {summary['id']}",
                                        save_monitoring_overlay=False, compact_header=True,
                                        campaign=summary, logs_root=destination,
                                        tool_sections=campaign_tool_sections(
                                            campaign_config, destination, summary["overlays"], runs,
                                            lm_eval_source_results(summary["overlays"])))


def render_router(source_root: Path, config: dict[str, Any]) -> str:
    """Render the campaign-managed EPP router from the llm-d router chart.

    Helm templates the standalone router chart with the guide's values files,
    drops the chart's cluster-scoped leader-election RBAC (the campaign may
    only create namespaced resources; the default plugin set does not use the
    TokenReview/SubjectAccessReview permissions it grants), and pins every
    remaining resource into the campaign namespace.
    """
    router = config["router"]
    chart = router.get("chart", ROUTER_CHART)
    args = ["helm", "template", router_release(config["id"]), chart,
            "--namespace", config["namespace"]]
    # A digest-pinned chart ref is itself the selector; --version alongside it
    # is ambiguous, so it is only passed for tag-or-version references.
    if "@sha256:" not in chart:
        args += ["--version", router.get("version", ROUTER_CHART_VERSION)]
    for path in router["values"]:
        args += ["-f", str(source_root / path)]
    rendered = call(args, timeout=600).stdout
    documents = [item for item in yaml.safe_load_all(rendered) if item is not None]
    kept: list[dict[str, Any]] = []
    stripped: list[str] = []
    for item in documents:
        if not isinstance(item, dict) or not item.get("kind") or not isinstance(item.get("metadata"), dict):
            raise RuntimeError("router chart rendered a malformed resource")
        if item["kind"] in CLUSTER_SCOPED:
            stripped.append(f"{item['kind']}/{item['metadata'].get('name')}")
            continue
        item["metadata"].setdefault("namespace", config["namespace"])
        if item["kind"] == "InferencePool":
            spec = item.get("spec")
            if isinstance(spec, dict):
                # Older GAIE CRDs reject the chart's appProtocol under strict
                # decoding; HTTP pools do not need it.
                spec.pop("appProtocol", None)
        kept.append(item)
    if not kept:
        raise RuntimeError("router chart rendered no namespaced resources")
    if stripped:
        print(f"Router chart: dropped cluster-scoped {', '.join(stripped)}", flush=True)
    rendered = "\n---\n".join(yaml.safe_dump(item, sort_keys=False) for item in kept) + "\n"
    if config.get("excluded_nodes"):
        rendered = apply_node_exclusion(rendered, config["excluded_nodes"])
    return apply_campaign_ownership(rendered, config["id"])


def render_overlay(overlay_root: Path, overlay: dict[str, Any]) -> str:
    if "manifest_yaml" in overlay:
        return overlay["manifest_yaml"]
    path = (overlay_root / overlay["path"]).resolve(strict=True)
    if not path.is_relative_to(overlay_root) or not path.is_dir():
        raise ValueError(f"overlay {overlay['name']} escapes overlay_root or is not a directory")
    rendered = call(["kubectl", "kustomize", str(path)]).stdout
    if not rendered.strip():
        raise RuntimeError(f"overlay {overlay['name']} rendered no resources")
    return rendered


def prepare_matrix_builds(config: dict[str, Any], overlay_root: Path, destination: Path,
                          summary: dict[str, Any]) -> tuple[dict[str, dict[str, Any]], dict[str, str], bool, bool]:
    """Build every variant before starting any serving overlay."""
    base_manifests = {overlay["name"]: prepare_overlay_manifest(render_overlay(overlay_root, overlay), config, overlay)
                      for overlay in config["overlays"]}
    resolved = {}
    pins: dict[tuple[str, str], str] = {}
    prebuilt: dict[str, tuple[str, Path]] = {}
    failed = False
    stopped = False
    summary["builds"] = []
    for variant in config["builds"]:
        name = variant["name"]
        record: dict[str, Any] = {"name": name, "status": "running", "prebuilds": []}
        summary["builds"].append(record)
        folder = destination / "builds" / name
        folder.mkdir(parents=True)
        write_summary(destination, summary)
        cleanup_error = False
        try:
            build = resolve_build({**({"repo": config["build_repo"]} if "build_repo" in config else {}),
                                   "steps": variant.get("steps", []),
                                   **({"deepep": variant["deepep"]} if "deepep" in variant else {})}, pins)
            record["inputs"] = build
            resolved[name] = build
            for overlay in config["overlays"]:
                overlay_folder = folder / overlay["name"]
                overlay_folder.mkdir()
                rendered = inject_vllm_build_script(base_manifests[overlay["name"]], build,
                                                    config["results_pvc"], campaign_id=config["id"])
                validate_manifest(rendered, config["namespace"])
                manifest = overlay_folder / "manifest.yaml"
                manifest.write_text(rendered)
                existing = kube(config["namespace"], "get", "-f", str(manifest), "--ignore-not-found", "-o", "name").stdout.strip()
                if existing:
                    raise RuntimeError(f"prebuild would modify pre-existing resources: {existing}")
                if snapshot(config["namespace"], "llm-d.ai/inference-serving=true"):
                    raise RuntimeError("prebuild requires an empty serving namespace")
                needs_prebuild = build["mode"] == "source" or "deepep" in build
                identity = prebuild_identity(rendered) if needs_prebuild else None
                commit = None
                if needs_prebuild and identity and identity in prebuilt:
                    # Same wheel as an earlier overlay: the completed prebuild
                    # Job already warmed the shared cache, so reuse its result
                    # instead of scheduling another builder.
                    commit, shared_log = prebuilt[identity]
                    shutil.copyfile(shared_log, overlay_folder / "build.log")
                    print(f"Build {name} overlay {overlay['name']} reuses the wheel prebuilt for {shared_log.parent.name}", flush=True)
                elif needs_prebuild:
                    commit = vllm_prebuild(rendered, config, overlay, overlay_folder, identity=identity)
                    if identity and commit:
                        prebuilt[identity] = (commit, overlay_folder / "build.log")
                if needs_prebuild and not commit:
                    raise RuntimeError(f"overlay {overlay['name']} has no compatible vLLM build script")
                if commit:
                    prebuild = {"overlay": overlay["name"], "mode": build["mode"],
                                "log": str(overlay_folder / "build.log")}
                    if build["mode"] == "source":
                        prebuild["base_commit"] = commit
                    if identity:
                        prebuild["identity"] = identity
                    record["prebuilds"].append(prebuild)
                write_summary(destination, summary)
            record["status"] = "completed"
        except Exception as exc:
            record["status"] = "failed"
            record["error"] = str(exc)
            cleanup_error = isinstance(exc, CleanupError)
            resolved.pop(name, None)
            failed = True
        write_summary(destination, summary)
        if record["status"] == "failed" and (cleanup_error or not config["continue_on_failure"]):
            stopped = True
            break
    return resolved, base_manifests, failed, stopped


def write_mock_report(config: dict[str, Any], destination: Path, summary: dict[str, Any]) -> None:
    """Feed deterministic mock artifacts to the existing AIPerf report path."""
    summary["mode"] = "mock-test"
    for record in summary["overlays"]:
        if record["status"] != "validated":
            continue
        for bench in record["benchmarks"]:
            if bench["tool"] == "vllm-profile":
                role = bench["role"]
                suffix = f"-{bench['label']}" if bench.get("label") else ""
                run_id = f"{config['id']}-{record['name']}-vllm-profile-{role}{suffix}"
                artifact = destination / "mock-artifacts" / run_id
                artifact.mkdir(parents=True)
                # Two pods, one prefixed trace each: the shape collect_profile_traces records.
                manifest = {"run_id": run_id, "prefixes": bench["prefixes"], "role": role,
                            "trace_dir": PROFILE_TRACE_DIR,
                            "pods": [{"pod": f"mock-{role}-{index}",
                                      "files": [{"path": f"{PROFILE_TRACE_DIR.lstrip('/')}/mock-trace-{index}.gz",
                                                 "stored": f"mock-{role}-{index}/mock-trace-{index}.gz.ktz",
                                                 "size": 1024, "raw_size": 8192,
                                                 "sha256": f"mock{index}"}]}
                                     for index in (1, 2)]}
                (artifact / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
                shutil.copyfile(artifact / "manifest.json",
                                destination / record["name"] / f"vllm-profile-{role}{suffix}-manifest.json")
                bench.update({"status": "mocked", "artifacts": str(artifact), "monitoring": "skipped",
                              "traces": {"files": 2, "bytes": 2048}})
                continue
            concurrencies = bench.pop("concurrencies")
            role = bench.pop("profile_role", None)
            scope = f"-vllm-profile-{role}" if role else ""
            if bench["tool"] == "aiperf":
                run_id = f"{config['id']}-{record['name']}{scope}-aiperf"
                artifact = destination / "mock-artifacts" / run_id
                for concurrency, sample in zip(concurrencies, sample_names(concurrencies)):
                    folder = artifact / sample
                    folder.mkdir(parents=True)
                    (folder / "benchmark-metadata.json").write_text(json.dumps({
                        "run_id": f"{run_id}-{sample}", "concurrency": concurrency,
                        "source_kind": "llm-d", "source_ref": config["source"]["ref"],
                        "source_commit": summary["source_commit"], "model_label": overlay_model_label(config, record),
                        "topology": record.get("dimensions", {}).get("topology", "unknown"),
                        "total_gpu_count": 2, "prefill_gpu_count": 1, "decode_gpu_count": 1,
                        "mock_data": True,
                    }, indent=2) + "\n")
                    (folder / "profile_export_aiperf.json").write_text(json.dumps({
                        "request_throughput": {"avg": concurrency, "unit": "req/s"},
                        "output_token_throughput": {"avg": concurrency * 100, "unit": "tokens/s"},
                        "input_token_throughput": {"avg": concurrency * 200, "unit": "tokens/s"},
                        "e2e_output_token_throughput": {"avg": 100, "unit": "tokens/s"},
                        "time_to_first_token": {"p90": 100, "unit": "ms"},
                        "inter_token_latency": {"p90": 10, "unit": "ms"},
                        "total_usage_prompt_cache_read_tokens": {"avg": concurrency * 50000, "unit": "tokens"},
                        "total_usage_prompt_tokens": {"avg": concurrency * 100000, "unit": "tokens"},
                    }, indent=2) + "\n")
                if role:
                    bench.update({"status": "mocked", "artifacts": str(artifact),
                                  "profiled": True, "measurements": []})
                else:
                    bench.update({"status": "mocked", "artifacts": str(artifact),
                                  "measurements": aiperf_measurements(artifact, run_id, concurrencies)})
            elif bench["tool"] == "lm-eval":
                spec = bench
                run_id = f"{config['id']}-{record['name']}{scope}-lm-eval"
                artifact = destination / "mock-artifacts" / run_id
                for concurrency, sample in zip(concurrencies, sample_names(concurrencies)):
                    folder = artifact / sample
                    folder.mkdir(parents=True)
                    (folder / "benchmark-metadata.json").write_text(json.dumps({
                        "run_id": f"{run_id}-{sample}", "concurrency": concurrency,
                        "model_label": overlay_model_label(config, record), "model": "mock-model",
                        "source_kind": "llm-d", "source_ref": config["source"]["ref"],
                        "source_commit": summary["source_commit"], "total_gpu_count": 2,
                        "tasks": spec["tasks"], "num_fewshot": spec["num_fewshot"],
                        "max_gen_toks": spec["max_gen_toks"],
                        "timeout_seconds": spec["timeout_seconds"],
                        "start_time": 1767225600, "end_time": 1767229200,
                        "mock_data": True,
                    }, indent=2) + "\n")
                    results = {"results": {}, "n-samples": {},
                               "git_hash": "mock", "lm_eval_version": "0.4.13-mock"}
                    for task in spec["tasks"]:
                        results["results"][task] = {"alias": task,
                                                    "exact_match,strict-match": 0.75,
                                                    "exact_match_stderr,strict-match": 0.012,
                                                    "exact_match,flexible-extract": 0.78}
                        results["n-samples"][task] = {"effective": 1319, "crashed": 0}
                    # Nested like lm-eval's real sanitized-model-name directory.
                    (folder / "mock-model").mkdir()
                    (folder / "mock-model" / "results_mock.json").write_text(json.dumps(results, indent=2) + "\n")
                bench.update({"status": "mocked", "artifacts": str(artifact),
                              "measurements": lm_eval_measurements(artifact, run_id, concurrencies, spec["tasks"])})
            else:
                bench.update({"status": "mocked", "measurements": [
                    {"sample": f"stage-{index}", "concurrency": concurrency,
                     "metrics": {"request_throughput": {"avg": concurrency, "unit": "req/s"},
                                 "output_token_throughput": {"avg": concurrency * 100, "unit": "tokens/s"},
                                 "time_to_first_token": {"p90": 100, "unit": "ms"},
                                 "inter_token_latency": {"p90": 10, "unit": "ms"}}}
                    for index, concurrency in enumerate(concurrencies, 1)]})
    write_final_report(destination, summary)


def overlay_model_label(config: dict[str, Any], record: dict[str, Any]) -> str:
    return next(overlay["model_label"] for overlay in config["overlays"] if overlay["name"] == record["overlay"])


def test_local(config: dict[str, Any], destination: Path, source_dir: Path | None = None) -> int:
    """Render and validate every campaign case without contacting Kubernetes."""
    destination.mkdir(parents=True, exist_ok=False)
    (destination / "campaign.json").write_text(json.dumps(config, indent=2) + "\n")
    def save_plan() -> None:
        (destination / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")

    summary: dict[str, Any] = {
        "id": config["id"], "mode": "local-test", "status": "validating",
        "started_at": datetime.now(timezone.utc).isoformat(), "overlays": [], "builds": [],
        "vllm_image": config.get("vllm_image", ""),
    }
    temporary_source = source_dir is None
    try:
        if temporary_source:
            overlay_root, source_commit = fetch_source(config["source"])
        else:
            overlay_root = source_dir.resolve(strict=True)
            if not overlay_root.is_dir():
                raise ValueError("--source-dir must be an llm-d checkout directory")
            source_commit = call(["git", "-C", str(overlay_root), "rev-parse", "HEAD"], timeout=60).stdout.strip()
            if not re.fullmatch(r"[0-9a-f]{40}", source_commit):
                raise ValueError("--source-dir has no valid Git HEAD")
            summary["source_dir"] = str(overlay_root)
        summary["source_commit"] = source_commit
        (destination / "source-commit.txt").write_text(source_commit + "\n")
        router_manifest = render_router(overlay_root, config) if "router" in config else ""
        pins: dict[tuple[str, str], str] = {}
        resolved: dict[str, dict[str, Any]] = {}
        if "builds" in config:
            for variant in config["builds"]:
                record: dict[str, Any] = {"name": variant["name"], "status": "validated"}
                summary["builds"].append(record)
                try:
                    recipe = {"steps": variant.get("steps", [])}
                    if "build_repo" in config:
                        recipe["repo"] = config["build_repo"]
                    if "deepep" in variant:
                        recipe["deepep"] = variant["deepep"]
                    build = resolve_build(recipe, pins)
                    record["inputs"] = build
                    resolved[variant["name"]] = build
                except Exception as exc:
                    record["status"] = "failed"
                    record["error"] = str(exc)
        for variant, overlay, name in iter_cases(config):
            record = make_case_record(variant, overlay, name, "validated")
            summary["overlays"].append(record)
            if variant and "image" not in variant and variant["name"] not in resolved:
                record["status"] = "skipped"
                record["error"] = "build branch resolution failed"
                continue
            folder = destination / name
            folder.mkdir()
            try:
                if config["deployment"] == "external":
                    record["external_deployment"] = config["base_url"]
                else:
                    if variant and "image" not in variant:
                        build = resolved[variant["name"]]
                    elif "build" in overlay:
                        build = resolve_build(overlay["build"], pins)
                    else:
                        build = {"mode": "nightly", "steps": []}
                    record["vllm_build_inputs"] = build
                    rendered = render_overlay(overlay_root, overlay)
                    rendered = prepare_overlay_manifest(rendered, config, overlay,
                                                        variant.get("image") if variant else None)
                    if router_manifest:
                        rendered = router_manifest + "\n---\n" + rendered
                    rendered = inject_vllm_build_script(rendered, build, config["results_pvc"], campaign_id=config["id"])
                    validate_manifest(rendered, config["namespace"])
                    (folder / "manifest.yaml").write_text(rendered)
                    record["manifest_sha256"] = hashlib.sha256(rendered.encode()).hexdigest()
                    if build["mode"] == "source" or "deepep" in build:
                        commit = vllm_prebuild(rendered, config, overlay, folder, preview_only=True,
                                               identity=prebuild_identity(rendered))
                        if not commit:
                            raise ValueError("overlay has no compatible vLLM prebuild script")
                        record["prebuild_job"] = str(folder / "prebuild-job.yaml")
                for bench in config["benchmarks"]:
                    if bench["tool"] == "vllm-profile":
                        record["benchmarks"].append({"tool": "vllm-profile", "status": "planned",
                                                     "role": bench["role"], "point": dict(bench["point"]),
                                                     "prefixes": session_prefixes(config["id"], record["name"], bench)})
                        for nested in bench["benchmarks"]:
                            planned = {"tool": nested["tool"], "status": "planned",
                                       "concurrencies": nested["concurrencies"],
                                       "profile_role": bench["role"]}
                            for key in ("tasks", "num_fewshot", "max_gen_toks", "timeout_seconds"):
                                if key in nested:
                                    planned[key] = nested[key]
                            record["benchmarks"].append(planned)
                    else:
                        planned = {"tool": bench["tool"], "status": "planned",
                                   "concurrencies": bench["concurrencies"]}
                        for key in ("tasks", "num_fewshot", "max_gen_toks", "timeout_seconds"):
                            if key in bench:
                                planned[key] = bench[key]
                        record["benchmarks"].append(planned)
            except Exception as exc:
                record["status"] = "failed"
                record["error"] = str(exc)
        summary["status"] = "failed" if any(item["status"] == "failed" for item in
                                             [*summary["builds"], *summary["overlays"]]) else "validated"
        summary["finished_at"] = datetime.now(timezone.utc).isoformat()
        if summary["status"] == "validated" and any(bench["tool"] in {"aiperf", "lm-eval"}
                                                    for bench in effective_benchmarks(config)):
            write_mock_report(config, destination, summary)
        else:
            save_plan()
        print(f"Local campaign test {summary['status']}; artifacts: {destination}", flush=True)
        return 0 if summary["status"] == "validated" else 1
    except Exception as exc:
        summary["status"] = "failed"
        summary["error"] = str(exc)
        summary["finished_at"] = datetime.now(timezone.utc).isoformat()
        save_plan()
        print(f"Local campaign test failed: {exc}; artifacts: {destination}", file=sys.stderr)
        return 1
    finally:
        if temporary_source and "overlay_root" in locals():
            shutil.rmtree(overlay_root)


def fail_campaign(destination: Path, summary: dict[str, Any], error: str) -> None:
    """Mark the campaign summary failed and persist it."""
    summary["status"] = "failed"
    summary["error"] = error
    summary["finished_at"] = datetime.now(timezone.utc).isoformat()
    write_summary(destination, summary)
    finalize_provenance(destination, "failed")


def run(config: dict[str, Any], results_root: Path = Path("/workload")) -> int:
    """Run one campaign to completion in the cluster; stop cleanly on SIGTERM.

    The campaign Job's argv-style command makes Python the container's PID 1,
    and Linux ignores SIGTERM delivered to PID 1 with the default disposition
    — installing this handler is what makes ``campaign-stop`` work at all.
    Deleting the campaign Job sends SIGTERM; the handler unwinds through the
    per-case teardown, and the ConfigMap (the Job's code bundle) is removed on
    every exit path so same-ID resubmits never collide.
    """
    destination = results_root / "campaigns" / config["id"]
    previous = signal.getsignal(signal.SIGTERM)

    def request_stop(signum: int, frame: Any) -> None:
        # Disarm before raising: a second SIGTERM during cleanup must not
        # abort the teardown this stop initiated.
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        raise CampaignStopped()

    signal.signal(signal.SIGTERM, request_stop)
    try:
        return _run_campaign(config, results_root)
    except CampaignStopped:
        return cancel_stopped_campaign(config, destination)
    finally:
        signal.signal(signal.SIGTERM, previous)
        kube(config["namespace"], "delete", "configmap", f"campaign-{config['id']}",
             "--ignore-not-found", check=False)


def _run_campaign(config: dict[str, Any], results_root: Path = Path("/workload")) -> int:
    destination = results_root / "campaigns" / config["id"]
    destination.mkdir(parents=True, exist_ok=False)
    (destination / "campaign.json").write_text(json.dumps(config, indent=2) + "\n")
    summary: dict[str, Any] = {"id": config["id"], "status": "running", "started_at": datetime.now(timezone.utc).isoformat(),
                               "source_ref": config["source"]["ref"], "vllm_image": config.get("vllm_image", ""),
                               "planned_deployments": len(config["overlays"]) * len(sweep_variants(config)),
                               "provenance": "provenance.json", "overlays": []}
    write_summary(destination, summary)
    provenance = {"campaign_id": config["id"],
                  "principal": os.environ.get("CAMPAIGN_PRINCIPAL") or "unattributed",
                  "source_bundle_sha256": hashlib.sha256(campaign_source_bundle()).hexdigest(),
                  "started_at": summary["started_at"]}
    write_provenance(destination, provenance)
    try:
        overlay_root, source_commit = fetch_source(config["source"])
    except Exception as exc:
        fail_campaign(destination, summary, f"llm-d source checkout failed: {exc}")
        raise
    overlay_root = overlay_root.resolve(strict=True)
    summary["source_commit"] = source_commit
    (destination / "source-commit.txt").write_text(source_commit + "\n")
    write_summary(destination, summary)
    router_manifest = ""
    router_deployments: list[str] = []
    if "router" in config:
        try:
            router_manifest = render_router(overlay_root, config)
        except Exception as exc:
            fail_campaign(destination, summary, f"router chart render failed: {exc}")
            print(f"campaign: {summary['error']}", file=sys.stderr, flush=True)
            shutil.rmtree(overlay_root)
            return 1
        router_deployments = router_deployment_names(router_manifest)
        (destination / "router-manifest.yaml").write_text(router_manifest)
    if profile_entries(config):
        # Checked before any GPU time is spent: trace collection execs tar on
        # the serving pods, and a missing grant would fail every case after
        # its benchmark already ran.
        allowed = kube(config["namespace"], "auth", "can-i", "create", "pods/exec").stdout.strip()
        if allowed != "yes":
            fail_campaign(destination, summary,
                          f"vllm-profile entries need create pods/exec in namespace "
                          f"{config['namespace']}: campaign-prepare must apply the "
                          f"benchmark-campaign-profiling Role, and the submitting identity "
                          f"must already hold pods/exec to grant it")
            print(f"campaign: {summary['error']}", file=sys.stderr, flush=True)
            shutil.rmtree(overlay_root)
            return 1
    failed = False
    resolved_builds: dict[str, dict[str, Any]] = {}
    prebuilt_overlays: dict[str, tuple[str, Path]] = {}
    matrix_builds: dict[str, dict[str, Any]] = {}
    base_manifests: dict[str, str] = {}
    stopped = False
    if "builds" in config:
        try:
            matrix_builds, base_manifests, failed, stopped = prepare_matrix_builds(
                config, overlay_root, destination, summary)
        except Exception as exc:
            fail_campaign(destination, summary, f"build preparation failed: {exc}")
            print(f"campaign: {summary['error']}", file=sys.stderr, flush=True)
            shutil.rmtree(overlay_root)
            return 1
        build_status = {record["name"]: record for record in summary["builds"]}
        for variant in config["builds"]:
            name = variant["name"]
            if name not in build_status:
                build_status[name] = {"name": name, "status": "skipped", "error": "earlier build failed"}
                summary["builds"].append(build_status[name])
            if stopped or name not in matrix_builds:
                reason = ("build preparation stopped after a failure" if stopped and name in matrix_builds
                          else build_status[name].get("error", "build was not prepared"))
                for overlay in config["overlays"]:
                    skipped = make_case_record(variant, overlay, f"{name}-{overlay['name']}", "skipped")
                    skipped["error"] = reason
                    summary["overlays"].append(skipped)
        write_summary(destination, summary)
    if "builds" in config:
        cases = ([(variant, overlay) for variant in config["builds"] if variant["name"] in matrix_builds
                  for overlay in config["overlays"]] if not stopped else [])
    else:
        cases = [(variant, overlay) for variant in sweep_variants(config) for overlay in config["overlays"]]
    external = config["deployment"] == "external"
    deploy_only = not config["benchmarks"]
    try:
        for variant, base_overlay in cases:
            overlay = dict(base_overlay)
            if variant:
                overlay["name"] = f"{variant['name']}-{base_overlay['name']}"
            name = overlay["name"]
            if external:
                print(f"Overlay {name}: benchmarking the external deployment at {config['base_url']}", flush=True)
            else:
                print(f"Deploying overlay {name}", flush=True)
            record = make_case_record(variant, base_overlay, name, "running")
            if external:
                record["external_deployment"] = config["base_url"]
            record["started_at"] = datetime.now(timezone.utc).isoformat()
            summary["overlays"].append(record)
            write_summary(destination, summary)
            folder = destination / name
            folder.mkdir()
            manifest = folder / "manifest.yaml"
            serving_manifest = folder / "serving-manifest.yaml"
            applied = False
            mirror: ServingMirror | None = None
            try:
                if not external:
                    if variant and "image" not in variant:
                        rendered = base_manifests[base_overlay["name"]]
                    else:
                        rendered = prepare_overlay_manifest(render_overlay(overlay_root, overlay), config, overlay,
                                                            variant.get("image") if variant else None)
                    if router_manifest:
                        rendered = router_manifest + "\n---\n" + rendered
                    build = matrix_builds.get(variant["name"]) if variant else None
                    if build:
                        record["vllm_build_inputs"] = build
                    elif "build" in overlay:
                        key = json.dumps(overlay["build"], sort_keys=True)
                        if key not in resolved_builds:
                            resolved_builds[key] = resolve_build(overlay["build"])
                        build = resolved_builds[key]
                        record["vllm_build_inputs"] = build
                    build = build or {"mode": "nightly", "steps": []}
                    rendered = inject_vllm_build_script(rendered, build, config["results_pvc"], campaign_id=config["id"])
                    validate_manifest(rendered, config["namespace"])
                    manifest.write_text(rendered)
                    serving_manifest.write_text(
                        exclude_manifest_objects(rendered, router_manifest) if router_manifest else rendered)
                    record["manifest_sha256"] = hashlib.sha256(rendered.encode()).hexdigest()
                    verify_parallel_isolation(config, rendered)
                    existing = kube(config["namespace"], "get", "-f", str(serving_manifest),
                                    "--ignore-not-found", "-o", "name").stdout.strip()
                    if existing:
                        raise RuntimeError(f"overlay {name} would modify pre-existing resources: {existing}")
                    applied = True  # prebuild or apply may partially succeed; clean up the saved manifest
                    if not variant and (build["mode"] == "source" or "deepep" in build):
                        identity = prebuild_identity(rendered)
                        if identity and identity in prebuilt_overlays:
                            # The shared cache is already warm for this wheel; the
                            # serving Pods install it without another builder Job.
                            prebuild_commit, shared_log = prebuilt_overlays[identity]
                            shutil.copyfile(shared_log, folder / "build.log")
                            print(f"Overlay {name} reuses the wheel prebuilt for {shared_log.parent.name}", flush=True)
                        else:
                            prebuild_commit = vllm_prebuild(rendered, config, overlay, folder, identity=identity)
                            if identity and prebuild_commit:
                                prebuilt_overlays[identity] = (prebuild_commit, folder / "build.log")
                        if prebuild_commit:
                            if build["mode"] == "source":
                                record["prebuild_commit"] = prebuild_commit
                            else:
                                record["deepep_prebuilt"] = True
                            print(f"Overlay {name} build cache prepared", flush=True)
                    kube_apply(config["namespace"], manifest)
                    mirror = ServingMirror(config, overlay, folder, manifest_object_names(rendered))
                    mirror.start()
                baseline = wait_ready(config, overlay)
                print(f"Overlay {name} ready: {len(baseline)} serving Pods", flush=True)
                if router_manifest:
                    wait_router_ready(config, router_manifest)
                if config.get("require_monitoring"):
                    check_scrape_targets(config, baseline)
                    print(f"Overlay {name}: Prometheus scrapes all {len(baseline)} serving Pods", flush=True)
                commit = build_commit(config["namespace"], build_configmap_names(config["id"])[1])
                record["serving_pods"] = baseline
                if external:
                    # The namespace's build marker is the only provenance for a
                    # deployment this campaign did not build itself.
                    if commit:
                        record["vllm_build_commit"] = commit
                elif commit and build["mode"] == "source":
                    record["vllm_build_commit"] = commit
                pods_listing = kube(config["namespace"], "get", "pods", "-l", overlay["pod_selector"], "-o", "json").stdout
                (folder / "serving-pods.json").write_text(pods_listing)
                serving_pods = json.loads(pods_listing)
                record["serving_image_digests"] = pod_image_digests(serving_pods)
                node_names = sorted({pod.get("spec", {}).get("nodeName") for pod in serving_pods.get("items", [])} - {None})
                # Nodes are cluster-scoped and a tenant runner cannot read
                # them; submit snapshotted their hardware into the config.
                record["serving_hardware"] = serving_hardware(node_names, config.get("node_hardware") or {})
                (folder / "serving-nodes.json").write_text(
                    json.dumps(record["serving_hardware"], indent=2) + "\n")
                for bench in config["benchmarks"]:
                    try:
                        result = submit_benchmark(config, overlay, bench, folder, baseline, commit,
                                                  source_commit, router_deployments=router_deployments)
                    except Exception as exc:
                        result = {"tool": bench["tool"], "status": "failed", "error": str(exc)}
                        if isinstance(exc, CleanupError):
                            record["cleanup_error"] = str(exc)
                        if isinstance(exc, DeploymentChangedError):
                            result["deployment_changed"] = True
                        failed = True
                    nested_rows = result.pop("benchmarks", None)
                    if nested_rows:
                        record["benchmarks"].extend(nested_rows)
                    record["benchmarks"].append(result)
                    # The cross-case stop at the loop's end reads the record,
                    # while a nested profile benchmark reports its cleanup
                    # error on its row.
                    if result.get("cleanup_error") and "cleanup_error" not in record:
                        record["cleanup_error"] = result["cleanup_error"]
                    write_summary(destination, summary)
                    if result["status"] != "completed":
                        failed = True
                        # A failed row is contained: the case's later
                        # benchmarks measure the same deployment and their
                        # rows stand on their own. Deployment drift or a
                        # child Job that could not be deleted breaks what
                        # every later benchmark would measure or submit
                        # behind, so only those stop the case.
                        if result.get("deployment_changed") or record.get("cleanup_error"):
                            break
                record["status"] = "completed" if all(item["status"] == "completed" for item in record["benchmarks"]) else "failed"
                if record["status"] == "failed" and mirror is not None:
                    # The benchmarks are done, so the mirror's evidence is
                    # complete and must not record the teardown that follows.
                    mirror.stop()
                    record_failure_classification(record, folder)
            except Exception as exc:
                record["status"] = "failed"
                record["error"] = str(exc)
                churn = exc.replacements if isinstance(exc, PodChurnError) else 0
                if isinstance(exc, PodChurnError):
                    record["pod_replacements"] = exc.replacements
                if mirror is not None:
                    mirror.stop()
                if applied or external:
                    # The containers' logs are the only evidence of why the case
                    # failed, and a managed case is torn down right after this.
                    capture_failure_diagnostics(config, overlay, folder)
                if applied:
                    record_failure_classification(record, folder, replacements=churn)
                print(f"campaign: overlay {name} failed: {exc}", file=sys.stderr, flush=True)
                failed = True
            finally:
                record["finished_at"] = datetime.now(timezone.utc).isoformat()
                if mirror is not None:
                    mirror.stop()
                if applied:
                    at_risk = next((bench["traces_at_risk"] for bench in record.get("benchmarks", [])
                                    if bench.get("traces_at_risk")), None)
                    if at_risk and serving_pods_alive(config["namespace"], at_risk["pod_selector"]):
                        # The pod-local traces are the only copy: collection
                        # failed and a serving pod is still running, so
                        # deleting the overlay would destroy them. The
                        # deployment stays until campaign-stop removes it.
                        record["status"] = "failed"
                        record["salvage_deployment"] = {"namespace": config["namespace"], **at_risk}
                        print(f"Keeping overlay {name}: trace collection failed and its pods "
                              f"hold the only copy of the traces", flush=True)
                    elif deploy_only and record["status"] == "completed":
                        # The deployment is this campaign's deliverable and
                        # stays for external campaigns to benchmark.
                        record["deployment_kept"] = True
                        print(f"Keeping overlay {name} deployed", flush=True)
                    else:
                        print(f"Removing overlay {name}", flush=True)
                        deletion = kube(config["namespace"], "delete", "-f", str(serving_manifest),
                                        "--ignore-not-found",
                                        "--wait=true", f"--timeout={config['cleanup_timeout_seconds']}s", check=False)
                        if deletion.returncode:
                            record["status"] = "failed"
                            record["cleanup_error"] = deletion.stderr.strip()
                            failed = True
                        else:
                            try:
                                wait_gone(config, overlay["pod_selector"])
                            except Exception as exc:
                                record["status"] = "failed"
                                record["cleanup_error"] = str(exc)
                                failed = True
                write_summary(destination, summary)
            # The serving GPUs are released; the dashboards are exported from
            # the persisted windows, Pod names, and Job logs.
            export_case_monitoring(config, record, destination)
            if config.get("require_monitoring") and record["status"] == "completed" and any(
                    bench.get("monitoring") == "failed" for bench in record.get("benchmarks", [])):
                # Fail-closed campaigns treat a missing dashboard as a failed
                # benchmark, matching the export-before-teardown behavior.
                record["status"] = "failed"
                record["error"] = "; ".join(bench["monitoring_error"] for bench in record["benchmarks"]
                                            if bench.get("monitoring") == "failed")
                failed = True
            write_summary(destination, summary)
            if record.get("cleanup_error") or (record["status"] == "failed" and not config["continue_on_failure"]):
                break
    finally:
        shutil.rmtree(overlay_root)
    router_cleanup_error = remove_router_release(config, destination, summary)
    if router_cleanup_error:
        failed = True
        summary["router_cleanup_error"] = router_cleanup_error
    summary["status"] = "failed" if failed else "completed"
    summary["finished_at"] = datetime.now(timezone.utc).isoformat()
    try:
        write_final_report(destination, summary)
    except Exception as exc:
        summary["status"] = "failed"
        summary["report_error"] = str(exc)
        write_summary(destination, summary)
        failed = True
    finalize_provenance(destination, summary["status"])
    print(f"Campaign {config['id']} {summary['status']}; artifacts: {destination}", flush=True)
    return 1 if failed else 0


def artifacts_pod(namespace: str, name: str, pvc: str, *, restart_policy: str,
                  labels: dict[str, str] | None = None,
                  active_deadline_seconds: int | None = None,
                  memory_limit: str = "256Mi", cpu_limit: str = "500m",
                  run_as_user: int | None = None) -> dict[str, Any]:
    """One helper Pod mounting the results PVC at /workload."""
    metadata: dict[str, Any] = {"name": name, "namespace": namespace}
    if labels:
        metadata["labels"] = labels
    container: dict[str, Any] = {"name": "artifacts",
            # docker.io rate-limits the cluster's egress; quay serves this one
            # anonymously with the same busybox applets (tar, find, sh).
            "image": "quay.io/prometheus/busybox:glibc", "command": ["sleep", "86400"],
            "resources": {"requests": {"cpu": "50m", "memory": "64Mi"},
                          "limits": {"cpu": cpu_limit, "memory": memory_limit}},
            "volumeMounts": [{"name": "results", "mountPath": "/workload"}]}
    if run_as_user is not None:
        container["securityContext"] = {"runAsUser": run_as_user}
    spec: dict[str, Any] = {"restartPolicy": restart_policy, "containers": [container],
            "volumes": [{"name": "results", "persistentVolumeClaim": {"claimName": pvc}}]}
    if active_deadline_seconds is not None:
        spec["activeDeadlineSeconds"] = active_deadline_seconds
    return {"apiVersion": "v1", "kind": "Pod", "metadata": metadata, "spec": spec}


def start_helper_pod(config: dict[str, Any], pod: dict[str, Any]) -> None:
    """Create one artifacts helper Pod and wait for it to become Ready.

    A Pod that never becomes ready is reported with its last events, so the
    failure is diagnosable without running a second command.
    """
    namespace = config["namespace"]
    pod_name = pod["metadata"]["name"]
    print(f"Starting artifact helper Pod {pod_name} "
          "(the first start can take minutes on a cold node)", flush=True)
    # Client-side validation downloads the whole openapi schema from the API
    # server — the fetch a degraded connection loses first — and the manifest
    # is generated locally, so validation adds nothing here.
    created = kube(namespace, "create", "-f", "-", "--validate=false", check=False,
                   input_text=json.dumps(pod), timeout=WATCH_KUBECTL_SECONDS)
    # The Pod name is generated per session, so an AlreadyExists can only be
    # this session's own earlier create whose response was lost mid-blip.
    if created.returncode and "(AlreadyExists)" not in created.stderr:
        raise RuntimeError(created.stderr.strip())
    try:
        kube(namespace, "wait", "--for=condition=Ready", f"pod/{pod_name}",
             "--timeout=600s", timeout=660)
    except Exception as exc:
        detail = ""
        try:
            described = kube(namespace, "describe", "pod", pod_name, check=False,
                             timeout=WATCH_KUBECTL_SECONDS)
            if not described.returncode and described.stdout.strip():
                detail = "\nlast pod events:\n" + "\n".join(described.stdout.splitlines()[-12:])
        except (OSError, subprocess.TimeoutExpired):
            pass
        raise RuntimeError(f"artifact helper Pod {pod_name} never became ready: {exc}"
                           + detail) from exc


@contextmanager
def helper_pod(config: dict[str, Any], pod: dict[str, Any]) -> Iterator[str]:
    """Create an artifacts helper Pod, wait for Ready, and always delete it."""
    namespace = config["namespace"]
    pod_name = pod["metadata"]["name"]
    try:
        start_helper_pod(config, pod)
        yield pod_name
    finally:
        deleted = kube(namespace, "delete", "pod", pod_name, "--ignore-not-found", "--wait=true",
                       f"--timeout={config['cleanup_timeout_seconds']}s", check=False)
        if deleted.returncode:
            raise CleanupError(f"could not remove artifact Pod {pod_name}: {deleted.stderr.strip()}")


# Label carried by the ephemeral Pods that watch/download spin up against the
# results PVC; campaign-stop sweeps them so a stopped campaign leaves nothing.
DOWNLOAD_POD_LABEL = "app.kubernetes.io/name=benchmark-campaign-download"
# Caps a helper Pod whose watch died without unwinding (closed terminal, SIGINT
# racing the delete in close()); a live watch replaces the Pod on its next
# refresh, so the cap only ever reclaims orphans.
HELPER_POD_DEADLINE_SECONDS = 12 * 3600


class HelperPodSession:
    """A Pod that can serve artifact transfers for the watch loop.

    ``ensure()`` prefers the campaign's own Running runner Pod: it already
    mounts the results PVC and carries the transfer toolset, so the first
    refresh costs no Pod create or readiness wait. It falls back to an
    ephemeral helper Pod (node churn, the stop sweep, a finished campaign)
    and never deletes a borrowed runner Pod. A live name costs no round trip:
    the tick's exec proves it still serves; ``close()`` deletes a helper Pod
    best-effort: a watch exit code reflects the campaign, not Pod cleanup,
    and the campaign-stop sweep is the backstop.
    """

    def __init__(self, config: dict[str, Any], memory_limit: str = "256Mi",
                 cpu_limit: str = "500m") -> None:
        self.config = config
        self.memory_limit = memory_limit
        self.cpu_limit = cpu_limit
        self.pod_name: str | None = None
        self.borrowed = False

    def _runner_pod(self) -> str | None:
        found = kube(self.config["namespace"], "get", "pods",
                     "-l", f"job-name=campaign-{self.config['id']}",
                     "--field-selector", "status.phase=Running",
                     "-o", "name", check=False, timeout=WATCH_KUBECTL_SECONDS)
        if found.returncode or not found.stdout.strip():
            return None
        return found.stdout.split()[0].removeprefix("pod/")

    def ensure(self) -> str:
        if self.pod_name is not None:
            # A live name costs no round trip: the tick's exec proves it still
            # serves, and forget_if_gone() re-resolves after a failed tick.
            return self.pod_name
        borrowed = self._runner_pod()
        if borrowed is not None:
            self.pod_name, self.borrowed = borrowed, True
            return borrowed
        self.pod_name = "campaign-download-" + secrets.token_hex(8)
        try:
            start_helper_pod(self.config,
                             download_pod(self.config, self.pod_name, self.memory_limit,
                                          self.cpu_limit))
        except RuntimeError as exc:
            if not any(marker in str(exc) for marker in NON_RETRYABLE_KUBECTL):
                # Connectivity, not the Pod: keep the name so the next tick
                # can adopt the Pod the lost call may have created.
                raise
            self.close()
            raise
        return self.pod_name

    def forget_if_gone(self) -> None:
        """Drop a cached Pod that can no longer serve, after a failed tick.

        Only a failed tick asks this, so the lookup costs nothing on the happy
        path. A missing Pod is forgotten outright; a Pod whose container exited
        is deleted first, since only a replacement can serve again. A lookup
        that raises keeps the name, since the Pod may still be alive.
        """
        if self.pod_name is None:
            return
        try:
            phase = kube(self.config["namespace"], "get", "pod", self.pod_name,
                         "--ignore-not-found", "-o", "jsonpath={.status.phase}",
                         check=False, timeout=WATCH_KUBECTL_SECONDS)
        except (OSError, subprocess.TimeoutExpired):
            return
        current = phase.stdout.strip()
        if current in ("Succeeded", "Failed"):
            self.close()
        elif not current:
            self.pod_name, self.borrowed = None, False

    def close(self) -> None:
        if self.pod_name is None:
            return
        pod_name, self.pod_name = self.pod_name, None
        if self.borrowed:
            self.borrowed = False
            return
        deleted = kube(self.config["namespace"], "delete", "pod", pod_name,
                       "--ignore-not-found", "--wait=true",
                       f"--timeout={self.config['cleanup_timeout_seconds']}s", check=False)
        if deleted.returncode:
            print(f"Warning: could not remove artifact Pod {pod_name}; campaign-stop "
                  "will sweep it", file=sys.stderr, flush=True)


def download_pod(config: dict[str, Any], name: str, memory_limit: str = "256Mi",
                 cpu_limit: str = "500m") -> dict[str, Any]:
    """Ephemeral PVC-mounted Pod used by watch/download; labeled for stop sweeps."""
    pod = artifacts_pod(config["namespace"], name, config["results_pvc"], restart_policy="Never",
                        labels={"app.kubernetes.io/name": "benchmark-campaign-download",
                                CAMPAIGN_ID_LABEL: config["id"]},
                        active_deadline_seconds=HELPER_POD_DEADLINE_SECONDS,
                        memory_limit=memory_limit, cpu_limit=cpu_limit,
                        run_as_user=config.get("job_run_as_user"))
    if config.get("excluded_nodes"):
        exclusion_affinity(pod["spec"], config["excluded_nodes"])
    return pod


def display_path(path: Path) -> str:
    """Format a path for terminal output: cwd-relative when it stays inside it."""
    try:
        return str(path.relative_to(Path.cwd()))
    except ValueError:
        return str(path)


def campaign_run_ids(config: dict[str, Any]) -> set[str]:
    ids = set()
    for variant in sweep_variants(config):
        for overlay in config["overlays"]:
            name = f"{variant['name']}-{overlay['name']}" if variant else overlay["name"]
            for bench in config["benchmarks"]:
                if bench["tool"] == "vllm-profile":
                    ids.update(f"{profile_run_id(config['id'], name, bench)}-{nested['tool']}"
                               for nested in bench["benchmarks"])
                else:
                    ids.add(f"{config['id']}-{name}-{bench['tool']}")
    return ids


def tool_run_ids(config: dict[str, Any], name: str, tool: str) -> list[str]:
    """A case's run IDs for one tool, vllm-profile entries expanded per role."""
    ids: list[str] = []
    for bench in config["benchmarks"]:
        if bench["tool"] == "vllm-profile":
            if any(nested["tool"] == tool for nested in bench["benchmarks"]):
                ids.append(f"{profile_run_id(config['id'], name, bench)}-{tool}")
        elif bench["tool"] == tool:
            ids.append(f"{config['id']}-{name}-{tool}")
    return ids


def delete_campaign_benchmark_jobs(config: dict[str, Any]) -> None:
    """Delete only benchmark Jobs carrying an exact run ID in this campaign."""
    namespace = config["namespace"]
    jobs = json.loads(kube(namespace, "get", "jobs", "-o", "json").stdout)["items"]
    run_ids = campaign_run_ids(config)
    for job in jobs:
        if job["metadata"].get("annotations", {}).get("benchmark.llm-d.ai/run-id") in run_ids:
            if job_terminal(job):
                continue
            name = job["metadata"]["name"]
            kube(namespace, "delete", "job", name, "--ignore-not-found", "--cascade=foreground",
                 "--wait=true", f"--timeout={config['cleanup_timeout_seconds']}s")


def mark_campaign_cancelled(campaign_dir: Path, cleanup_error: str | None = None) -> dict[str, Any] | None:
    """Mark a still-running campaign cancelled; None when it already finished."""
    summary_path = campaign_dir / "summary.json"
    if not summary_path.is_file():
        return None
    summary = json.loads(summary_path.read_text())
    if summary.get("status") != "running":
        return None
    for record in summary.get("overlays", []):
        if record.get("status") == "running":
            record["status"] = "cancelled"
        for bench in record.get("benchmarks", []):
            if bench.get("status") == "running":
                bench["status"] = "cancelled"
    summary["status"] = "cancelled"
    summary["finished_at"] = datetime.now(timezone.utc).isoformat()
    if cleanup_error:
        summary["cleanup_error"] = cleanup_error
    write_summary(campaign_dir, summary)
    finalize_provenance(campaign_dir, "cancelled")
    return summary


def cancel_stopped_campaign(config: dict[str, Any], campaign_dir: Path) -> int:
    """Finish unwinding a SIGTERM-stopped campaign and report it as cancelled.

    Reached only from ``run``'s stop handler, after the per-case teardown and
    the checkout cleanup have already unwound. The still-running guard lives
    in ``mark_campaign_cancelled`` so a campaign that completed between the
    signal and this point keeps its real final status.
    """
    cleanup_error = None
    try:
        delete_campaign_benchmark_jobs(config)
    except Exception as exc:
        cleanup_error = str(exc)
    saved = json.loads((campaign_dir / "summary.json").read_text()) \
        if (campaign_dir / "summary.json").is_file() else {}
    cleanup_error = cleanup_error or remove_router_release(config, campaign_dir, saved)
    summary = mark_campaign_cancelled(campaign_dir, cleanup_error)
    if summary is not None:
        try:
            write_final_report(campaign_dir, summary)
        except Exception as exc:
            summary["status"] = "failed"
            summary["report_error"] = str(exc)
            write_summary(campaign_dir, summary)
    print(f"Campaign {config['id']} cancelled", flush=True)
    return 130


def assert_saved_config(campaign_dir: Path, config: dict[str, Any]) -> dict[str, Any]:
    """Load a saved campaign configuration, allowing monitoring-only differences."""
    ignored = {"monitoring", "require_monitoring"}
    saved = json.loads((campaign_dir / "campaign.json").read_text())
    if {key: value for key, value in saved.items() if key not in ignored} != \
            {key: value for key, value in config.items() if key not in ignored}:
        raise ValueError(f"{campaign_dir} does not match this campaign configuration")
    return saved


def stop_cluster(config: dict[str, Any]) -> None:
    """Stop a running cluster campaign: SIGTERM the runner, then reconcile.

    Deleting the campaign Job sends SIGTERM to the runner Pod; its handler
    tears down the serving overlay, cancels children, marks the PVC summary
    cancelled, and deletes its own ConfigMap. Everything after the delete is
    reconciliation for the cases where that unwind never ran or was SIGKILLed
    past its grace period.
    """
    namespace, campaign_id = config["namespace"], config["id"]
    job_name = f"campaign-{campaign_id}"
    print(f"Stopping campaign {campaign_id}", flush=True)
    # Pods present before the stop are the only leftover candidates: the
    # overlay's label selector cannot tell this campaign's pods from the
    # identical overlay the NEXT campaign deploys as soon as the queue slot
    # frees, so pods created after this point are never its leftovers.
    # An external campaign never deployed the serving Pods, and a deploy-only
    # campaign keeps its deployment as the deliverable, so neither reconciles
    # serving Pods here; a deploy-only campaign stopped mid-run is torn down
    # by its runner's own unwind.
    initial: set[str] = set()
    if config["deployment"] != "external" and config["benchmarks"]:
        for overlay in config["overlays"]:
            initial.update(snapshot(namespace, overlay["pod_selector"]))
    # A Job that is already gone cannot still be unwinding; skip its wait.
    runner_present = bool(kube(namespace, "get", "job", job_name, "--ignore-not-found",
                               "-o", "name", check=False,
                               timeout=WATCH_KUBECTL_SECONDS).stdout.strip())
    # --wait outlives the Pod's SIGTERM-to-SIGKILL window (grace period is
    # cleanup_timeout + 60); deleting a still-suspended Job is instant.
    unwind_seconds = config["cleanup_timeout_seconds"] + 180
    print(f"Deleting the runner Job; waiting up to {unwind_seconds}s for it to unwind", flush=True)
    kube(namespace, "delete", "job", job_name, "--ignore-not-found", "--wait=true",
         f"--timeout={unwind_seconds}s", timeout=unwind_seconds + 60)
    job_error = None
    try:
        delete_campaign_benchmark_jobs(config)
    except Exception as exc:
        job_error = str(exc)
    kube(namespace, "delete", "configmap", job_name, "--ignore-not-found", check=False,
         timeout=WATCH_KUBECTL_SECONDS)
    # A laptop that was watching through a download Pod just retries; a
    # stopped campaign must not leave helper Pods behind.
    download_selector = f"{DOWNLOAD_POD_LABEL},{CAMPAIGN_ID_LABEL}={campaign_id}"
    kube(namespace, "delete", "pods", "-l", download_selector, "--ignore-not-found",
         "--wait=true", f"--timeout={config['cleanup_timeout_seconds']}s",
         timeout=config["cleanup_timeout_seconds"] + 60)
    # The runner removes its router release on every exit path it controls;
    # this sweep is the reconciliation for a runner SIGKILLed past its
    # teardown, and covers every kind the chart renders so the release goes
    # whole. A deploy-only campaign's router is part of the deployment it
    # keeps as its deliverable, and an external campaign never deployed one.
    if config["deployment"] != "external" and config["benchmarks"]:
        kube(namespace, "delete",
             "deployments,services,configmaps,serviceaccounts,roles,rolebindings,"
             "inferencepools.inference.networking.k8s.io",
             "-l", f"{CAMPAIGN_ID_LABEL}={campaign_id}",
             "--ignore-not-found", "--wait=true",
             f"--timeout={config['cleanup_timeout_seconds']}s",
             timeout=config["cleanup_timeout_seconds"] + 60)
    # The Job object disappears before the runner Pod finishes unwinding, and
    # Kueue can admit the next campaign the moment it does. Only pods that
    # existed before the stop count, and only once the runner's whole
    # SIGTERM-to-exit window has clearly passed without them terminating.
    leftovers: list[str] = []
    if initial:
        deadline = (time.monotonic() + config["cleanup_timeout_seconds"] + 120
                    if runner_present else 0.0)
        while True:
            remaining = set()
            for overlay in config["overlays"]:
                remaining.update(snapshot(namespace, overlay["pod_selector"]))
            leftovers = sorted(initial & remaining)
            if not leftovers or time.monotonic() >= deadline:
                break
            print(f"{len(leftovers)} of {len(initial)} serving Pods still terminating", flush=True)
            time.sleep(15)
    names = ", ".join(entry.split(":", 1)[0] for entry in leftovers)
    cleanup_error = job_error or (f"Serving Pods remain: {names}" if leftovers else None)
    if cleanup_error:
        raise CleanupError(f"Campaign {campaign_id} was stopped but cleanup needs attention: {cleanup_error}")
    print(f"Campaign {campaign_id} stopped; results remain on {config['results_pvc']}", flush=True)


def stern_commands(config: dict[str, Any]) -> list[list[str]]:
    """Build one stern invocation per log source of a running campaign.

    stern matches either a pod-name query or a single label selector per
    invocation, so the runner Pod, the benchmark Pods, each distinct
    serving-Pod selector, and the router each get their own process whose
    output interleaves in one terminal, every line prefixed with its Pod. The
    runner Pod is matched through its job-name label: long campaign IDs
    truncate Pod names below the 63-character limit while the label keeps the
    full Job name. Benchmark Pods and vLLM prebuild Jobs are matched through
    the campaign label they are stamped with: their Job names embed hashes or
    submission timestamps, so matching by name prefix would also tail
    unrelated live benchmarks and other campaigns' builds in the shared
    namespace. Only Running Pods match, so finished Jobs from earlier
    campaigns in the namespace do not dump their old logs on attach.
    """
    base = ["stern", "--namespace", config["namespace"], "--timestamps",
            "--field-selector", "status.phase=Running"]
    commands = [base + ["--selector", f"job-name=campaign-{config['id']}"],
                base + ["--selector", f"benchmark.llm-d.ai/campaign={config['id']}"]]
    for selector in sorted({overlay["pod_selector"] for overlay in config["overlays"]}):
        commands.append(base + ["--selector", selector])
    if "router" in config:
        commands.append(base + ["--selector",
                                f"llm-d-router-gateway={router_release(config['id'])}-epp"])
    return commands


def logs_cluster(config: dict[str, Any]) -> int:
    """Tail every log a running campaign produces: the runner Job, the serving
    Pods of every overlay, the benchmark Jobs it submits, the vLLM prebuild
    Jobs it compiles wheels in, and the router when the campaign manages one.
    Ctrl-C detaches without touching the campaign.
    Returns 130 on Ctrl-C, otherwise the exit code of the first stern that
    stopped on its own (a tail never ends by itself, so that is a failure)."""
    if shutil.which("stern") is None:
        print("campaign logs need stern on this laptop: brew install stern", file=sys.stderr)
        return 1
    job = kube(config["namespace"], "get", "job", f"campaign-{config['id']}",
               "--ignore-not-found", "-o", "name", check=False, timeout=WATCH_KUBECTL_SECONDS)
    if job.returncode == 0 and not job.stdout.strip():
        print(f"campaign: no runner Job campaign-{config['id']} in {config['namespace']}; "
              "nothing to tail", file=sys.stderr)
        return 1
    running = kube(config["namespace"], "get", "pods", "-l", f"job-name=campaign-{config['id']}",
                   "--field-selector", "status.phase=Running", "-o", "name", check=False,
                   timeout=WATCH_KUBECTL_SECONDS)
    if running.returncode == 0 and not running.stdout.strip():
        print("No Running runner Pod yet; the campaign may still be queued — "
              "logs will appear here when it starts", flush=True)
    processes = [subprocess.Popen(args) for args in stern_commands(config)]
    try:
        while all(process.poll() is None for process in processes):
            time.sleep(1)
        code = next(process.returncode for process in processes if process.returncode is not None)
    except KeyboardInterrupt:
        code = 130
    finally:
        # One source's stern exiting must not leave the command hanging on
        # the survivors; SIGINT already reached every process on Ctrl-C.
        for process in processes:
            if process.poll() is None:
                process.terminate()
            process.wait()
    return code


# The files a completed AIPerf sample directory carries on the results PVC;
# the first two are required for the report, the rest are optional captures.
# The fingerprint pass and copy_aiperf_sample must agree on these.
AIPERF_SAMPLE_FILES = ("profile_export_aiperf.json", "benchmark-metadata.json",
                       "profile_export_console.txt", "profile_export_aiperf.csv",
                       "serving-pods.yaml", "aiperf-job.yaml", "llm-d-deployment.yaml",
                       "dashboard.html")
# Stable per-record files inside the campaign tree on the PVC. The job logs
# are written when the bench completes; failure-diagnostics.json only exists
# for overlays that failed while deployed; the serving mirror's events,
# churn, and state files exist for every deployed case, while its logs/
# tree only comes down with the full campaign download. vllm-profile entries
# add their own scoped names per nested run, derived from the config in
# record_file_names.
CAMPAIGN_RECORD_FILES = ("nyann-submit.log", "nyann-job.log", "aiperf-submit.log",
                         "lm-eval-submit.log", "lm-eval-job.log",
                         "serving-pods.json", "failure-diagnostics.json",
                         "events.jsonl", "churn.jsonl", "mirror-state.json")


def record_file_names(config: dict[str, Any]) -> list[str]:
    """Files the watcher may copy for each case, including active profiled runs."""
    names = list(CAMPAIGN_RECORD_FILES)
    for bench in config["benchmarks"]:
        if bench["tool"] == "vllm-profile":
            role = bench["role"]
            suffix = profile_suffix(bench)
            names.append(f"vllm-profile-{role}{suffix}-manifest.json")
            stems = [f"vllm-profile-{role}{suffix}-{nested['tool']}" for nested in bench["benchmarks"]]
        else:
            stems = [bench["tool"]]
        for stem in stems:
            names.extend((f"{stem}-submit.log", f"{stem}-job.log", f"{stem}-job-failure.txt"))
    return list(dict.fromkeys(names))
# Caches one run's locally exported AIPerf dashboards against the identity
# they were exported with (Job, Pods, dashboard, sample input digests).
MONITORING_MARKER = ".monitoring-state.json"


def copy_aiperf_sample(namespace: str, pod_name: str, profile: Path, destination: Path,
                       *, digests: dict[str, str] | None = None,
                       recorded: dict[str, str] | None = None) -> Path:
    """Copy report inputs without transferring potentially huge raw traces.

    With this tick's fingerprint ``digests`` and the watch state's
    ``recorded`` digests, a file whose remote content is unchanged since the
    last copy is skipped without a single exec. Files that do not exist on
    the PVC yet are left alone, so a locally generated dashboard.html is
    never clobbered; successful copies update ``recorded`` in place.
    """
    sample_name = profile.parent.name
    if profile.name != "profile_export_aiperf.json" or not re.fullmatch(r"c[1-9][0-9]*(?:-r[1-9][0-9]*)?", sample_name):
        raise ValueError(f"Invalid AIPerf profile path: {profile}")
    sample = destination / sample_name
    sample.mkdir(parents=True, exist_ok=True)
    for filename in AIPERF_SAMPLE_FILES:
        required = filename in {"profile_export_aiperf.json", "benchmark-metadata.json"}
        target = sample / filename
        if digests is not None:
            digest = digests.get(str(profile.parent / filename))
            if digest is None:
                continue
            if recorded is not None and recorded.get(filename) == digest and target.is_file():
                continue
        try:
            TRANSFER.download_file(namespace, pod_name, str(profile.parent / filename), target)
        except RuntimeError:
            if required:
                raise
        if recorded is not None and digests is not None:
            recorded[filename] = digests[str(profile.parent / filename)]
    return sample


def copy_nyann_request_files(config: dict[str, Any], pod_name: str, record: dict[str, Any],
                             campaign_dir: Path, *, stable: bool,
                             remote_digests: dict[str, str] | None = None,
                             recorded: dict[str, str] | None = None) -> list[Path]:
    """Bring Nyann request metrics to the local report, snapshotting active JSONL first.

    With this tick's fingerprint ``remote_digests`` and the watch state's
    ``recorded`` digests, a stable record whose request files are unchanged
    since the last tick skips the listing and downloads entirely; a completed
    copy records the current digests in place. A watch tick's fingerprint
    never carries Nyann request digests, so the live report reuses whatever
    the last download left behind.
    """
    namespace = config["namespace"]
    run_id = f"{config['id']}-{record['name']}-nyann"
    remote_root = Path("/workload/nyann-agentx") / run_id
    local_dir = campaign_dir / record["name"] / "nyann-requests"
    if remote_digests is not None:
        return sorted(path for path in local_dir.glob("requests_*.jsonl") if path.is_file())

    def current_digests() -> dict[str, str]:
        return {Path(path).name: digest for path, digest in (remote_digests or {}).items()
                if Path(path).parent == remote_root}

    if stable and remote_digests is not None and recorded is not None:
        current = current_digests()
        if current == recorded and all((local_dir / name).is_file() for name in current):
            return sorted(local_dir / name for name in current)
    listing = kube(namespace, "exec", pod_name, "--", "find", str(remote_root), "-maxdepth", "1",
                   "-type", "f", "-name", "requests_*.jsonl", check=False,
                   timeout=WATCH_KUBECTL_SECONDS)
    files = []
    if not listing.returncode:
        for line in sorted(listing.stdout.splitlines()):
            remote = Path(line)
            if remote.parent != remote_root or not re.fullmatch(r"requests_[0-9]+\.jsonl", remote.name):
                raise RuntimeError(f"Unexpected Nyann request artifact: {remote}")
            local = local_dir / remote.name
            if stable:
                TRANSFER.download_file(namespace, pod_name, str(remote), local)
            else:
                snapshot = kube(namespace, "exec", pod_name, "--", "sh", "-c",
                                'snapshot="$(mktemp /tmp/nyann-requests.XXXXXX)"; '
                                'cp "$1" "$snapshot"; printf "%s" "$snapshot"',
                                "sh", str(remote)).stdout.strip()
                try:
                    TRANSFER.download_file(namespace, pod_name, snapshot, local)
                finally:
                    kube(namespace, "exec", pod_name, "--", "rm", "-f", snapshot, check=False)
            files.append(local)
    if stable and remote_digests is not None and recorded is not None:
        recorded.clear()
        recorded.update(current_digests())
    return files


def copy_lm_eval_artifacts(namespace: str, pod_name: str, bench: dict[str, Any], output: Path) -> Path:
    """Bring one lm-eval run's results and metadata to the local report tree.

    Per-sample JSONL stays on the PVC: nothing local consumes it, and it can
    dwarf the report inputs. Returns the local run directory.
    """
    remote = Path(bench["artifacts"])
    local_run = output.resolve() / "lm-eval-agentx" / remote.name
    listing = kube(namespace, "exec", pod_name, "--", "sh", "-c",
                   'find "$1" -mindepth 2 -maxdepth 3 -type f '
                   '\\( -name benchmark-metadata.json -o -name "results_*.json" \\)',
                   "sh", str(remote), timeout=WATCH_KUBECTL_SECONDS)
    for line in sorted(listing.stdout.splitlines()):
        path = Path(line)
        relative = path.relative_to(remote)
        if (len(relative.parts) not in {2, 3}
                or not re.fullmatch(r"c[1-9][0-9]*(?:-r[1-9][0-9]*)?", relative.parts[0])
                or (relative.name != "benchmark-metadata.json"
                    and not re.fullmatch(r"results_[^/]+\.json", relative.name))):
            raise RuntimeError(f"Unexpected lm-eval artifact: {path}")
        destination = local_run / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        TRANSFER.download_file(namespace, pod_name, str(path), destination)
    return local_run


def download_pvc_artifacts(config: dict[str, Any], remote: str | None, output: Path) -> Path:
    """Download this campaign's raw PVC artifacts through an ephemeral Pod."""
    root = Path("/workload")
    if remote is not None:
        path = Path(remote)
        if not path.is_absolute() or ".." in path.parts or path == root or root not in path.parents:
            raise ValueError("--remote must be an artifact directory below /workload")
    pod_name = "campaign-download-" + secrets.token_hex(8)
    namespace = config["namespace"]
    pod = download_pod(config, pod_name)
    with helper_pod(config, pod) as pod_name:
        listing = kube(namespace, "exec", pod_name, "--", "sh", "-c",
                       'for root in /workload/aiperf-agentx /workload/nyann-agentx /workload/lm-eval-agentx '
                       '/workload/profiling-agentx; do '
                       'if test -d "$root"; then find "$root" -mindepth 1 -maxdepth 1 -type d; fi; done',
                       timeout=WATCH_KUBECTL_SECONDS).stdout
        expected = campaign_run_ids(config)
        profile_roots = {profile_run_id(config['id'], name, bench)
                         for name in case_names(config) for bench in profile_entries(config)}
        available = sorted(Path(line) for line in listing.splitlines()
                           if Path(line).name in expected | profile_roots and Path(line).parent.name in
                           {"aiperf-agentx", "nyann-agentx", "lm-eval-agentx", "profiling-agentx"})
        if remote is None:
            paths = available
            if not paths:
                raise RuntimeError(f"No PVC artifact directories exist for campaign {config['id']}")
        else:
            paths = [path]
            if path not in available:
                choices = ", ".join(str(item) for item in available) or "none"
                raise RuntimeError(f"Artifact directory {path} does not exist for this campaign. Available: {choices}. "
                                   "Omit --remote to download all available artifacts.")
        for item in paths:
            destination = output.resolve() / item.relative_to(root)
            TRANSFER.download_tree(namespace, pod_name, str(item), destination)
            print(f"Downloaded artifacts: {destination}", flush=True)
    return output.resolve()


PULL_KTZ_REMOTE = "/tmp/campaign-pull-ktz"


def helper_exec(namespace: str, pod: str, *command: str, stdin: Any = None,
                timeout: int = WATCH_KUBECTL_SECONDS) -> str:
    """Run one command in the artifacts helper Pod and return its stdout."""
    argv = ["kubectl", "-n", namespace, "exec"]
    if stdin is not None:
        argv.append("-i")
    argv += [pod, "--", *command]
    ran = subprocess.run(argv, stdin=stdin, capture_output=True, timeout=timeout)
    if ran.returncode:
        raise RuntimeError(f"could not run {' '.join(command)} in {pod} ({ran.returncode}): "
                           f"{ran.stderr.decode(errors='replace').strip()}")
    return ran.stdout.decode(errors="replace")


def stage_pull_ktz(namespace: str, pod: str,
                   binary: Path | None = None) -> str:
    """Stage the static ktz into the helper pod; returns its remote path.

    Compression moves roughly 8x fewer bytes over the exec channel, so a
    pull that cannot stage ktz fails instead of downloading raw traces.
    Callers stage this only for a run that still has raw traces to compress.
    """
    arch = helper_exec(namespace, pod, "uname", "-m").strip()
    if binary is None:
        build = KTZ_BUILDS.get(arch)
        if build is None:
            raise RuntimeError(f"no static ktz build for {arch}; cannot compress "
                               "traces pod-side")
        binary = Path(__file__).parent / build
    if not binary.is_file():
        raise RuntimeError(f"ktz build {binary} is missing from the campaign package")
    remote = f"{PULL_KTZ_REMOTE}/ktz"
    size = binary.stat().st_size
    if helper_exec(namespace, pod, "sh", "-c",
                   f"wc -c < {remote} || true").strip() == str(size):
        return remote
    for attempt in range(1, TRACE_FETCH_ATTEMPTS + 1):
        with binary.open("rb") as stream:
            helper_exec(namespace, pod, "sh", "-c",
                        f"mkdir -p {PULL_KTZ_REMOTE} && cat > {remote} && chmod +x {remote}",
                        stdin=stream)
        if helper_exec(namespace, pod, "sh", "-c", f"wc -c < {remote}").strip() == str(size):
            return remote
        if attempt < TRACE_FETCH_ATTEMPTS:
            time.sleep(trace_retry_delay(attempt))
    raise RuntimeError(f"staged ktz in {pod} never reached {size} bytes "
                       f"after {TRACE_FETCH_ATTEMPTS} attempts")


def compress_trace_pod_side(namespace: str, pod: str, ktz: str, stored: str) -> str:
    """Compress one stored trace in the helper pod and return the archive path.

    ktz takes the .gz directly and compresses in parallel across every core
    the Pod offers; the chunked transfer checksums the archive's bytes on the
    wire.
    """
    archive = f"{PULL_KTZ_REMOTE}/{Path(stored).name}.ktz"
    helper_exec(namespace, pod, "sh", "-c",
                f"set -e; {ktz} c {stored} {archive}", timeout=1800)
    return archive


def ktz_archive_name(stored: Path) -> Path:
    """The local name of a pulled trace's archive: the trace name, .ktz.

    ktz d writes the inflated JSON, so the archive replaces the .gz, not
    wraps it — foo.pt.trace.json.ktz, not foo.pt.trace.json.gz.ktz.
    """
    if stored.name.endswith(".gz"):
        return stored.with_name(stored.name[:-len(".gz")] + ".ktz")
    return stored.with_name(stored.name + ".ktz")


# The kubectl exec channel moves roughly 170KB/s per stream, so downloads
# dominate the pull; this many concurrent transfers overlap them.
PULL_DOWNLOAD_WORKERS = 4


def start_pull_workers(namespace: str, pod: str,
                       tasks: queue.Queue) -> Callable[[], None]:
    """Start download workers draining ``tasks``; return a join-and-raise.

    Each queue item is (remote, local, pod-side path to remove afterwards);
    a None item stops one worker. The returned function blocks until every
    worker has stopped and raises the first download failure, so a transfer
    error surfaces exactly as the serial path raised it.
    """
    errors: list[Exception] = []
    lock = threading.Lock()

    def worker() -> None:
        while True:
            item = tasks.get()
            if item is None:
                return
            remote, local, cleanup = item
            try:
                TRANSFER.download_file(namespace, pod, remote, local)
                if cleanup is not None:
                    helper_exec(namespace, pod, "rm", "-f", cleanup)
            except (RuntimeError, OSError, subprocess.TimeoutExpired) as exc:
                with lock:
                    errors.append(exc)
                return

    threads = [threading.Thread(target=worker) for _ in range(PULL_DOWNLOAD_WORKERS)]
    for thread in threads:
        thread.start()

    def finish() -> None:
        for _ in threads:
            tasks.put(None)
        for thread in threads:
            thread.join()
        if errors:
            raise errors[0]

    return finish


def pull_profile_run(namespace: str, pod: str, remote: str, destination: Path,
                     ktz: str | None = None) -> bool:
    """Download one profiling run, compressing its raw traces pod-side first.

    Runs whose traces were already stored as .ktz (a runner image carrying
    ktz collected them) download as a whole tree and never need a local
    build; a run with raw traces gets each trace compressed in the helper
    pod, downloads running concurrently with the compressions. Returns
    whether the run carries a manifest to verify against.
    """
    try:
        manifest = json.loads(helper_exec(namespace, pod, "cat", f"{remote}/manifest.json"))
    except RuntimeError as exc:
        if "No such file or directory" not in exc.args[0]:
            raise
        pull_run_without_manifest(namespace, pod, remote, destination, ktz)
        return False
    files = [file for entry in manifest["pods"] for file in entry["files"]]
    raw_traces = [file for file in files
                  if file["path"].endswith(TRACE_SUFFIXES) and not file["stored"].endswith(".ktz")]
    if not raw_traces:
        TRANSFER.download_tree(namespace, pod, remote, destination)
        return True
    if ktz is None:
        try:
            ktz = stage_pull_ktz(namespace, pod)
        except RuntimeError as exc:
            print(f"{exc}; downloading raw traces instead", flush=True)
    destination.mkdir(parents=True, exist_ok=True)
    tasks: queue.Queue = queue.Queue()
    # The manifest is always re-fetched: a live campaign's grows as runs settle.
    tasks.put((f"{remote}/manifest.json", destination / "manifest.json", None))
    for file in files:
        if file in raw_traces:
            continue
        local = destination / file["stored"]
        if local.is_file() and local.stat().st_size == file["size"]:
            continue
        tasks.put((f"{remote}/{file['stored']}", local, None))
    finish = start_pull_workers(namespace, pod, tasks)
    compressed = 0
    skipped = 0
    for file in raw_traces:
        # ktz inflates and parses the trace, so this is where a bad file
        # surfaces; a .gz fallback would silently ship the wrong artifact.
        archive_name = ktz_archive_name(destination / file["stored"])
        if archive_name.is_file():
            # download_file lands a file at its final name only whole, so a
            # present archive is a complete one from an earlier pull.
            skipped += 1
            continue
        if ktz is None:
            tasks.put((f"{remote}/{file['stored']}", destination / file["stored"], None))
            continue
        archive = compress_trace_pod_side(namespace, pod, ktz, f"{remote}/{file['stored']}")
        tasks.put((archive, archive_name, archive))
        compressed += 1
    finish()
    print(f"Compressed {compressed} of {len(raw_traces)} raw traces pod-side before download"
          + (f" ({skipped} already local)" if skipped else ""), flush=True)
    return True


def pull_run_without_manifest(namespace: str, pod: str, remote: str, destination: Path,
                              ktz: str | None = None) -> None:
    """Download a profiling run the runner collected before it wrote manifests."""
    listing = sorted(helper_exec(namespace, pod, "sh", "-c",
                                 f'find {remote} -type f').splitlines())
    destination.mkdir(parents=True, exist_ok=True)
    tasks: queue.Queue = queue.Queue()
    traces = 0
    for file in listing:
        relative = file[len(remote):].lstrip("/")
        if file.endswith(TRACE_SUFFIXES) and not file.endswith(".ktz"):
            traces += 1
            continue
        if (destination / relative).is_file():
            continue
        tasks.put((file, destination / relative, None))
    if traces and ktz is None:
        try:
            ktz = stage_pull_ktz(namespace, pod)
        except RuntimeError as exc:
            print(f"{exc}; downloading raw traces instead", flush=True)
    finish = start_pull_workers(namespace, pod, tasks)
    compressed = 0
    for file in listing:
        if not (file.endswith(TRACE_SUFFIXES) and not file.endswith(".ktz")):
            continue
        relative = file[len(remote):].lstrip("/")
        archive_name = ktz_archive_name(destination / relative)
        if archive_name.is_file():
            continue
        if ktz is None:
            tasks.put((file, destination / relative, None))
            continue
        archive = compress_trace_pod_side(namespace, pod, ktz, file)
        tasks.put((archive, archive_name, archive))
        compressed += 1
    finish()
    print(f"Compressed {compressed} of {traces} raw traces pod-side before download "
          f"({remote} predates the trace manifest)", flush=True)


def pull_profile_traces(config: dict[str, Any], output: Path) -> None:
    """Download this campaign's profiling runs from the PVC into a local folder.

    Traces land under ``<output>/<run_id>/<pod>/`` (.ktz trace archives,
    raw profiler summaries, manifest); a run stored raw gets its traces
    compressed pod-side first. Files already present locally are skipped, so
    an interrupted pull resumes. A run with a manifest is verified against it
    after download; one collected before the runner wrote manifests is
    downloaded without it.
    """
    entries = profile_entries(config)
    if not entries:
        raise ValueError(f"campaign {config['id']} configures no vllm-profile benchmarks")
    roots = {profile_run_id(config['id'], name, entry)
             for name in case_names(config) for entry in entries}
    namespace = config["namespace"]
    output.mkdir(parents=True, exist_ok=True)
    # ktz inflates the whole trace and compresses across every core it can
    # get; requests stay tiny so scheduling on a busy cluster is unaffected.
    session = HelperPodSession(config, memory_limit="64Gi", cpu_limit="32")
    try:
        pod_name = session.ensure()
        summary_cat = kube(namespace, "exec", pod_name, "--", "cat",
                           f"/workload/campaigns/{config['id']}/summary.json", check=False,
                           timeout=WATCH_KUBECTL_SECONDS)
        if summary_cat.returncode != 0:
            if "No such file or directory" in summary_cat.stderr:
                raise RuntimeError(f"campaign {config['id']} has not written its summary yet "
                                   "(it may still be queued or starting); traces can be pulled "
                                   "only after the run finishes")
            raise RuntimeError(f"kubectl exec cat summary.json failed "
                               f"({summary_cat.returncode}): {summary_cat.stderr.strip()}")
        status = json.loads(summary_cat.stdout)["status"]
        if status == "running":
            # A profiling run's manifest lands atomically and lists only
            # settled files, so whatever the PVC holds mid-sweep is complete;
            # a live campaign just adds more runs later.
            print(f"Campaign {config['id']} is still running; pulling the profiling runs "
                  "collected so far", flush=True)
        listing = kube(namespace, "exec", pod_name, "--", "sh", "-c",
                       'if test -d /workload/profiling-agentx; then '
                       'find /workload/profiling-agentx -mindepth 1 -maxdepth 1 -type d; fi',
                       timeout=WATCH_KUBECTL_SECONDS).stdout
        available = sorted(line for line in listing.splitlines() if Path(line).name in roots)
        if not available:
            raise RuntimeError(f"No profiling runs exist on the results PVC for campaign {config['id']}; "
                               "traces are collected only after the profiled benchmark finishes")
        downloaded = []
        for remote in available:
            destination = output.resolve() / Path(remote).name
            for attempt in range(3):
                try:
                    # A retry re-ensures the Pod: an OOM-killed or evicted
                    # helper would otherwise burn every retry against a corpse.
                    pod_name = session.ensure()
                    downloaded.append(
                        (destination, pull_profile_run(namespace, pod_name, remote,
                                                       destination)))
                    break
                except (RuntimeError, OSError, subprocess.TimeoutExpired) as exc:
                    if attempt == 2:
                        raise
                    print(f"Retrying {remote} after a failed transfer ({attempt + 1}/3): {exc}",
                          file=sys.stderr, flush=True)
                    time.sleep(30)
            print(f"Downloaded traces: {destination}", flush=True)
    finally:
        session.close()
    for run_dir, has_manifest in downloaded:
        if not has_manifest:
            print(f"{run_dir.name} predates the trace manifest — downloaded without "
                  "manifest verification", flush=True)
            continue
        manifest = verify_profile_run(run_dir)
        files = [file for pod in manifest["pods"] for file in pod["files"]]
        traces = sum(1 for file in files if file["path"].endswith(TRACE_SUFFIXES))
        partial = (" (partial capture: the sweep ended before the final collection pass)"
                   if manifest.get("partial") else "")
        print(f"Verified {run_dir.name}: {traces} traces, {len(files)} files, "
              f"{sum(file['size'] for file in files)} stored bytes{partial}", flush=True)


def verify_profile_run(run_dir: Path) -> dict[str, Any]:
    """Check a downloaded profiling run against its manifest.

    The manifest's ``size`` and ``sha256`` describe the stored bytes, so a
    truncated transfer fails here instead of surfacing as an unreadable
    trace in the viewer. Returns the parsed manifest.
    """
    manifest_path = run_dir / "manifest.json"
    if not manifest_path.is_file():
        raise RuntimeError(f"{run_dir.name} has no manifest.json — the runner writes it only "
                           "after collecting; rerun once the campaign has finished")
    manifest = json.loads(manifest_path.read_text())
    for pod in manifest["pods"]:
        for file in pod["files"]:
            stored = run_dir / file["stored"]
            if not stored.is_file():
                archive = ktz_archive_name(stored)
                if (file["path"].endswith(TRACE_SUFFIXES) and not file["stored"].endswith(".ktz")
                        and archive.is_file()):
                    # The pull compressed this trace pod-side, so the archive
                    # is as good as the file.
                    continue
                raise RuntimeError(f"the manifest of {run_dir.name} lists {file['stored']}, "
                                   "but it was not downloaded")
            size = stored.stat().st_size
            if size != file["size"]:
                raise RuntimeError(f"{stored} downloaded as {size} bytes; "
                                   f"the manifest records {file['size']}")
            if file_sha256(stored) != file["sha256"]:
                raise RuntimeError(f"{stored} does not match the manifest sha256 {file['sha256']}")
    return manifest


def case_names(config: dict[str, Any]) -> list[str]:
    """Every deployment case name a campaign will run, in sweep order."""
    return [f"{variant['name']}-{overlay['name']}" if variant else overlay["name"]
            for variant in sweep_variants(config) for overlay in config["overlays"]]


# One pass over the candidate paths: plain files are hashed directly, AIPerf
# run roots get their sample directories listed (a DIR line each) with the
# known sample files hashed inside, lm-eval run roots get each sample's results
# and metadata hashed, and profiling run roots hash only their manifest, never
# the trace tars. Nyann run roots hash nothing: their request JSONLs reach
# hundreds of megabytes, and the final download brings them.
# Variable paths travel as positional arguments, so only constant strings are
# interpolated into the script.
FINGERPRINT_LOOP = (
    'for path in "$@"; do '
    'if test -f "$path"; then sha256sum "$path"; '
    'elif test -d "$path"; then '
    'case "$path" in '
    '/workload/nyann-agentx/*) ;; '
    '/workload/lm-eval-agentx/*) '
    'find "$path" -mindepth 1 -maxdepth 1 -type d | while IFS= read -r dir; do '
    'echo "DIR $dir"; '
    'for file in "$dir/benchmark-metadata.json" "$dir"/results_*.json "$dir"/*/results_*.json; do '
    'if test -f "$file"; then sha256sum "$file"; fi; done; done;; '
    '/workload/profiling-agentx/*) '
    'if test -f "$path/manifest.json"; then sha256sum "$path/manifest.json"; fi;; '
    '*) '
    'if test -f "$path/aiperf-job.log"; then sha256sum "$path/aiperf-job.log"; fi; '
    'find "$path" -mindepth 1 -maxdepth 1 -type d | while IFS= read -r dir; do '
    'echo "DIR $dir"; '
    f'for name in {" ".join(AIPERF_SAMPLE_FILES)}; do '
    'if test -f "$dir/$name"; then sha256sum "$dir/$name"; fi; done; done;; '
    'esac; fi; done')


# One exec per watch refresh: the fingerprint pass runs, the client's manifest
# of files it already holds on disk arrives on stdin, and only the files whose
# digest lines are absent from that manifest leave the Pod, as a single
# gzipped tar stream after the END marker.
SYNC_SCRIPT = (
    'set -e; seen="$(mktemp)"; listing="$(mktemp)"; fingerprints="$(mktemp)"; '
    'changed="$(mktemp)"; relative="$(mktemp)"; '
    'trap \'rm -f "$seen" "$listing" "$fingerprints" "$changed" "$relative"\' EXIT; '
    'cat > "$seen"; '
    + FINGERPRINT_LOOP + ' > "$listing"; '
    'cat "$listing"; echo END; '
    'grep -v "^DIR " "$listing" | sort > "$fingerprints"; '
    'sort -o "$seen" "$seen"; '
    'comm -13 "$seen" "$fingerprints" | cut -d " " -f 3- > "$changed"; '
    'if test -s "$changed"; then sed "s|^/||" "$changed" > "$relative"; '
    'tar -czf - -C / -T "$relative"; fi')


def watch_candidates(config: dict[str, Any]) -> list[Path]:
    """Every PVC path one watch refresh may fetch."""
    remote_campaign = Path("/workload/campaigns") / config["id"]
    candidates = [remote_campaign / "campaign.json", remote_campaign / "summary.json"]
    for name in case_names(config):
        for filename in record_file_names(config):
            candidates.append(remote_campaign / name / filename)
        # tool_run_ids expands vllm-profile entries per role, so profiled
        # aiperf/nyann/lm-eval roots ({id}-{name}-vllm-profile-{role}-{tool})
        # are listed alongside the plain ones.
        for tool, root in (("aiperf", "aiperf-agentx"), ("nyann", "nyann-agentx"),
                           ("lm-eval", "lm-eval-agentx")):
            for run_id in tool_run_ids(config, name, tool):
                candidates.append(Path("/workload") / root / run_id)
        for bench in profile_entries(config):
            candidates.append(Path("/workload/profiling-agentx")
                              / profile_run_id(config['id'], name, bench))
    return candidates


def watch_target(config: dict[str, Any], output: Path, campaign_dir: Path,
                 remote: str) -> tuple[Path, tuple[str, ...] | None]:
    """Where the preview keeps one PVC path, and the state key that records it."""
    path = Path(remote)
    campaign_root = Path("/workload/campaigns") / config["id"]
    if path.parent == campaign_root:
        if path.name == "campaign.json":
            return campaign_dir / path.name, ("campaign_json",)
        return campaign_dir / path.name, None
    if path.parent.parent == campaign_root:
        return (campaign_dir / path.parent.name / path.name,
                ("records", path.parent.name, path.name))
    for root, base in ((Path("/workload/aiperf-agentx"), output.resolve() / "aiperf-agentx"),
                       (Path("/workload/lm-eval-agentx"), output.resolve() / "lm-eval-agentx"),
                       (Path("/workload/profiling-agentx"), output.resolve() / "profiling-agentx")):
        if root in path.parents:
            relative = path.relative_to(root)
            parts = relative.parts
            if root.name == "aiperf-agentx" and len(parts) == 2:
                return base / relative, ("job_logs", parts[0])
            if root.name == "aiperf-agentx" and len(parts) == 3:
                return (base / relative,
                        ("samples", f"{parts[0]}/{parts[1]}", "files", parts[2]))
            if root.name == "lm-eval-agentx" and len(parts) >= 3:
                return (base / relative,
                        ("lm_eval_samples", f"{parts[0]}/{parts[1]}",
                         str(Path(*parts[1:]))))
            if root.name == "profiling-agentx":
                return base / relative, None
    if (root := Path("/workload/nyann-agentx")) in path.parents:
        parts = path.relative_to(root).parts
        if len(parts) == 2:
            record = parts[0].removeprefix(config["id"] + "-").removesuffix("-nyann")
            return (campaign_dir / record / "nyann-requests" / parts[1],
                    ("nyann_requests", record, parts[1]))
    raise ValueError(f"Unexpected campaign artifact path: {remote}")


def watch_recorded_files(config: dict[str, Any], state: dict[str, Any]) -> dict[str, str]:
    """Remote paths whose digests the watch state already vouches for."""
    campaign_root = Path("/workload/campaigns") / config["id"]
    recorded: dict[str, str] = {}
    if isinstance(digest := state.get("campaign_json"), str):
        recorded[str(campaign_root / "campaign.json")] = digest
    for record, files in (state.get("records") or {}).items():
        for filename, digest in files.items():
            recorded[str(campaign_root / record / filename)] = digest
    for key, entry in (state.get("samples") or {}).items():
        run_id, _, sample = key.partition("/")
        for filename, digest in (entry.get("files") or {}).items():
            recorded[str(Path("/workload/aiperf-agentx") / run_id / sample / filename)] = digest
    for run_id, digest in (state.get("job_logs") or {}).items():
        recorded[str(Path("/workload/aiperf-agentx") / run_id / "aiperf-job.log")] = digest
    for record, files in (state.get("nyann_requests") or {}).items():
        run_id = f"{config['id']}-{record}-nyann"
        for filename, digest in files.items():
            recorded[str(Path("/workload/nyann-agentx") / run_id / filename)] = digest
    for key, files in (state.get("lm_eval_samples") or {}).items():
        run_id, _, sample = key.partition("/")
        for relative, digest in files.items():
            recorded[str(Path("/workload/lm-eval-agentx") / run_id / relative)] = digest
    return recorded


def _record_watch_digests(state: dict[str, Any], key: tuple[str, ...], digest: str) -> None:
    node = state
    for part in key[:-1]:
        node = node.setdefault(part, {})
    node[key[-1]] = digest


def sync_campaign_files(config: dict[str, Any], output: Path, campaign_dir: Path,
                        pod_name: str, state: dict[str, Any]
                        ) -> tuple[dict[str, str], set[tuple[str, str]]]:
    """Bring every changed campaign file down in one helper-Pod exec.

    Files the watch state already recorded and that are still on disk travel
    to the Pod as digest lines, so only the rest come back. Returns the remote
    digest map keyed by absolute remote path plus the (run_id, sample) pairs
    of started AIPerf and lm-eval sample directories.
    """
    known = []
    for remote, digest in watch_recorded_files(config, state).items():
        local, _ = watch_target(config, output, campaign_dir, remote)
        if local.is_file():
            known.append(f"{digest}  {remote}")
    local_summary = campaign_dir / "summary.json"
    if local_summary.is_file():
        remote_summary = (Path("/workload/campaigns") / config["id"] / "summary.json")
        known.append(f"{hashlib.sha256(local_summary.read_bytes()).hexdigest()}  {remote_summary}")

    def place(remote: str) -> Path:
        return watch_target(config, output, campaign_dir, remote)[0]

    digests, directories = TRANSFER.sync_stream(
        config["namespace"], pod_name, SYNC_SCRIPT,
        [str(path) for path in watch_candidates(config)], known, place,
        timeout=SYNC_KUBECTL_SECONDS)
    for remote, digest in digests.items():
        key = watch_target(config, output, campaign_dir, remote)[1]
        if key is not None:
            _record_watch_digests(state, key, digest)
    started = {(Path(directory).parent.name, Path(directory).name) for directory in directories}
    return digests, started


def load_watch_state(campaign_dir: Path) -> dict[str, Any]:
    """Read the incremental watch state; a corrupt file rebuilds from scratch."""
    state_path = campaign_dir / "preview" / "state.json"
    if state_path.is_file():
        try:
            state = json.loads(state_path.read_text())
            if isinstance(state, dict):
                return state
        except json.JSONDecodeError:
            pass
    return {}


def save_watch_state(campaign_dir: Path, state: dict[str, Any]) -> None:
    preview = campaign_dir / "preview"
    preview.mkdir(exist_ok=True)
    staged = preview / ".state.json.tmp"
    staged.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n")
    staged.replace(preview / "state.json")


def missing_campaign(config: dict[str, Any], pod_name: str) -> CampaignNotFound:
    """Build the refusal for an ID no runner Job and no PVC directory match.

    The PVC listing names the runs that do exist, so the error reads as an
    unknown campaign instead of one that is still queued.
    """
    listed = kube(config["namespace"], "exec", pod_name, "--", "ls", "/workload/campaigns",
                  check=False)
    runs = sorted(name for name in listed.stdout.splitlines()
                  if name.startswith(config["id"] + "-")) if listed.returncode == 0 else []
    suffix = f"; runs on the PVC: {', '.join(runs)}" if runs else ""
    return CampaignNotFound(f"no campaign {config['id']}: no runner Job in namespace "
                            f"{config['namespace']} and no directory on the results PVC{suffix}")


def read_remote_summary(config: dict[str, Any], pod_name: str) -> dict[str, Any]:
    """Read the runner's summary, naming an unknown or still-starting campaign.

    A missing summary is the only signal that the runner has not reached the
    writing stage: either its Job does not exist (an unknown ID) or it is
    still queued or starting.
    """
    namespace = config["namespace"]
    remote_summary = Path("/workload/campaigns") / config["id"] / "summary.json"
    summary_cat = kube(namespace, "exec", pod_name, "--", "cat", str(remote_summary),
                       check=False, timeout=WATCH_KUBECTL_SECONDS)
    if summary_cat.returncode != 0:
        if "No such file or directory" in summary_cat.stderr:
            job = kube(namespace, "get", "job", f"campaign-{config['id']}",
                       "--ignore-not-found", "-o", "name", check=False)
            if job.returncode == 0 and not job.stdout.strip():
                raise missing_campaign(config, pod_name)
            raise CampaignNotStarted(
                f"campaign {config['id']} has not written its summary yet (it may still be queued or starting)")
        raise RuntimeError(f"kubectl exec cat summary.json failed ({summary_cat.returncode}): "
                           f"{summary_cat.stderr.strip()}")
    return json.loads(summary_cat.stdout)


def fetch_running_cluster_state(config: dict[str, Any], output: Path, pod_name: str, *,
                                auto_refresh: bool = False) -> dict[str, Any]:
    """Copy a running campaign's stable files and refresh its local preview.

    One helper-Pod exec fingerprints every candidate file and streams back only
    what the persisted watch state (campaign_dir/preview/state.json) does not
    already vouch for on disk, so an unchanged tick transfers nothing and the
    summary/comparison.csv are rewritten only when the remote content changed.
    """
    campaign_dir = output.resolve() / "campaigns" / config["id"]
    campaign_dir.mkdir(parents=True, exist_ok=True)
    state = load_watch_state(campaign_dir)
    step = time.monotonic()
    digests, started = sync_campaign_files(config, output, campaign_dir, pod_name, state)
    print(f"[{datetime.now():%H:%M:%S}] synced {len(digests)} remote files "
          f"{time.monotonic() - step:.0f}s", flush=True)
    local_summary = campaign_dir / "summary.json"
    if not local_summary.is_file():
        write_summary(campaign_dir, read_remote_summary(config, pod_name))
    remote_summary = json.loads(local_summary.read_text())
    if remote_summary["status"] == "running":
        summary_digest = hashlib.sha256(
            json.dumps(remote_summary, sort_keys=True, default=str).encode()).hexdigest()
        if state.get("summary") != summary_digest:
            write_summary(campaign_dir, remote_summary)
            state["summary"] = summary_digest
        preview_local(config, output, pod_name=pod_name, auto_refresh=auto_refresh,
                      fingerprints=digests, sample_dirs=started, state=state)
    save_watch_state(campaign_dir, state)
    return remote_summary


def download_cluster_report(config: dict[str, Any], output: Path,
                            destination: Path | None = None, *, pod_name: str | None = None) -> Path:
    """Fetch a cluster campaign's report inputs and render one local HTML file.

    ``pod_name`` reuses an already-running helper Pod (the watch's final
    download); without one a fresh Pod is created for the transfer.
    """
    namespace = config["namespace"]
    remote_campaign = Path("/workload/campaigns") / config["id"]
    campaign_dir = output.resolve() / "campaigns" / config["id"]
    if pod_name is None:
        pod_name = "campaign-download-" + secrets.token_hex(8)
        context = helper_pod(config, download_pod(config, pod_name))
    else:
        context = nullcontext(pod_name)
    with context as pod_name:
        remote_summary = read_remote_summary(config, pod_name)
        if remote_summary["status"] == "running":
            remote_summary = fetch_running_cluster_state(config, output, pod_name)
        if remote_summary["status"] != "running":
            print(f"Downloading the campaign tree and benchmark artifacts from "
                  f"{config['results_pvc']} (checksummed; large campaigns take minutes)", flush=True)
            TRANSFER.download_tree(namespace, pod_name, str(remote_campaign), campaign_dir)
            summary = json.loads((campaign_dir / "summary.json").read_text())
            if summary["status"] == "running":
                raise RuntimeError(f"Campaign {config['id']} changed during download; retry after it finishes")
            for record in summary.get("overlays", []):
                for bench in record.get("benchmarks", []):
                    if bench.get("tool") == "aiperf" and bench.get("measurements"):
                        remote_artifact = Path(bench["artifacts"])
                        if remote_artifact.parent != Path("/workload/aiperf-agentx") or not remote_artifact.name.startswith(config["id"] + "-"):
                            raise RuntimeError(f"Unexpected AIPerf artifact path: {remote_artifact}")
                        local_artifact = output.resolve() / remote_artifact.relative_to("/workload")
                        for measurement in bench["measurements"]:
                            sample = measurement["sample"]
                            if not re.fullmatch(r"c[1-9][0-9]*(?:-r[1-9][0-9]*)?", sample):
                                raise RuntimeError(f"Unexpected AIPerf sample: {sample}")
                            profile = remote_artifact / sample / "profile_export_aiperf.json"
                            copy_aiperf_sample(namespace, pod_name, profile, local_artifact)
                        bench["artifacts"] = str(local_artifact)
                        bench["report"] = str(local_artifact / "index.html")
                    elif bench.get("tool") == "lm-eval" and bench.get("measurements"):
                        remote_artifact = Path(bench["artifacts"])
                        if (remote_artifact.parent != Path("/workload/lm-eval-agentx")
                                or not remote_artifact.name.startswith(config["id"] + "-")):
                            raise RuntimeError(f"Unexpected lm-eval artifact path: {remote_artifact}")
                        bench["artifacts"] = str(copy_lm_eval_artifacts(namespace, pod_name, bench, output))
                if any(bench.get("tool") == "nyann" and bench.get("measurements")
                       for bench in record.get("benchmarks", [])):
                    copy_nyann_request_files(config, pod_name, record, campaign_dir, stable=True)
            write_summary(campaign_dir, summary)
    if remote_summary["status"] != "running":
        report_local(config, output)
    return download_latest_local(config, output, destination)


def preview_progress(config: dict[str, Any], campaign_dir: Path, summary: dict[str, Any],
                     completed: set[tuple[str, str]], started: set[tuple[str, str]]) -> str:
    """Show every planned benchmark in the same HTML as completed results."""
    records = {record["name"]: record for record in summary.get("overlays", [])}
    rows = []
    status_counts: Counter[str] = Counter()
    running = []

    def add_row(name: str, tool: str, sample: str, status: str) -> None:
        status_counts[status] += 1
        if status == "running":
            running.append(f"{name} · {tool} {sample}")
        rows.append("<tr>" + "".join(f"<td>{html.escape(value)}</td>" for value in
                                      (name, tool, sample, status)) + "</tr>")

    for variant in sweep_variants(config):
        for overlay in config["overlays"]:
            name = f"{variant['name']}-{overlay['name']}" if variant else overlay["name"]
            record = records.get(name, {})
            results = {row["run_id"]: row for row in record.get("benchmarks", [])
                       if row.get("run_id")}
            for bench in config["benchmarks"]:
                role = bench.get("role")
                entries = bench["benchmarks"] if bench.get("tool") == "vllm-profile" else [bench]
                for entry in entries:
                    tool = entry["tool"]
                    label = f"{tool} ({role})" if role else tool
                    run_id = (f"{profile_run_id(config['id'], name, bench)}-{tool}" if role
                              else f"{config['id']}-{name}-{tool}")
                    result = results.get(run_id, {})
                    if tool == "nyann":
                        live_log = campaign_dir / name / "nyann-live.log"
                        if live_log.is_file() and result.get("status") not in {"completed", "skipped"}:
                            log = live_log.read_text(errors="replace")
                            started_stages = max((int(value) for value in
                                                  re.findall(r'Stage started" stage=(\d+)/\d+ concurrency=\d+', log)),
                                                 default=0)
                            finished_stages = min(len(entry["concurrencies"]), len(re.findall(
                                r"(?m)^\s*\d+\s+\d+\s+\d+\s+\d+\s+[\d.]+\s+", log)))
                            if started_stages:
                                for index, concurrency in enumerate(entry["concurrencies"], 1):
                                    if index <= finished_stages:
                                        status = "completed"
                                    elif index == started_stages:
                                        status = "running"
                                    elif result.get("status") == "failed":
                                        status = "failed"
                                    else:
                                        status = "pending"
                                    add_row(name, label, f"stage-{index} (c{concurrency})", status)
                                continue
                        if result.get("status") in {"completed", "failed", "skipped"}:
                            status = result["status"]
                        elif record.get("status") in {"failed", "skipped"}:
                            status = record["status"]
                        elif (campaign_dir / name / "nyann-submit.log").is_file():
                            status = "running"
                        else:
                            status = "pending"
                        samples = ", ".join(f"c{value}" for value in entry["concurrencies"])
                        add_row(name, label, samples, status)
                        continue
                    for concurrency, sample in zip(entry["concurrencies"],
                                                   sample_names(entry["concurrencies"])):
                        if tool in {"aiperf", "lm-eval"} and (run_id, sample) in completed:
                            status = "completed"
                        elif result.get("status") in {"failed", "skipped"}:
                            status = result["status"]
                        elif record.get("status") in {"failed", "skipped"}:
                            status = record["status"]
                        elif tool in {"aiperf", "lm-eval"} and (run_id, sample) in started:
                            status = "running"
                        else:
                            status = "pending"
                        add_row(name, label, sample, status)
    updated = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    summary_parts = [f"<strong>{status_counts[status]} {status}</strong>" for status in
                     ("completed", "running", "pending", "failed", "skipped") if status_counts[status]]
    # Completed benchmarks keep their own export state, since dashboards are
    # exported after the serving overlay is torn down.
    monitoring_counts = Counter(bench["monitoring"] for record in records.values()
                                for bench in record.get("benchmarks", [])
                                if bench.get("status") == "completed" and "monitoring" in bench)
    if monitoring_counts:
        summary_parts.extend(f"{monitoring_counts[status]} monitoring {status}" for status in
                             ("completed", "pending", "failed") if monitoring_counts[status])
    status_line = '<span class="separator">·</span>'.join(summary_parts)
    running_line = (f'<p class="campaign-running">Now running: {html.escape("; ".join(running))}</p>'
                    if running else "")
    return (f'<div class="campaign-status">{status_line}'
            f'<time class="campaign-updated">Updated {updated}</time></div>' + running_line +
            '<details id="campaign-progress" class="campaign-detail"><summary>Campaign progress</summary>'
            "<table><thead><tr><th>Overlay</th><th>Tool</th><th>Sample</th><th>Status</th></tr></thead><tbody>"
            + "".join(rows) + "</tbody></table></details>")


def _sample_input_digests(sample: Path) -> dict[str, str]:
    """Digests of the sample files the Grafana exporter reads as inputs.

    dashboard.html is deliberately excluded: it is the export's output, and
    a locally generated dashboard must not change the export identity.
    """
    files = {}
    for filename in AIPERF_SAMPLE_FILES:
        if filename == "dashboard.html":
            continue
        path = sample / filename
        if path.is_file():
            files[filename] = hashlib.sha256(path.read_bytes()).hexdigest()
    return files


def preview_local(config: dict[str, Any], output: Path, *, pod_name: str,
                  auto_refresh: bool = False, fingerprints: dict[str, str] | None = None,
                  sample_dirs: set[tuple[str, str]] | None = None,
                  state: dict[str, Any] | None = None) -> int:
    """Render active and completed work into one portable campaign HTML file.

    Samples are cached persistently at output/aiperf-agentx/<run_id>/<sample>
    — the same layout the final download uses — so a refresh only fetches
    what changed since the last one. With the watch's fingerprints and state,
    monitoring exports are retried only while they are incomplete, and the
    report is re-rendered only when its inputs actually changed.
    """
    campaign_dir = output.resolve() / "campaigns" / config["id"]
    saved_config = campaign_dir / "campaign.json"
    if not saved_config.is_file():
        raise ValueError(f"{campaign_dir} does not match this campaign configuration")
    assert_saved_config(campaign_dir, config)
    summary = json.loads((campaign_dir / "summary.json").read_text())
    if summary["status"] != "running":
        print(f"Campaign is {summary['status']}; use its final report if available", flush=True)
        return 0
    namespace = config["namespace"]
    labels = {}
    case_images = {}
    for variant in sweep_variants(config):
        for overlay in config["overlays"]:
            name = f"{variant['name']}-{overlay['name']}" if variant else overlay["name"]
            for run_id in tool_run_ids(config, name, "aiperf"):
                labels[run_id] = name
                if variant and "image" in variant:
                    case_images[run_id] = variant["image"]
    if fingerprints is not None:
        paths = sorted(Path(path) for path in fingerprints
                       if Path(path).name == "profile_export_aiperf.json"
                       and Path(path).parent.parent.name in labels)
        started = {entry for entry in (sample_dirs or set()) if entry[0] in labels}
    else:
        remote_root = "/workload/aiperf-agentx"
        if kube(namespace, "exec", pod_name, "--", "test", "-d", remote_root, check=False).returncode == 0:
            listing = kube(namespace, "exec", pod_name, "--", "find", remote_root,
                           "-mindepth", "3", "-maxdepth", "3", "-type", "f",
                           "-name", "profile_export_aiperf.json").stdout
            directories = kube(namespace, "exec", pod_name, "--", "find", remote_root,
                               "-mindepth", "2", "-maxdepth", "2", "-type", "d").stdout
        else:
            listing = directories = ""
        paths = []
        for line in listing.splitlines():
            path = Path(line)
            if path.parent.parent.name in labels and path.name == "profile_export_aiperf.json":
                paths.append(path)
        started = {(path.parent.name, path.name) for line in directories.splitlines()
                   if (path := Path(line)).parent.name in labels}
    for record in summary.get("overlays", []):
        folder = campaign_dir / record["name"]
        submission = folder / "nyann-submit.log"
        if not submission.is_file():
            continue
        match = JOB_LINE.search(submission.read_text())
        if match is None:
            continue
        # The runner persists nyann-job.log when the bench completes; from
        # then on it is the durable source, and the live refetch — which
        # needs the Job object to still exist — is skipped.
        nyann_finished = any(bench.get("tool") == "nyann"
                             and bench.get("status") in {"completed", "failed", "skipped"}
                             for bench in record.get("benchmarks", []))
        if nyann_finished and (folder / "nyann-job.log").is_file():
            continue
        logs = kube(namespace, "logs", f"job/{match.group(1)}", check=False)
        if logs.returncode == 0:
            (folder / "nyann-live.log").write_text(logs.stdout)
    preview = campaign_dir / "preview"
    preview.mkdir(exist_ok=True)
    # Persistent sample cache in the final download's layout, so the closing
    # download verifies and reuses whatever the preview already fetched.
    aiperf_root = output.resolve() / "aiperf-agentx"
    # A profiled load's e2e numbers are not benchmark evidence: its samples
    # still download and count toward progress, but never render.
    profiled_run_ids = {run_id for run_id in labels
                        if any(f"-vllm-profile-{role}-" in run_id and run_id.endswith("-aiperf")
                               for role in PROFILE_ROLES)}
    runs = []
    step = time.monotonic()
    for path in sorted(paths):
        run_id = path.parent.parent.name
        recorded = (state.setdefault("samples", {})
                    .setdefault(f"{run_id}/{path.parent.name}", {"files": {}, "monitoring": "incomplete"})
                    ["files"] if state is not None else None)
        try:
            sample = copy_aiperf_sample(namespace, pod_name, path, aiperf_root / run_id,
                                        digests=fingerprints, recorded=recorded)
        except RuntimeError as exc:
            print(f"Skipping unfinished or unavailable preview sample {path.parent}: {exc}", flush=True)
            continue
        data = AIPERF_REPORT.run_data(sample)
        if data is None or not data["profile"]:
            continue  # The writer may still be finishing this sample.
        if run_id in profiled_run_ids:
            continue
        data["metadata"].update({"campaign_label": labels[run_id],
                                 "vllm_image": case_images.get(run_id)
                                               or config.get("vllm_image", "")})
        runs.append(data)
    print(f"[{datetime.now():%H:%M:%S}] read {len(runs)} AIPerf sample(s) "
          f"{time.monotonic() - step:.0f}s", flush=True)
    monitoring = config.get("monitoring")
    missing_monitoring = []
    monitoring_errors = []
    if monitoring and runs:
        print(f"[{datetime.now():%H:%M:%S}] exporting Grafana dashboards for "
              f"{len(runs)} sample(s)", flush=True)
        step = time.monotonic()
        run_datas: dict[str, list[dict[str, Any]]] = {}
        for data in runs:
            run_datas.setdefault(data["directory"].parent.name, []).append(data)
        with grafana_connection(monitoring) as (url, auth):
            for run_id, datas in run_datas.items():
                # One run's failure (a missing submit log, a Grafana blip)
                # marks that run's monitoring failed for this tick; the rest
                # of the refresh and every other run continue, and the run is
                # retried on the next tick.
                try:
                    folder = campaign_dir / labels[run_id]
                    stem = run_id.removeprefix(f"{config['id']}-{labels[run_id]}-")
                    submission = (folder / f"{stem}-submit.log").read_text()
                    match = JOB_LINE.search(submission)
                    if match is None:
                        raise RuntimeError(f"Missing AIPerf Job name for {run_id}")
                    pods = json.loads((folder / "serving-pods.json").read_text())["items"]
                    names = [item["metadata"]["name"] for item in pods]
                    run_root = aiperf_root / run_id
                    # The runner persists the AIPerf Job log beside the
                    # samples once the bench finishes; fetch it when it is
                    # new, and fall back to the Job object while it exists.
                    remote_log = f"/workload/aiperf-agentx/{run_id}/aiperf-job.log"
                    if fingerprints is not None and fingerprints.get(remote_log):
                        digest = fingerprints[remote_log]
                        recorded_logs = state.setdefault("job_logs", {}) if state is not None else {}
                        if (recorded_logs.get(run_id) != digest
                                or not (run_root / "aiperf-job.log").is_file()):
                            TRANSFER.download_file(namespace, pod_name, remote_log,
                                                   run_root / "aiperf-job.log")
                            recorded_logs[run_id] = digest
                    marker_path = run_root / MONITORING_MARKER
                    identity = {"job": match.group(1), "pods": names,
                                "dashboard_uid": monitoring["dashboard_uid"],
                                "files": {data["directory"].name: _sample_input_digests(data["directory"])
                                          for data in datas}}
                    marker = json.loads(marker_path.read_text()) if marker_path.is_file() else None
                    outcomes = (marker.get("samples", {})
                                if marker and marker.get("identity") == identity else {})
                    # Retry only samples with no dashboard, one exported
                    # against different inputs, or one that still shows no
                    # vLLM series — series can keep appearing in Prometheus
                    # after the benchmark finished.
                    pending = [data for data in datas
                               if outcomes.get(data["directory"].name) != "ok"
                               or not (data["directory"] / "dashboard.html").is_file()]
                    if pending:
                        log_path = run_root / "aiperf-job.log"
                        if not log_path.is_file():
                            fetched = kube(namespace, "logs", f"job/{match.group(1)}",
                                           "--timestamps=true", check=False)
                            if fetched.returncode:
                                raise RuntimeError(f"could not fetch the AIPerf Job log: "
                                                   f"{fetched.stderr.strip()}")
                            log_path = run_root / ".aiperf-live.log"
                            log_path.write_text(fetched.stdout)
                        env, command = grafana_export_command(url, auth, monitoring)
                        command += ["--aiperf-log", str(log_path),
                                    "--pod-regex", "|".join(re.escape(name) for name in names),
                                    "--metrics-namespace", namespace,
                                    "results", *(str(data["directory"]) for data in pending),
                                    "--pad", "0"]
                        call(command, env=env, timeout=GRAFANA_EXPORT_SECONDS)
                    for data in datas:
                        dashboard = data["directory"] / "dashboard.html"
                        if not dashboard.is_file():
                            raise RuntimeError(f"Grafana export did not create {dashboard}")
                        page = dashboard.read_text()
                        panels_match = re.search(r"const panels = ({.*?});\s*\n\s*const rows", page, re.DOTALL)
                        if panels_match is None:
                            raise RuntimeError(f"Grafana export has no panel data: {dashboard}")
                        panels = json.loads(panels_match.group(1))
                        has_vllm_data = any(
                            "vllm:" in query.get("expr", "") and
                            any(series.get("values") for series in query.get("series", []))
                            for panel in panels.values() for query in panel.get("queries", [])
                        )
                        if has_vllm_data:
                            data["dashboard"] = page.encode()
                            outcomes[data["directory"].name] = "ok"
                        else:
                            data["dashboard"] = None
                            outcomes[data["directory"].name] = "no-vllm-data"
                            missing_monitoring.append(data["directory"].name)
                    marker_path.write_text(
                        json.dumps({"identity": identity, "samples": outcomes}, indent=2) + "\n")
                    if state is not None:
                        for data in datas:
                            key = f"{run_id}/{data['directory'].name}"
                            state.setdefault("samples", {}).setdefault(key, {})["monitoring"] = (
                                "complete" if outcomes.get(data["directory"].name) == "ok"
                                else "incomplete")
                except Exception as exc:
                    for data in datas:
                        data["dashboard"] = None
                    monitoring_errors.append(f"{labels.get(run_id, run_id)}: {exc}")
                    if state is not None:
                        for data in datas:
                            state.setdefault("samples", {}).setdefault(
                                f"{run_id}/{data['directory'].name}", {})["monitoring"] = "failed"
        print(f"[{datetime.now():%H:%M:%S}] Grafana exports done "
              f"{time.monotonic() - step:.0f}s", flush=True)
    nyann_specs = [bench for bench in config["benchmarks"] if bench["tool"] == "nyann"]
    missing_nyann_metrics = []
    if nyann_specs:
        spec = nyann_specs[0]
        for record in summary.get("overlays", []):
            nyann_result = next((bench for bench in record.get("benchmarks", [])
                                 if bench.get("tool") == "nyann" and bench.get("measurements")), None)
            if nyann_result is None:
                live_log = campaign_dir / record["name"] / "nyann-live.log"
                if not live_log.is_file():
                    continue
                measurements = nyann_live_measurements(live_log.read_text(errors="replace"),
                                                        spec["concurrencies"], spec["duration_seconds"])
                if not measurements:
                    continue
                nyann_result = {"tool": "nyann", "measurements": measurements}
            folder = campaign_dir / record["name"]
            # A completed bench reads the persisted Job log, the durable
            # source once the cluster reclaims the Job object; a running one
            # reads the live capture.
            if nyann_result.get("status") == "completed" and (folder / "nyann-job.log").is_file():
                log_path = folder / "nyann-job.log"
            else:
                log_path = folder / "nyann-live.log"
                if not log_path.is_file():
                    log_path = folder / "nyann-job.log"
            if log_path.is_file():
                log = log_path.read_text(errors="replace")
                try:
                    files = copy_nyann_request_files(
                        config, pod_name, record, campaign_dir,
                        stable=nyann_result.get("status") == "completed",
                        remote_digests=fingerprints,
                        recorded=(state.setdefault("nyann_requests", {})
                                  .setdefault(record["name"], {}) if state is not None else None))
                    enrich_nyann_request_metrics(nyann_result["measurements"], log,
                                                 spec["concurrencies"], spec["duration_seconds"], files)
                except Exception as exc:
                    missing_nyann_metrics.append(f"{record['name']}: {exc}")
            if not all("time_per_output_token" in item["metrics"]
                       for item in nyann_result["measurements"]):
                missing_nyann_metrics.append(f"{record['name']}: TPOT waits for complete request records")
            if monitoring:
                try:
                    if not log_path.is_file():
                        raise RuntimeError("Nyann Job log is unavailable")
                    pods_file = folder / "serving-pods.json"
                    if pods_file.is_file():
                        pods = [item["metadata"]["name"] for item in json.loads(pods_file.read_text())["items"]]
                    else:
                        pods = record.get("serving_pods", [])
                    export_nyann_monitoring(config, folder, pods, nyann_result["measurements"],
                                            log_path.read_text(errors="replace"), spec)
                except Exception as exc:
                    missing_monitoring.append(f"{record['name']} Nyann: {exc}")
            runs.extend(nyann_chart_runs(campaign_dir, summary, record, nyann_result))
    lm_eval_specs = [bench for bench in config["benchmarks"] if bench["tool"] == "lm-eval"]
    lm_eval_entries: list[tuple[str, list[dict[str, Any]]]] = []
    lm_eval_completed: set[tuple[str, str]] = set()
    lm_eval_started: set[tuple[str, str]] = set()
    if lm_eval_specs:
        spec = lm_eval_specs[0]
        lm_eval_labels = {f"{config['id']}-{name}-lm-eval": name for name in case_names(config)}
        if fingerprints is not None:
            lm_eval_files = sorted(Path(path) for path in fingerprints
                                   if len(Path(path).parts) > 5
                                   and Path(path).parts[2] == "lm-eval-agentx"
                                   and Path(path).parts[3] in lm_eval_labels)
            lm_eval_started = {entry for entry in (sample_dirs or set()) if entry[0] in lm_eval_labels}
        else:
            if kube(namespace, "exec", pod_name, "--", "test", "-d", "/workload/lm-eval-agentx",
                    check=False).returncode == 0:
                listing = kube(namespace, "exec", pod_name, "--", "sh", "-c",
                               'find /workload/lm-eval-agentx -mindepth 3 -maxdepth 4 -type f '
                               '\\( -name benchmark-metadata.json -o -name "results_*.json" \\)').stdout
            else:
                listing = ""
            lm_eval_files = sorted({path for line in listing.splitlines()
                                    if (path := Path(line)).parts[2:3] == ("lm-eval-agentx",)
                                    and path.parts[3] in lm_eval_labels})
            lm_eval_started = {(path.parts[3], path.parts[4]) for path in lm_eval_files}
        lm_eval_root = output.resolve() / "lm-eval-agentx"
        for path in lm_eval_files:
            run_id, sample = path.parts[3], path.parts[4]
            relative = Path(*path.parts[4:])
            recorded = (state.setdefault("lm_eval_samples", {})
                        .setdefault(f"{run_id}/{sample}", {}) if state is not None else None)
            digest = fingerprints.get(str(path)) if fingerprints is not None else None
            target = lm_eval_root / run_id / relative
            if recorded is not None and digest is not None and recorded.get(str(relative)) == digest \
                    and target.is_file():
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            TRANSFER.download_file(namespace, pod_name, str(path), target)
            if recorded is not None and digest is not None:
                recorded[str(relative)] = digest
        for record in summary.get("overlays", []):
            run_id = f"{config['id']}-{record['name']}-lm-eval"
            artifact = lm_eval_root / run_id
            if not artifact.is_dir():
                continue
            measurements = []
            for concurrency, sample in zip(spec["concurrencies"], sample_names(spec["concurrencies"])):
                if not (artifact / sample / "benchmark-metadata.json").is_file():
                    continue
                try:
                    measurements.append(lm_eval_sample_measurement(artifact / sample, run_id, sample,
                                                                   concurrency, spec["tasks"]))
                except (RuntimeError, OSError, json.JSONDecodeError):
                    continue  # The writer may still be finishing this sample.
            if not measurements:
                continue
            lm_eval_completed.update((run_id, item["sample"]) for item in measurements)
            lm_eval_entries.append((record["name"], measurements))
            if monitoring:
                try:
                    pods_file = campaign_dir / record["name"] / "serving-pods.json"
                    if pods_file.is_file():
                        pods = [item["metadata"]["name"] for item in json.loads(pods_file.read_text())["items"]]
                    else:
                        pods = record.get("serving_pods", [])
                    export_lm_eval_monitoring(config, campaign_dir / record["name"], pods, measurements)
                except Exception as exc:
                    missing_monitoring.append(f"{record['name']} lm-eval: {exc}")
    completed = ({(path.parent.parent.name, path.parent.name) for path in paths}) | lm_eval_completed
    progress = preview_progress(config, campaign_dir, summary, completed, started | lm_eval_started)
    notice = progress
    tool_sections = campaign_tool_sections(
        config, campaign_dir, summary.get("overlays", []), runs,
        lm_eval_results_section(lm_eval_entries))
    if missing_nyann_metrics:
        notice += ('<p class="campaign-note">' + html.escape("; ".join(missing_nyann_metrics)) + '</p>')
    if missing_monitoring:
        samples = ", ".join(html.escape(name) for name in missing_monitoring)
        notice += (f'<p class="campaign-note">{samples}: no vLLM monitoring was recorded. '
                   'Available GPU series still appear in the overlay.</p>')
    if monitoring_errors:
        notice += ('<p class="campaign-note">Grafana export failed, retrying on the next refresh: '
                   + html.escape("; ".join(monitoring_errors)) + '</p>')
    # Re-render only when the render inputs changed. The "Updated" timestamp
    # is the only part of the notice that differs between unchanged ticks, so
    # it is normalized out of the fingerprint; a skipped render keeps the
    # previous page (and its timestamp) exactly as it was.
    summary_digest = hashlib.sha256(
        json.dumps(summary, sort_keys=True, default=str).encode()).hexdigest()
    stable_notice = re.sub(r'<time class="campaign-updated">[^<]*</time>', "", notice)
    render_digest = hashlib.sha256(json.dumps(
        {"summary": summary_digest, "notice": stable_notice, "tools": tool_sections,
         "runs": [{**{key: value for key, value in data.items() if key != "dashboard"},
                   "dashboard": (hashlib.sha256(data["dashboard"]).hexdigest()
                                 if data.get("dashboard") else None)}
                  for data in runs]},
        sort_keys=True, default=str).encode()).hexdigest()
    if state is None or state.get("render") != render_digest or not (preview / "index.html").is_file():
        with tempfile.TemporaryDirectory(prefix=".render-", dir=preview) as scratch:
            render = Path(scratch)
            if runs:
                AIPERF_REPORT.write_index_from_runs(render, runs, extra_html=notice,
                                                    model_label=f"Campaign {config['id']}",
                                                    save_monitoring_overlay=False,
                                                    compact_header=True, logs_root=campaign_dir,
                                                    tool_sections=tool_sections)
                page = (render / "index.html").read_text()
            else:
                chrome, body = AIPERF_REPORT.campaign_tabs(tool_sections)
                page = AIPERF_REPORT.document(
                    f"Campaign {config['id']}",
                    f'<div class="campaign-titlebar"><h1>Campaign {html.escape(config["id"])}</h1>{chrome}</div>'
                    '<section class="campaign-overview">' + notice + body + '</section>')
                page = AIPERF_REPORT.insert_before_close(page, '</head>', AIPERF_REPORT.preview_header_css())
        if auto_refresh:
            # Matches the watch's 60 s tick so the page reloads right after
            # the next refresh lands.
            page = AIPERF_REPORT.insert_before_close(
                page, "</body>", "<script>setTimeout(() => location.reload(), 60000);</script>")
        staged = preview / ".index.html.tmp"
        staged.write_text(page)
        staged.replace(preview / "index.html")
        if state is not None:
            state["render"] = render_digest
    print(f"Preview: {preview / 'index.html'} ({len(runs)} completed samples)", flush=True)
    return 0


def format_elapsed(seconds: float) -> str:
    """Compact elapsed time for status lines: 45s, 12m, 2h07m, 3d2h."""
    seconds = int(seconds)
    if seconds < 60:
        return f"{seconds}s"
    minutes, _ = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes}m"
    hours, minutes = divmod(minutes, 60)
    if hours < 24:
        return f"{hours}h{minutes:02d}m"
    days, hours = divmod(hours, 24)
    return f"{days}d{hours}h"


def watch_progress(summary: dict[str, Any]) -> str:
    """One-line campaign progress for the watch loop's per-tick status."""
    statuses = Counter(record.get("status", "pending") for record in summary.get("overlays", []))
    planned = summary.get("planned_deployments")
    finished = statuses["completed"]
    parts = [f"{finished}/{planned} cases finished" if planned else f"{finished} cases finished"]
    if statuses["failed"]:
        parts.append(f"{statuses['failed']} failed")
    if statuses["running"]:
        parts.append(f"{statuses['running']} running")
    started = summary.get("started_at")
    if started:
        try:
            up = datetime.now(timezone.utc) - datetime.fromisoformat(started.replace("Z", "+00:00"))
        except ValueError:
            up = None
        if up is not None and up.total_seconds() >= 0:
            parts.append(f"up {format_elapsed(up.total_seconds())}")
    return ", ".join(parts)


def watch_cluster(config: dict[str, Any], output: Path, destination: Path | None = None,
                  config_path: Path | None = None) -> int:
    """Follow a cluster campaign until it finishes, refreshing its preview.

    The campaign itself is unaffected by this laptop: a disconnect only stops
    the watching. Refresh failures (Wi-Fi blips, pod churn) retry after 60 s.
    A campaign that is still waiting for the one-slot campaign queue reports
    that it has not started yet instead of erroring. Exits 0 when the
    campaign completed, 1 when it failed or was killed, 130 on Ctrl-C.

    One helper Pod serves every tick (recreated if it disappears) and the
    final download, instead of a create-and-delete pair per refresh. Every
    kubectl call is bounded, so a wedged connection surfaces as a retryable
    failure instead of a silent hang, and every tick prints a timestamped
    status line.
    """
    namespace, campaign_id = config["namespace"], config["id"]
    job_name = f"campaign-{campaign_id}"
    campaign_dir = output.resolve() / "campaigns" / config["id"]
    shown = display_path(config_path.resolve()) if config_path is not None else None
    stale_since: float | None = None
    queued_since: float | None = None
    queue_hint_shown = False
    failures = 0
    session = HelperPodSession(config)
    print(f"Watching campaign {campaign_id}; refreshing every 60s (Ctrl-C to detach)", flush=True)
    print(f"  preview  {display_path(campaign_dir / 'preview' / 'index.html')} "
          "(rewritten every refresh; open it in a browser)", flush=True)
    if shown is not None:
        print(f"  logs     just campaign-logs {shown} (in another terminal)", flush=True)
    try:
        while True:
            try:
                # A stopped Job object disappears before its Pods finish
                # terminating, so a missing Job is only fatal once the whole
                # stop window has clearly passed without a final summary.
                # The runner-Job check and the transfer-Pod lookup are
                # independent, so they share one round-trip's wait.
                step = time.monotonic()
                outcome: dict[str, Any] = {}
                pod_in_use = False

                def check_job() -> None:
                    try:
                        outcome["job"] = kube(namespace, "get", "job", job_name,
                                              "--ignore-not-found", "-o", "name",
                                              check=False, timeout=WATCH_KUBECTL_SECONDS)
                    except BaseException as exc:
                        outcome["error"] = exc

                checker = threading.Thread(target=check_job, daemon=True)
                checker.start()
                pod_name = session.ensure()
                checker.join()
                if "error" in outcome:
                    raise outcome["error"]
                job = outcome["job"]
                print(f"[{datetime.now():%H:%M:%S}] runner Job check and transfer Pod "
                      f"{pod_name} ready {time.monotonic() - step:.0f}s", flush=True)
                if job.returncode == 0 and not job.stdout.strip():
                    stale_since = stale_since or time.monotonic()
                    if time.monotonic() - stale_since > config["cleanup_timeout_seconds"] + 300:
                        print(f"Campaign {campaign_id} was killed during cleanup; no final summary "
                              "was written", file=sys.stderr, flush=True)
                        return 1
                else:
                    stale_since = None
                pod_in_use = True
                summary = fetch_running_cluster_state(config, output, pod_name,
                                                      auto_refresh=True)
                failures = 0
                queued_since = None
                queue_hint_shown = False
                if summary["status"] != "running":
                    print(f"Campaign {campaign_id} {summary['status']}; downloading the final "
                          "report and artifacts (large campaigns take minutes)", flush=True)
                    download_cluster_report(config, output, destination, pod_name=session.ensure())
                    return 0 if summary["status"] == "completed" else 1
                print(f"[{datetime.now():%H:%M:%S}] {watch_progress(summary)}", flush=True)
            except CampaignNotStarted:
                if queued_since is None:
                    queued_since = time.monotonic()
                waited = time.monotonic() - queued_since
                line = (f"[{datetime.now():%H:%M:%S}] not started yet "
                        f"(queued {format_elapsed(waited)}); campaigns run one at a time")
                if waited > 600 and not queue_hint_shown:
                    queue_hint_shown = True
                    line += (f"; to see what is ahead of it: "
                             f"kubectl -n {namespace} get workloads.kueue.x-k8s.io")
                print(line, flush=True)
            except CampaignNotFound as exc:
                print(str(exc), file=sys.stderr, flush=True)
                return 1
            except (RuntimeError, OSError, json.JSONDecodeError, subprocess.TimeoutExpired) as exc:
                failures += 1
                # A failed transfer may mean the Pod is gone; re-resolving costs
                # one lookup and keeps a vanished Pod from failing every tick. A
                # tick that never reached the transfer keeps its name: a create
                # whose response was lost may still have committed, and the next
                # tick adopts that Pod instead of deleting it behind itself.
                if pod_in_use:
                    session.forget_if_gone()
                print(f"[{datetime.now():%H:%M:%S}] refresh failed ({failures} in a row), "
                      f"retrying in 60s: {exc}", file=sys.stderr, flush=True)
                if failures == 3:
                    print("  the campaign itself keeps running in the cluster regardless",
                          file=sys.stderr, flush=True)
                    print(f"  reachability check: kubectl -n {namespace} get pods",
                          file=sys.stderr, flush=True)
                    if shown is not None:
                        print(f"  campaign logs:      just campaign-logs {shown}",
                              file=sys.stderr, flush=True)
                    print("  to detach:          Ctrl-C; rerun campaign-watch to resume",
                          file=sys.stderr, flush=True)
            time.sleep(60)
    except KeyboardInterrupt:
        print(f"Detached from campaign {campaign_id}; it keeps running in the cluster", flush=True)
        return 130
    finally:
        session.close()


def download_latest_local(config: dict[str, Any], output: Path, destination: Path | None = None) -> Path:
    """Save the latest self-contained campaign HTML in one command."""
    campaign_dir = output.resolve() / "campaigns" / config["id"]
    saved_config = campaign_dir / "campaign.json"
    if not saved_config.is_file():
        raise ValueError(f"No campaign at {campaign_dir}")
    assert_saved_config(campaign_dir, config)
    status = json.loads((campaign_dir / "summary.json").read_text())["status"]
    preview = campaign_dir / "preview" / "index.html"
    final = campaign_dir / "index.html"
    source = final if status != "running" and final.is_file() else preview
    if not source.is_file():
        raise RuntimeError(f"No report is available for campaign {config['id']} ({status})")
    destination = (destination or Path.home() / "Downloads" / f"{config['id']}-latest.html").expanduser()
    if destination.is_dir():
        destination /= f"{config['id']}-latest.html"
    destination = destination.resolve()
    if destination != source.resolve():
        destination.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(prefix=f".{destination.name}.", dir=destination.parent,
                                         delete=False) as temporary:
            staged = Path(temporary.name)
        try:
            shutil.copyfile(source, staged)
            staged.replace(destination)
        finally:
            staged.unlink(missing_ok=True)
    print(f"Downloaded latest report: {destination} (campaign {status})")
    return destination


def report_local(config: dict[str, Any], output: Path) -> int:
    """Backfill Grafana dashboards and regenerate a finished local campaign report."""
    campaign_dir = output.resolve() / "campaigns" / config["id"]
    saved_config = campaign_dir / "campaign.json"
    if not saved_config.is_file():
        raise ValueError(f"{campaign_dir} does not match this campaign configuration")
    assert_saved_config(campaign_dir, config)
    summary = json.loads((campaign_dir / "summary.json").read_text())
    if summary["status"] == "running":
        raise ValueError("campaign is still running; use watch-cluster until it finishes")
    summary.setdefault("source_ref", config["source"]["ref"])
    summary.setdefault("planned_deployments", len(config["overlays"]) * len(sweep_variants(config)))
    nyann_spec = next((bench for bench in config["benchmarks"] if bench["tool"] == "nyann"), None)
    if nyann_spec:
        for record in summary["overlays"]:
            folder = campaign_dir / record["name"]
            log_path = folder / "nyann-job.log"
            if not log_path.is_file():
                continue
            log = log_path.read_text(errors="replace")
            files = sorted((folder / "nyann-requests").glob("requests_*.jsonl"))
            for bench in record.get("benchmarks", []):
                if bench.get("tool") == "nyann" and bench.get("measurements"):
                    if bench.get("status") == "completed":
                        bench["measurements"] = nyann_measurements(log, nyann_spec["concurrencies"])
                    enrich_nyann_request_metrics(bench["measurements"], log,
                                                 nyann_spec["concurrencies"], nyann_spec["duration_seconds"], files)
    if "monitoring" in config:
        for record in summary["overlays"]:
            for bench in record.get("benchmarks", []):
                if not bench.get("measurements") or bench.get("monitoring") == "completed":
                    continue
                try:
                    if bench.get("tool") == "aiperf":
                        artifact = Path(bench["artifacts"])
                        log_path = artifact / "aiperf-job.log"
                        if not log_path.is_file():
                            # Campaigns run before the log was persisted
                            # pre-teardown can still backfill it from the
                            # surviving benchmark Job.
                            log_path.write_text(kube(config["namespace"], "logs", f"job/{bench['job']}",
                                                     "--timestamps=true").stdout)
                        export_campaign_monitoring(config, artifact, record.get("serving_pods", []),
                                                   bench["measurements"])
                    elif bench.get("tool") == "nyann" and nyann_spec:
                        folder = campaign_dir / record["name"]
                        log_path = folder / "nyann-job.log"
                        export_nyann_monitoring(config, folder, record["serving_pods"],
                                                bench["measurements"], log_path.read_text(errors="replace"),
                                                bench if "concurrencies" in bench else nyann_spec)
                    elif bench.get("tool") == "lm-eval":
                        export_lm_eval_monitoring(config, campaign_dir / record["name"],
                                                  record["serving_pods"], bench["measurements"])
                    bench["monitoring"] = "completed"
                except Exception as exc:
                    bench["monitoring"] = "failed"
                    bench["monitoring_error"] = f"Grafana export failed: {exc}"
    write_summary(campaign_dir, summary)
    write_final_report(campaign_dir, summary)
    print(f"Final report: {campaign_dir / 'index.html'}")
    return 0


def campaign_source_bundle() -> bytes:
    """Bundle the checked-out campaign implementation for an in-cluster Job.

    The bytes are a pure function of file contents: tar member metadata and
    the gzip header are zeroed, because provenance records this digest.
    """
    archive = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w") as bundle:
        for name in CAMPAIGN_SOURCE_FILES:
            source = ROOT / name
            if not source.is_file():
                raise RuntimeError(f"Campaign source file is missing: {source}")
            info = bundle.gettarinfo(source, arcname=name)
            info.uid = info.gid = 0
            info.uname = info.gname = ""
            info.mtime = 0
            info.mode = 0o644
            with source.open("rb") as content:
                bundle.addfile(info, content)
    packed = io.BytesIO()
    with gzip.GzipFile(fileobj=packed, mode="wb", mtime=0) as compressor:
        compressor.write(archive.getvalue())
    return packed.getvalue()


def campaign_job_objects(config: dict[str, Any], image: str, service_account: str,
                          principal: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """The ConfigMap + Job pair a campaign submission creates."""
    namespace, campaign_id = config["namespace"], config["id"]
    required_name(service_account, "service_account")
    if not image or any(char.isspace() for char in image):
        raise ValueError("image must be a container image reference")
    configmap_name = f"campaign-{campaign_id}"
    if len(configmap_name) > 63:
        raise ValueError("campaign ID is too long for Kubernetes resource names")
    bundle = campaign_source_bundle()
    digest = hashlib.sha256(bundle).hexdigest()
    configmap = {"apiVersion": "v1", "kind": "ConfigMap",
                 "metadata": {"name": configmap_name, "namespace": namespace,
                              "labels": {CAMPAIGN_ID_LABEL: campaign_id}},
                 "data": {"campaign.json": json.dumps(config)},
                 "binaryData": {"source.tar.gz": base64.b64encode(bundle).decode()}}
    configmap["metadata"]["annotations"] = {SOURCE_SHA_ANNOTATION: digest}
    # Kubernetes rejects a ConfigMap object over 1 MiB; the margin absorbs
    # the metadata the API server adds.
    if len(json.dumps(configmap).encode()) >= 1_000_000:
        raise ValueError("Campaign source bundle exceeds the safe ConfigMap size")
    if config["admission"] == "direct":
        job_labels = {"app.kubernetes.io/name": "benchmark-campaign"}
        suspended = False
    else:
        job_labels = {"kueue.x-k8s.io/queue-name": config["campaign_queue"],
                      "app.kubernetes.io/name": "benchmark-campaign"}
        suspended = True
    job_labels[CAMPAIGN_ID_LABEL] = campaign_id
    job = {"apiVersion": "batch/v1", "kind": "Job", "metadata": {"name": configmap_name, "namespace": namespace,
           "annotations": {"benchmark.llm-d.ai/principal": principal, SOURCE_SHA_ANNOTATION: digest},
           "labels": job_labels},
           "spec": {"suspend": suspended, "backoffLimit": 0, "template": {"spec": {"restartPolicy": "Never",
           # Give the SIGTERM handler the full cleanup window before SIGKILL.
           "terminationGracePeriodSeconds": config["cleanup_timeout_seconds"] + 60,
           "serviceAccountName": service_account, "containers": [{"name": "runner", "image": image,
           "command": ["python3", "/workspace/campaign/run.py", "run", "/campaign/campaign.json"],
           "resources": {"requests": {"cpu": "4", "memory": "32Gi", "ephemeral-storage": "1Gi"},
                         "limits": {"cpu": "4", "memory": "32Gi", "ephemeral-storage": "4Gi"}},
           "volumeMounts": [{"name": "config", "mountPath": "/campaign", "readOnly": True},
                            {"name": "results", "mountPath": "/workload"},
                            {"name": "source", "mountPath": "/workspace/campaign"}]}],
           "initContainers": [{"name": "unpack-source", "image": image,
                               "command": ["sh", "-c", "tar -xzf /campaign/source.tar.gz -C /workspace/campaign"],
                               "volumeMounts": [{"name": "config", "mountPath": "/campaign", "readOnly": True},
                                                {"name": "source", "mountPath": "/workspace/campaign"}]}],
           "volumes": [{"name": "config", "configMap": {"name": configmap_name}},
                       {"name": "results", "persistentVolumeClaim": {"claimName": config["results_pvc"]}},
                       {"name": "source", "emptyDir": {}}]}}}}
    runner_env = [{"name": "CAMPAIGN_PRINCIPAL", "value": principal}]
    if "grafana_url" in config.get("monitoring", {}):
        # Remote Grafana takes credentials from a Secret in the campaign
        # namespace; the in-cluster service reads its own Secret at run time.
        secret = config["monitoring"]["auth_secret"]
        runner_env += [
            {"name": "CAMPAIGN_GRAFANA_USER", "valueFrom": {"secretKeyRef": {"name": secret, "key": "admin-user"}}},
            {"name": "CAMPAIGN_GRAFANA_PASSWORD", "valueFrom": {"secretKeyRef": {"name": secret, "key": "admin-password"}}},
        ]
    job["spec"]["template"]["spec"]["containers"][0]["env"] = runner_env
    # The runner writes the results PVC, which mounts read-only on some nodes.
    if config.get("job_node_selector"):
        job["spec"]["template"]["spec"]["nodeSelector"] = dict(config["job_node_selector"])
    if config.get("excluded_nodes"):
        exclusion_affinity(job["spec"]["template"]["spec"], config["excluded_nodes"])
    # SCC-gated clusters refuse root Jobs; the UID's PVC writes come from the
    # fsGroup the SCC injects, never from file ownership.
    if config.get("job_run_as_user"):
        job["spec"]["template"]["spec"]["securityContext"] = {"runAsUser": config["job_run_as_user"]}
    if "router" in config:
        runner = job["spec"]["template"]["spec"]["containers"][0]
        runner["env"] = [{"name": "PATH",
                          "value": "/tools:/opt/venv/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"}
                         ] + runner.get("env", [])
        runner["volumeMounts"].append({"name": "tools", "mountPath": "/tools", "readOnly": True})
        job["spec"]["template"]["spec"]["initContainers"].append({
            "name": "ensure-helm", "image": image,
            "command": ["sh", "-c",
                        f'case "$(helm version --short 2>/dev/null)" in {HELM_VERSION}*) exit 0;; esac; '
                        f'case "$(uname -m)" in '
                        f'x86_64) a=amd64; s={HELM_SHA256["amd64"]};; '
                        f'aarch64) a=arm64; s={HELM_SHA256["arm64"]};; '
                        f'*) echo "unsupported arch" >&2; exit 1;; esac; '
                        f'curl -fsSL -o /tmp/helm.tar.gz "https://get.helm.sh/helm-{HELM_VERSION}-linux-$a.tar.gz" && '
                        f'echo "$s  /tmp/helm.tar.gz" | sha256sum -c - && '
                        f'tar -xzf /tmp/helm.tar.gz -C /tools --strip-components=1 "linux-$a/helm"'],
            "volumeMounts": [{"name": "tools", "mountPath": "/tools"}]})
        job["spec"]["template"]["spec"]["volumes"].append({"name": "tools", "emptyDir": {}})
    return configmap, job


def submit(config: dict[str, Any], image: str, service_account: str, *,
           config_path: Path | None = None, principal: str | None = None) -> None:
    namespace, campaign_id = config["namespace"], config["id"]
    if principal is None:
        principal = f"cli:{getpass.getuser()}"
    if config["admission"] == "kueue":
        kube(namespace, "get", "localqueue", config["campaign_queue"],
             timeout=WATCH_KUBECTL_SECONDS)
        kube(namespace, "get", "localqueue", config["benchmark_queue"],
             timeout=WATCH_KUBECTL_SECONDS)
    kube(namespace, "get", "serviceaccount", service_account, timeout=WATCH_KUBECTL_SECONDS)
    active = active_campaign_jobs(namespace, campaign_id)
    config["concurrent_campaigns"] = active
    # Nodes are cluster-scoped and the runner's service account cannot read
    # them on every cluster, so the submitting identity snapshots accelerator
    # facts here and the runner joins them against the Pods it can read.
    try:
        nodes = json.loads(kube(namespace, "get", "nodes", "-o", "json",
                                timeout=WATCH_KUBECTL_SECONDS).stdout)
    except RuntimeError as failure:
        raise RuntimeError(
            f"the submitting identity reads cluster nodes to snapshot serving-hardware "
            f"provenance and was refused:\n{failure}") from failure
    config["node_hardware"] = node_hardware(nodes)
    if config_path is not None:
        # config_path is the derived config of record, never the source file,
        # and node_hardware is part of what ran; watch, stop, and download
        # refuse a config the runner's saved campaign.json cannot match.
        config_path.write_text(json.dumps(config, indent=2) + "\n")
    configmap, job = campaign_job_objects(config, image, service_account, principal)
    configmap_name = configmap["metadata"]["name"]
    kube_create(namespace, configmap)
    try:
        kube_create(namespace, job)
    except Exception:
        kube(namespace, "delete", "configmap", configmap_name, "--ignore-not-found",
             check=False, timeout=WATCH_KUBECTL_SECONDS)
        raise
    state = "submitted" if config["admission"] == "direct" else "queued"
    print(f"Campaign {campaign_id} {state} in the cluster ({namespace}/{configmap_name})", flush=True)
    print(flush=True)
    print(f"  status   kubectl -n {namespace} get job {configmap_name}", flush=True)
    print(f"  logs     kubectl -n {namespace} logs -f job/{configmap_name}", flush=True)
    print(f"  results  {config['results_pvc']}:/workload/campaigns/{campaign_id}", flush=True)
    if config_path is not None:
        shown = display_path(config_path.resolve())
        print(flush=True)
        print(f"  watch    just campaign-watch {shown}", flush=True)
        print(f"  tail     just campaign-logs {shown}", flush=True)
        print(f"  stop     just campaign-stop {shown}", flush=True)
        print(f"  download just campaign-download {shown}", flush=True)
        if profile_entries(config):
            print(f"  pull     just campaign-pull-traces {shown} <local folder>", flush=True)
        print(flush=True)
        print("The run survives laptop disconnects; this terminal can close.", flush=True)


def prepare_objects(config: dict[str, Any]) -> tuple[list[dict[str, Any]], list[dict[str, Any]],
                                                     list[dict[str, Any]], list[dict[str, Any]]]:
    """Every cluster object campaign-prepare applies, in apply order, and
    separately the grants an identity without DisaggregatedSet access,
    pods/exec access, or direct serving-infrastructure access is refused."""
    namespace = config["namespace"]
    objects: list[dict[str, Any]] = [
        {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": namespace}}]
    # The namespaced kinds in the shared queue and RBAC files carry no
    # namespace; unstamped, kubectl applies them to the context's default.
    queue_files = ("kueue/live-benchmark-cluster-queue.yaml", "kueue/live-benchmark-local-queue.yaml",
                   "kueue/campaign-queue.yaml", "kueue/campaign-local-queue.yaml")
    if config["admission"] == "direct":
        queue_files = ()
    optional: list[dict[str, Any]] = []
    profiling: list[dict[str, Any]] = []
    serving: list[dict[str, Any]] = []
    grant_files = (*queue_files, "rbac.yaml", "rbac-disaggregated.yaml", "rbac-serving.yaml")
    if profile_entries(config):
        grant_files = (*grant_files, "rbac-profiling.yaml")
    for name in grant_files:
        for document in yaml.safe_load_all((ROOT / name).read_text()):
            if not document:
                continue
            if document.get("kind") in {"LocalQueue", "ServiceAccount", "Role", "RoleBinding"}:
                document["metadata"]["namespace"] = namespace
            (profiling if name == "rbac-profiling.yaml"
             else optional if name == "rbac-disaggregated.yaml"
             else serving if name == "rbac-serving.yaml" else objects).append(document)
    monitoring = config.get("monitoring", {})
    if "grafana_namespace" in monitoring:
        # The in-cluster runner reaches the monitoring Grafana directly and
        # gets read access to exactly its auth Secret, nothing wider.
        grafana_namespace = monitoring["grafana_namespace"]
        grant = {"apiVersion": "rbac.authorization.k8s.io/v1", "kind": "Role",
                 "metadata": {"name": f"benchmark-campaign-grafana-{namespace}",
                              "namespace": grafana_namespace},
                 "rules": [{"apiGroups": [""], "resources": ["secrets"],
                            "resourceNames": [monitoring["auth_secret"]], "verbs": ["get"]}]}
        objects.append(grant)
        objects.append({"apiVersion": "rbac.authorization.k8s.io/v1", "kind": "RoleBinding",
                        "metadata": {"name": grant["metadata"]["name"], "namespace": grafana_namespace},
                        "roleRef": {"apiGroup": "rbac.authorization.k8s.io", "kind": "Role",
                                    "name": grant["metadata"]["name"]},
                        "subjects": [{"kind": "ServiceAccount", "name": "benchmark-campaign",
                                      "namespace": namespace}]})
    if "results_pvc_provisioning" in config:
        provisioning = config["results_pvc_provisioning"]
        # The runner, benchmark Jobs, and transfer pods mount the results PVC
        # concurrently, so only ReadWriteMany storage works.
        objects.append({"apiVersion": "v1", "kind": "PersistentVolumeClaim",
                        "metadata": {"name": config["results_pvc"], "namespace": namespace},
                        "spec": {"accessModes": ["ReadWriteMany"],
                                 "storageClassName": provisioning["storage_class"],
                                 "resources": {"requests": {"storage": provisioning["storage"]}}}})
    return objects, optional, profiling, serving


def prepare(config: dict[str, Any]) -> None:
    namespace = config["namespace"]
    counts = Counter()

    def apply(*args: str, input_text: str | None = None) -> None:
        deadline = time.monotonic() + TRANSIENT_KUBECTL_SECONDS
        delay = 5.0
        while True:
            result = call(["kubectl", "apply", "--validate=false", *args],
                          input_text=input_text, check=False)
            lines = (result.stdout + result.stderr).splitlines()
            if not result.returncode:
                break
            detail = "\n".join(line for line in lines if line.strip())
            if not any(marker in detail for marker in RETRYABLE_CREATE_KUBECTL) \
                    or time.monotonic() >= deadline:
                raise RuntimeError(f"kubectl apply {' '.join(args)} failed:\n{detail}")
            print(f"kubectl apply {' '.join(args)} stalled; retrying in {int(delay)}s: {detail}",
                  file=sys.stderr, flush=True)
            time.sleep(delay)
            delay = min(delay * 2, 60.0)
        for line in lines:
            # kubectl apply's only benign success noise is the
            # last-applied-configuration patch warning.
            if not line.strip() or "last-applied-configuration" in line:
                continue
            if line.endswith(" unchanged"):
                counts["unchanged"] += 1
            else:
                counts["changed"] += 1
                print(line)

    objects, optional_grants, profiling_grants, serving_grants = prepare_objects(config)
    # OpenShift's project API owns the Namespace object: applying over an
    # oc-created project needs patch rights no project admin holds. Existence
    # is all this manifest ever provided, so an existing namespace is skipped.
    listed = call(["kubectl", "get", "namespace", namespace, "--ignore-not-found",
                   "-o", "name"], check=False)
    if listed.returncode == 0 and listed.stdout.strip():
        objects = [obj for obj in objects if obj.get("kind") != "Namespace"]
    hf_secret = config.get("hf_secret")
    if hf_secret:
        # Serving Pods and lm-eval mount the HF token Secret from their own
        # namespace; the copy moves kubectl-to-kubectl and must never reach
        # argv, a file, or a log.
        source = json.loads(kube(hf_secret["source_namespace"], "get", "secret",
                                 hf_secret["name"], "-o", "json",
                                 timeout=WATCH_KUBECTL_SECONDS).stdout)
        objects.append({"apiVersion": "v1", "kind": "Secret", "type": source["type"],
                        "metadata": {"name": hf_secret["name"], "namespace": namespace},
                        "data": source["data"]})
    for obj in objects:
        apply("-f", "-", input_text=json.dumps(obj))
    # RBAC escalation checks refuse a Role granting permissions the
    # submitting identity does not hold, and tenants without DisaggregatedSet
    # access are refused this pair; the campaign needs it only for overlays
    # that deploy DisaggregatedSet.
    for obj in optional_grants:
        try:
            apply("-f", "-", input_text=json.dumps(obj))
        except RuntimeError as failure:
            if "attempting to grant RBAC permissions not currently held" not in str(failure):
                raise
            print("DisaggregatedSet RBAC skipped: this identity cannot grant "
                  "disaggregatedset.x-k8s.io/disaggregatedsets, so overlays deploying "
                  "DisaggregatedSet will fail to apply")
            break
    serving_applied = False
    for obj in serving_grants:
        try:
            apply("-f", "-", input_text=json.dumps(obj))
        except RuntimeError as failure:
            if "attempting to grant RBAC permissions not currently held" not in str(failure):
                raise
            print("Serving RBAC skipped: this identity cannot grant leaderworkersets, podmonitors, "
                  "gateways, or inferencepools, so overlays deploying those kinds directly will "
                  "fail to apply")
            break
        serving_applied = True
    profiling_applied = False
    for obj in profiling_grants:
        try:
            apply("-f", "-", input_text=json.dumps(obj))
        except RuntimeError as failure:
            if "attempting to grant RBAC permissions not currently held" not in str(failure):
                raise
            print("Profiling RBAC skipped: this identity cannot grant pods/exec, so "
                  "vllm-profile entries will fail to collect traces")
            break
        profiling_applied = True
    summary = "runner RBAC"
    if serving_applied:
        summary += ", serving RBAC"
    if config["admission"] == "kueue":
        summary = "Kueue queues, " + summary
    if "grafana_namespace" in config.get("monitoring", {}):
        summary += ", grafana Secret grant"
    if hf_secret:
        summary += f", HF token secret {hf_secret['name']}"
    if "results_pvc_provisioning" in config:
        summary += f", PVC {config['results_pvc']}"
    if profiling_applied:
        summary += ", profiling exec grant"
    print(f"prepared {namespace}: {summary} ({counts['changed']} changed, {counts['unchanged']} unchanged)")


def monitoring_objects(config: dict[str, Any]) -> list[dict[str, Any]]:
    """The namespace-local Prometheus objects campaign-monitoring applies.

    Reuses the cluster's Prometheus operator instead of installing one: a
    namespace tenant cannot create the operator's ClusterRoleBindings.
    """
    namespace = config["namespace"]
    service_account = "prometheus-campaign"
    prometheus_service = config["monitoring"]["prometheus_service"]
    # kubernetes.io/metadata.name is the API server's automatic namespace
    # label; tenants cannot label namespaces they do not own, and this keeps
    # every selector inside the campaign namespace without one.
    selectors = {"matchLabels": {"kubernetes.io/metadata.name": namespace}}
    return [
        {"apiVersion": "v1", "kind": "ServiceAccount",
         "metadata": {"name": service_account, "namespace": namespace}},
        {"apiVersion": "rbac.authorization.k8s.io/v1", "kind": "Role",
         "metadata": {"name": service_account, "namespace": namespace},
         "rules": [
             {"apiGroups": [""], "resources": ["pods", "services", "endpoints"],
              "verbs": ["get", "list", "watch"]},
             {"apiGroups": ["discovery.k8s.io"], "resources": ["endpointslices"],
              "verbs": ["get", "list", "watch"]}]},
        {"apiVersion": "rbac.authorization.k8s.io/v1", "kind": "RoleBinding",
         "metadata": {"name": service_account, "namespace": namespace},
         "roleRef": {"apiGroup": "rbac.authorization.k8s.io", "kind": "Role",
                     "name": service_account},
         "subjects": [{"kind": "ServiceAccount", "name": service_account,
                       "namespace": namespace}]},
        # The operator's shared headless Service can route DNS lookups to other tenants' Prometheus pods.
        {"apiVersion": "v1", "kind": "Service",
         "metadata": {"name": prometheus_service, "namespace": namespace},
         "spec": {"selector": {"prometheus": "campaign"},
                  "ports": [{"name": "web", "port": 9090, "targetPort": 9090}]}},
        {"apiVersion": "monitoring.coreos.com/v1", "kind": "Prometheus",
         "metadata": {"name": "campaign", "namespace": namespace},
         "spec": {"serviceAccountName": service_account, "replicas": 1,
                  "resources": {"requests": {"cpu": "200m", "memory": "1Gi"},
                                "limits": {"memory": "3Gi"}},
                  "podMonitorSelector": {}, "podMonitorNamespaceSelector": selectors,
                  "serviceMonitorSelector": {}, "serviceMonitorNamespaceSelector": selectors,
                  "ruleSelector": {}, "ruleNamespaceSelector": selectors}},
    ]


def grafana_values(config: dict[str, Any]) -> dict[str, Any]:
    """Helm values for the namespace-local Grafana the monitoring block names."""
    namespace = config["namespace"]
    monitoring = config["monitoring"]
    return {
        "admin": {"existingSecret": monitoring["auth_secret"]},
        "rbac": {"namespaced": True},
        "service": {"port": 80},
        "datasources": {"datasources.yaml": {
            "apiVersion": 1,
            "datasources": [{
                "name": "Prometheus", "type": "prometheus",
                "uid": PROMETHEUS_DATASOURCE_UID,
                "url": f"http://{monitoring['prometheus_service']}.{namespace}.svc.cluster.local:9090",
                "access": "proxy", "isDefault": True}]}},
        "sidecar": {"dashboards": {"enabled": True, "label": "grafana_dashboard",
                                    "searchNamespace": namespace}},
    }


def monitoring_stack(config: dict[str, Any]) -> None:
    """Deploy the namespace-local monitoring stack a tenant config targets."""
    monitoring = config.get("monitoring")
    if not monitoring:
        raise ValueError("monitoring setup needs a monitoring block naming the stack to deploy")
    if "grafana_url" in monitoring:
        raise ValueError("monitoring setup deploys a namespace-local stack; a remote "
                         "grafana_url points at one this command cannot manage")
    namespace = config["namespace"]
    if monitoring["grafana_namespace"] != namespace:
        raise ValueError(f"monitoring.grafana_namespace {monitoring['grafana_namespace']} is not "
                         f"the campaign namespace {namespace}: a shared stack is granted by its "
                         f"operator, not deployed here")
    if monitoring["auth_secret"] != monitoring["grafana_service"]:
        raise ValueError(f"monitoring.auth_secret {monitoring['auth_secret']} must equal "
                         f"grafana_service {monitoring['grafana_service']}: the Grafana chart "
                         f"names its Secret after the release")
    required_name(monitoring.get("prometheus_service"), "monitoring.prometheus_service")
    checkout, _ = fetch_source(config["source"])
    try:
        dashboards_dir = checkout / "guides" / "recipes" / "observability" / "grafana" / "dashboards"
        files = sorted(dashboards_dir.glob("*.json"))
        if not files:
            raise RuntimeError(f"{config['source']['repo']}@{config['source']['ref']} ships no "
                               f"dashboards in guides/recipes/observability/grafana/dashboards")
        uids = {}
        for path in files:
            dashboard = json.loads(path.read_text())
            if isinstance(dashboard.get("uid"), str) and dashboard["uid"]:
                uids[dashboard["uid"]] = path.name
        if monitoring["dashboard_uid"] not in uids:
            available = ", ".join(sorted(uids)) or "none declare a uid"
            raise ValueError(f"monitoring.dashboard_uid {monitoring['dashboard_uid']} is not among "
                             f"{config['source']['repo']}@{config['source']['ref']}'s dashboards: "
                             f"{available}")
        for obj in monitoring_objects(config):
            kube(namespace, "apply", "-f", "-", input_text=json.dumps(obj),
                 timeout=WATCH_KUBECTL_SECONDS)
        # helm exits 1 with "no repositories to show" on a fresh install.
        listed = call(["helm", "repo", "list", "-o", "json"], check=False, timeout=120)
        repos = json.loads(listed.stdout) if listed.returncode == 0 and listed.stdout.strip() else []
        if not any(repo["name"] == "grafana" for repo in repos):
            call(["helm", "repo", "add", "grafana", GRAFANA_CHART_REPO], timeout=120)
        call(["helm", "repo", "update", "grafana"], timeout=300)
        call(["helm", "upgrade", "--install", monitoring["grafana_service"], "grafana/grafana",
              "--version", GRAFANA_CHART_VERSION, "-n", namespace, "-f", "-"],
             input_text=json.dumps(grafana_values(config)), timeout=600)
        # The Secret is ensured after the release: an install that set
        # adminPassword made the chart own this Secret, and helm deletes it
        # once the values switch to existingSecret. Creating it here also
        # keeps the password out of helm values, and re-runs never rotate it;
        # the pending Pod starts as soon as the Secret exists.
        try:
            kube(namespace, "get", "secret", monitoring["auth_secret"], "-o", "json",
                 timeout=WATCH_KUBECTL_SECONDS)
        except RuntimeError as failure:
            if "(NotFound)" not in str(failure):
                raise
            secret = {"apiVersion": "v1", "kind": "Secret",
                      "metadata": {"name": monitoring["auth_secret"], "namespace": namespace},
                      "data": {"admin-user": base64.b64encode(b"admin").decode(),
                               "admin-password": base64.b64encode(secrets.token_hex(16).encode()).decode()}}
            kube(namespace, "apply", "-f", "-", input_text=json.dumps(secret),
                 timeout=WATCH_KUBECTL_SECONDS)
        for path in files:
            configmap = {"apiVersion": "v1", "kind": "ConfigMap",
                         "metadata": {"name": path.stem, "namespace": namespace,
                                      "labels": {"grafana_dashboard": "1"}},
                         "data": {path.name: path.read_text()}}
            kube(namespace, "apply", "-f", "-", input_text=json.dumps(configmap),
                 timeout=WATCH_KUBECTL_SECONDS)
        try:
            kube(namespace, "rollout", "status", "statefulset/prometheus-campaign",
                 "--timeout=240s", timeout=WATCH_KUBECTL_SECONDS)
        except RuntimeError as failure:
            raise RuntimeError(
                f"the Prometheus instance in {namespace} was not reconciled within 240s; this "
                f"stack reuses a cluster Prometheus operator rather than installing one") from failure
        kube(namespace, "rollout", "status", f"deployment/{monitoring['grafana_service']}",
             "--timeout=240s", timeout=WATCH_KUBECTL_SECONDS)
        with grafana_connection(monitoring) as (url, auth):
            header = {"Authorization": "Basic " + base64.b64encode(auth.encode()).decode()}
            deadline = time.monotonic() + 120
            while True:
                request = urllib.request.Request(
                    f"{url}/api/dashboards/uid/{monitoring['dashboard_uid']}", headers=header)
                try:
                    with urllib.request.urlopen(request, timeout=10) as response:
                        if response.status == 200:
                            break
                except urllib.error.HTTPError as failure:
                    if failure.code in (401, 403):
                        raise RuntimeError(f"Grafana refused the admin credentials from secret "
                                           f"{monitoring['auth_secret']}") from failure
                except urllib.error.URLError:
                    pass
                if time.monotonic() > deadline:
                    raise RuntimeError(f"Grafana did not load dashboard {monitoring['dashboard_uid']} "
                                       f"within 120s; check the dashboard sidecar in {namespace}")
                time.sleep(5)
        print(f"monitoring stack ready in {namespace}: Prometheus campaign, "
              f"Grafana {monitoring['grafana_service']}, {len(files)} dashboards")
    finally:
        shutil.rmtree(checkout, ignore_errors=True)


# Actions that require an explicit --output artifact directory.
NEEDS_OUTPUT = {"test-local", "download-artifacts", "pull-traces"}
# Actions whose --output defaults to campaign-output/<id> under the checkout,
# which is also where submit --fresh writes its derived config's directory.
DEFAULTED_OUTPUT = {"watch-cluster", "download-cluster"}
# Actions that follow a submitted campaign; handed a source config they target
# its newest run, since submit --fresh stamps every run ID.
FOLLOW_ACTIONS = {"watch-cluster", "logs-cluster", "stop-cluster", "download-cluster", "pull-traces"}


def write_derived_config(config: dict[str, Any], output: Path) -> Path:
    """Write a modified campaign config beside the output directory.

    ``--fresh`` and ``--no-monitoring`` never edit the source file in place:
    the derived copy is the config of record for the run, so watch, stop, and
    download keep working with exactly what ran.
    """
    derived = output.with_name(output.name + ".json")
    derived.parent.mkdir(parents=True, exist_ok=True)
    derived.write_text(json.dumps(config, indent=2) + "\n")
    return derived


def resolve_latest_run(config: dict[str, Any]) -> dict[str, Any]:
    """Return the config of record for the newest submitted run of a campaign.

    ``submit --fresh`` stamps the run ID and writes the derived config beside
    the run's output directory, so a source config names no campaign that ever
    ran. Follow-up actions handed the source config therefore target the newest
    stamped run; a config whose ID already names one run is returned unchanged.
    """
    runs = []
    for path in (CHECKOUT_ROOT / "campaign-output").glob("*.json"):
        stamp = re.fullmatch(rf"{re.escape(config['id'])}-(\d{{8}}-\d{{4}})", path.stem)
        if stamp:
            runs.append((stamp.group(1), path))
    if not runs:
        return config
    _, newest = max(runs)
    resolved = load_config(newest, follow=True)
    if resolved["id"] != newest.stem:
        raise ValueError(f"campaign config {newest} records id {resolved['id']}")
    return resolved


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["prepare", "monitoring", "validate", "submit", "run", "test-local",
                                           "watch-cluster", "logs-cluster", "stop-cluster",
                                           "download-cluster", "download-artifacts", "pull-traces"])
    parser.add_argument("config", type=Path)
    parser.add_argument("--service-account", default="benchmark-campaign")
    parser.add_argument("--source-dir", type=Path, help="local llm-d checkout for test-local; otherwise fetch source.repo/ref")
    parser.add_argument("--output", type=Path, help="new artifact directory for test-local")
    parser.add_argument("--dest", type=Path, help="HTML destination for download-cluster/watch-cluster")
    parser.add_argument("--remote", help="PVC artifact directory below /workload for download-artifacts")
    parser.add_argument("--fresh", action="store_true",
                        help="validate/submit: check a campaign ID stamped with the start time; "
                             "submit also defaults the output directory to campaign-output/<id>")
    parser.add_argument("--no-monitoring", action="store_true",
                        help="submit: drop the config's monitoring block for this run")
    args = parser.parse_args()
    try:
        config = load_config(args.config, follow=args.action in FOLLOW_ACTIONS)
        if args.action == "submit" and "runner_image" not in config:
            # Refuse before the derived config is written: a record of a run
            # that was never submitted would capture "latest run".
            raise ValueError(
                f"campaign {config['id']} declares no runner_image; set it to the "
                "orchestrator image matching the cluster's node architecture "
                "(quay.io/rh-ee-ecrncevi/campaign-orchestrator:arm64 for the GB200 "
                "cluster, :amd64 for the H200 clusters)")
        if args.fresh:
            if args.action not in {"submit", "validate"}:
                raise ValueError("--fresh is only supported with validate or submit")
            # load_config derived base_url from the pre-stamp id, and the
            # router is deployed under the stamped id's release, so a derived
            # value must be dropped or benchmarks target a service that never
            # exists; an explicit base_url names an endpoint outside the
            # campaign and survives.
            if config.get("base_url") == epp_service_url(config["id"], config["namespace"]):
                del config["base_url"]
            config = validate_config({**config, "id": f"{config['id']}-{datetime.now():%Y%m%d-%H%M}"})
            if args.action == "submit" and args.output is None:
                args.output = CHECKOUT_ROOT / "campaign-output" / config["id"]
        if args.no_monitoring:
            if args.action != "submit":
                raise ValueError("--no-monitoring is only supported with submit")
            config = {k: v for k, v in config.items() if k not in ("monitoring", "require_monitoring")}
        if args.action == "submit" and (args.fresh or args.no_monitoring) and args.output is None:
            # The derived config is the config of record; it needs a home
            # beside an output directory even without --fresh.
            args.output = CHECKOUT_ROOT / "campaign-output" / config["id"]
        if args.action in NEEDS_OUTPUT and args.output is None:
            raise ValueError(f"--output is required for {args.action}")
        if args.action in FOLLOW_ACTIONS:
            resolved = resolve_latest_run(config)
            if resolved["id"] != config["id"]:
                print(f"Campaign {config['id']}: targeting latest run {resolved['id']}")
                config = resolved
        if args.action in DEFAULTED_OUTPUT and args.output is None:
            args.output = CHECKOUT_ROOT / "campaign-output" / config["id"]
        if args.action == "submit" and (args.fresh or args.no_monitoring):
            # watch/stop/download compare against the config that ran, so
            # record the modified copy beside the output directory and use it.
            args.config = write_derived_config(config, args.output)
            config = load_config(args.config)
        if args.action not in {"download-cluster", "watch-cluster"} and args.dest is not None:
            raise ValueError("--dest is only supported with download-cluster and watch-cluster")
        if args.action == "validate":
            print("Campaign configuration is valid")
            return 0
        if args.action == "prepare":
            prepare(config)
            return 0
        if args.action == "monitoring":
            monitoring_stack(config)
            return 0
        if args.action == "submit":
            submit(config, config["runner_image"], args.service_account,
                   config_path=args.config if (args.fresh or args.no_monitoring) else None)
            return 0
        if args.action == "test-local":
            return test_local(config, args.output, args.source_dir)
        if args.action == "watch-cluster":
            return watch_cluster(config, args.output, args.dest, config_path=args.config)
        if args.action == "logs-cluster":
            return logs_cluster(config)
        if args.action == "stop-cluster":
            stop_cluster(config)
            return 0
        if args.action == "download-cluster":
            download_cluster_report(config, args.output, args.dest)
            return 0
        if args.action == "download-artifacts":
            download_pvc_artifacts(config, args.remote, args.output)
            return 0
        if args.action == "pull-traces":
            pull_profile_traces(config, args.output)
            return 0
        return run(config)
    except (ValueError, RuntimeError, TimeoutError, OSError, json.JSONDecodeError, subprocess.TimeoutExpired) as exc:
        print(f"campaign: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
