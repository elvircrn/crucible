#!/usr/bin/env python3
"""Drive a campaign Job in the cluster from a crucible command task.

The campaign itself runs as benchmark-campaign; this process only submits the
ConfigMap and Job, watches the Job, and reads the finished report back.
"""
import base64
import json
import os
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime
from pathlib import Path

PACK = Path(__file__).resolve().parent
WORKSPACE = Path.cwd()
STATE = WORKSPACE / ".campaign-state.json"
SERVICE_ACCOUNT = "benchmark-campaign"
SA_DIR = Path("/var/run/secrets/kubernetes.io/serviceaccount")
PROMETHEUS_URL = os.environ.get(
    "PROMETHEUS_URL", "http://prometheus-server.vllm.svc:80"
)

ISLANDS = {
    "colocated": (
        "demo/campaign-runner/manifests/nvl72-rack3-{slot}",
        "http://rg{slot}-pr-campaign-vllm.vllm.svc.cluster.local:8000/v1",
        1,
    ),
    "scaleout": (
        "demo/campaign-runner/manifests/nvl72-scaleout-{slot}",
        "http://so{slot}-pr-campaign-vllm.vllm.svc.cluster.local:8000/v1",
        2,
    ),
    "pd": (
        "demo/campaign-runner/manifests/nvl72-pd-{slot}",
        "",
        2,
    ),
}

sys.path.insert(0, str(PACK / "vendor"))
sys.path.insert(0, str(PACK / "campaign"))
import run as campaign  # noqa: E402


def input_document():
    try:
        with open(os.environ.get("CRUCIBLE_INPUTS_FILE", "")) as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return {}


def param(name, default=""):
    value = (input_document().get("params") or {}).get(name)
    return default if value is None else str(value)


def experiment():
    raw = param("experiment", "{}")
    try:
        value = json.loads(raw)
    except ValueError as error:
        raise RuntimeError(f"experiment is not JSON: {error}") from error
    if not isinstance(value, dict):
        raise RuntimeError("experiment must be a JSON object")
    return value


def producer_output(name, field):
    value = (input_document().get(name) or {}).get(field)
    return value if isinstance(value, str) else ""


def cli_args(tuning):
    args = []
    for name, value in tuning.items():
        flag = "--" + str(name).replace("_", "-")
        if isinstance(value, bool):
            if value:
                args.append(flag)
            continue
        args.append(f"{flag}={value}")
    return args


def experiment_gpus(exp):
    value = exp.get("g")
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 1


def decode_fonts():
    fonts = PACK / "campaign/live-aiperf/crucible-fonts.css.gz"
    encoded = fonts.with_name(fonts.name + ".b64")
    if not fonts.is_file() and encoded.is_file():
        fonts.write_bytes(base64.b64decode(encoded.read_text()))


def api(method, path, body=None, timeout=60):
    host = os.environ.get("KUBERNETES_SERVICE_HOST")
    port = os.environ.get("KUBERNETES_SERVICE_PORT", "443")
    base = f"https://{host}:{port}" if host else "https://kubernetes.default.svc"
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(base + path, data=data, method=method)
    request.add_header("Authorization", "Bearer " + (SA_DIR / "token").read_text().strip())
    request.add_header("Accept", "application/json")
    if data is not None:
        request.add_header("Content-Type", "application/json")
    context = ssl.create_default_context(cafile=str(SA_DIR / "ca.crt"))
    try:
        with urllib.request.urlopen(request, context=context, timeout=timeout) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as error:
        return error.code, error.read()


def create(kind_path, obj, reuse=False):
    name = obj["metadata"]["name"]
    code, body = api("POST", kind_path, obj)
    if code == 409 and reuse:
        return
    if code not in (200, 201):
        raise RuntimeError(
            f"creating {obj['kind']} {name} failed: HTTP {code} {body[:400].decode(errors='replace')}"
        )


class JobFailed(RuntimeError):
    pass


def wait_job(namespace, name, timeout):
    deadline = time.monotonic() + timeout
    path = f"/apis/batch/v1/namespaces/{namespace}/jobs/{name}"
    last = None
    while time.monotonic() < deadline:
        code, body = api("GET", path)
        if code == 404:
            raise RuntimeError(f"job {namespace}/{name} disappeared")
        if code != 200:
            raise RuntimeError(f"reading job {namespace}/{name} failed: HTTP {code}")
        status = json.loads(body).get("status") or {}
        for condition in status.get("conditions") or []:
            if condition.get("type") in ("Complete", "Failed") and condition.get("status") == "True":
                if condition["type"] == "Failed":
                    raise JobFailed(
                        f"job {namespace}/{name} failed: {condition.get('message', '')}"
                    )
                return
        state = (
            status.get("active", 0),
            status.get("succeeded", 0),
            status.get("failed", 0),
        )
        if state != last:
            print(f"job {namespace}/{name}: active={state[0]} succeeded={state[1]} failed={state[2]}", flush=True)
            last = state
        time.sleep(10)
    raise RuntimeError(f"job {namespace}/{name} did not finish within {int(timeout)}s")


def wait_pod(namespace, name, timeout):
    deadline = time.monotonic() + timeout
    path = f"/api/v1/namespaces/{namespace}/pods/{name}"
    while time.monotonic() < deadline:
        code, body = api("GET", path)
        if code == 404:
            raise RuntimeError(f"pod {namespace}/{name} disappeared")
        if code != 200:
            raise RuntimeError(f"reading pod {namespace}/{name} failed: HTTP {code}")
        phase = (json.loads(body).get("status") or {}).get("phase")
        if phase == "Succeeded":
            return
        if phase == "Failed":
            _, logs = api("GET", f"{path}/log")
            raise RuntimeError(
                f"pod {namespace}/{name} failed: {logs[-2000:].decode(errors='replace')}"
            )
        time.sleep(5)
    raise RuntimeError(f"pod {namespace}/{name} did not finish within {int(timeout)}s")


def delete(path):
    api("DELETE", path)


def read_state():
    return json.loads(STATE.read_text())


def write_state(state):
    STATE.write_text(json.dumps(state, indent=2) + "\n")


def load_recipe(reference):
    if not reference.startswith("configmap:"):
        return campaign.load_config(WORKSPACE / reference)
    name = campaign.required_name(reference.removeprefix("configmap:"), "recipe ConfigMap")
    namespace = (SA_DIR / "namespace").read_text().strip()
    code, data = api("GET", f"/api/v1/namespaces/{namespace}/configmaps/{name}")
    if code != 200:
        raise RuntimeError(f"reading recipe ConfigMap {namespace}/{name} failed: HTTP {code}")
    cm = json.loads(data)
    if cm.get("immutable") is not True:
        raise ValueError(f"recipe ConfigMap {namespace}/{name} must be immutable")
    raw = (cm.get("data") or {}).get("campaign.json")
    if not isinstance(raw, str):
        raise ValueError(f"recipe ConfigMap {namespace}/{name} needs campaign.json")
    return campaign.validate_config(json.loads(raw))


def campaign_config(exp):
    recipe = param("config", "campaign/examples/campaign.nvl72-smoke.json")
    config = load_recipe(exp.get("rc") or recipe)
    if exp.get("ev") and exp.get("rc"):
        config["benchmarks"] = load_recipe(recipe)["benchmarks"]
    overrides = exp.get("campaign") or {}
    if not isinstance(overrides, dict):
        raise RuntimeError("experiment.campaign must be a JSON object")
    config.update(overrides)
    island = str(exp.get("i") or "")
    slot = exp.get("s")
    if island in ISLANDS and isinstance(slot, int) and not isinstance(slot, bool):
        overlay_template, base_template, pods = ISLANDS[island]
        overlays = config.get("overlays") or []
        if not overlays:
            raise RuntimeError("experiment.island needs a recipe with an overlay")
        overlays[0]["path"] = overlay_template.format(slot=slot)
        overlays[0]["expected_pods"] = pods
        if base_template:
            config["base_url"] = base_template.format(slot=slot)
        else:
            config.pop("base_url", None)
    workload = exp.get("w") or {}
    if isinstance(workload, dict) and workload:
        isl = int(workload.get("i", 1024))
        osl = int(workload.get("o", 512))
        concurrency = int(workload.get("c", 8))
        duration = int(workload.get("d", 20))
        warmup = int(workload.get("m", 20))
        if exp.get("sc"):
            duration = int(exp.get("sd") or 5)
            warmup = int(exp.get("sm") or 5)
        for benchmark in config.get("benchmarks") or []:
            if benchmark.get("tool") == "nyann":
                benchmark.update(
                    {
                        "isl": isl,
                        "osl": osl,
                        "concurrencies": [concurrency],
                        "duration_seconds": duration,
                        "warmup_seconds": warmup,
                    }
                )
    tuning = exp.get("t") or {}
    if not isinstance(tuning, dict):
        raise RuntimeError("experiment.tuning must be a JSON object")
    if tuning:
        overlays = config.get("overlays") or []
        if not overlays:
            raise RuntimeError("experiment.tuning needs a recipe with an overlay")
        role = str(exp.get("r") or "decode")
        overlay = overlays[0]
        role_args = dict(overlay.get("vllm_cli_args") or {})
        role_args[role] = [*(role_args.get(role) or []), *cli_args(tuning)]
        overlay["vllm_cli_args"] = role_args
    return config


def submit():
    exp = experiment()
    decode_fonts()
    config = campaign_config(exp)
    sha = producer_output("build", "vllm_sha")
    digest = producer_output("build", "artifact_digest")
    if sha or digest:
        for overlay in config.get("overlays") or []:
            dimensions = overlay.setdefault("dimensions", {})
            if sha:
                dimensions["vllm_build_sha"] = sha
            if digest:
                dimensions["vllm_artifact"] = digest
    slot = exp.get("s")
    island = str(exp.get("i") or "")
    suffix = (
        f"-{island}-s{slot}"
        if isinstance(slot, int) and not isinstance(slot, bool) and island
        else ""
    )
    config = campaign.validate_config(
        {**config, "id": f"{config['id']}-{time.strftime('%Y%m%d-%H%M%S')}{suffix}"}
    )
    config.setdefault("node_hardware", {})
    config["concurrent_campaigns"] = []
    image = config["runner_image"]
    namespace = config["namespace"]
    principal = os.environ.get("CRUCIBLE_RUN_NAME", "crucible")
    configmap, job = campaign.campaign_job_objects(config, image, SERVICE_ACCOUNT, principal)
    runner = job["spec"]["template"]["spec"]["containers"][0]
    for name, value in (
        ("AIPERF_DATASET", str(exp.get("dataset") or param("dataset"))),
        ("AIPERF_MIN_DURATION", str(exp.get("min_duration") or param("min_duration"))),
    ):
        if value:
            runner["env"] = [*(runner.get("env") or []), {"name": name, "value": value}]
    create(f"/api/v1/namespaces/{namespace}/configmaps", configmap)
    try:
        create(f"/apis/batch/v1/namespaces/{namespace}/jobs", job)
    except Exception:
        delete(f"/api/v1/namespaces/{namespace}/configmaps/{configmap['metadata']['name']}")
        raise
    write_state(
        {
            "namespace": namespace,
            "campaign_id": config["id"],
            "job": job["metadata"]["name"],
            "config": config,
            "experiment": exp,
        }
    )
    print(
        json.dumps(
            {
                "campaign_id": config["id"],
                "job": job["metadata"]["name"],
                "namespace": namespace,
            }
        )
    )


def watch():
    state = read_state()
    try:
        wait_job(
            state["namespace"],
            state["job"],
            float(param("timeout_seconds", "14400")),
        )
        status = "completed"
    except JobFailed as error:
        print(str(error), file=sys.stderr)
        status = "failed"
    print(json.dumps({"campaign_id": state["campaign_id"], "status": status}))


def fetch_pvc_bytes(namespace, config, name, path, timeout):
    name = f"{name[:50].rstrip('.-')}-{uuid.uuid4().hex[:12]}"
    pod = {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {"name": name, "namespace": namespace},
        "spec": {
            "restartPolicy": "Never",
            "containers": [
                {
                    "name": "fetch",
                    "image": config["runner_image"],
                    "command": ["cat", path],
                    "volumeMounts": [{"name": "results", "mountPath": "/workload"}],
                }
            ],
            "volumes": [
                {
                    "name": "results",
                    "persistentVolumeClaim": {"claimName": config["results_pvc"]},
                }
            ],
        },
    }
    create(f"/api/v1/namespaces/{namespace}/pods", pod)
    pod_path = f"/api/v1/namespaces/{namespace}/pods/{name}"
    try:
        try:
            wait_pod(namespace, name, timeout)
        except RuntimeError:
            return None
        code, data = api("GET", f"{pod_path}/log")
        if code != 200:
            raise RuntimeError(f"reading {path} from pod {namespace}/{name} failed: HTTP {code}")
        return data
    finally:
        delete(pod_path)


def summary_measurements(summary):
    rows = []
    for overlay in summary.get("overlays") or []:
        for benchmark in overlay.get("benchmarks") or []:
            for row in benchmark.get("measurements") or []:
                metrics = row.get("metrics") or {}
                throughput = (metrics.get("output_token_throughput") or {}).get("avg")
                ttft = (metrics.get("time_to_first_token") or {}).get("p99")
                tpot = (metrics.get("inter_token_latency") or {}).get("p99")
                concurrency = row.get("concurrency")
                if None in (throughput, ttft, tpot, concurrency):
                    continue
                rows.append(
                    {
                        "concurrency": int(concurrency),
                        "output_tps": float(throughput),
                        "p99_ttft_ms": float(ttft),
                        "p99_tpot_ms": float(tpot),
                        "telemetry": metrics,
                    }
                )
    return rows


EVAL_METRICS = ("exact_match,strict-match", "exact_match,flexible-extract")


def summary_evals(summary):
    rows = []
    for overlay in summary.get("overlays") or []:
        for benchmark in overlay.get("benchmarks") or []:
            if benchmark.get("tool") != "lm-eval":
                continue
            for measurement in benchmark.get("measurements") or []:
                for task, entry in (measurement.get("tasks") or {}).items():
                    metrics = entry.get("metrics") or {}
                    accuracy = next(
                        (
                            float(metrics[key]["avg"])
                            for key in EVAL_METRICS
                            if (metrics.get(key) or {}).get("avg") is not None
                        ),
                        None,
                    )
                    if accuracy is None:
                        continue
                    rows.append(
                        {
                            "task": task,
                            "accuracy": accuracy,
                            "samples": entry.get("effective_samples")
                            or entry.get("successful_requests"),
                        }
                    )
    return rows


def campaign_gpu_hours(summary, gpus):
    try:
        start = datetime.fromisoformat(str(summary.get("started_at")))
        end = datetime.fromisoformat(str(summary.get("finished_at")))
    except ValueError:
        return 0.0
    seconds = (end - start).total_seconds()
    if seconds <= 0:
        return 0.0
    return round(seconds / 3600.0 * gpus, 4)


def prometheus_value(query, at):
    url = f"{PROMETHEUS_URL}/api/v1/query?query={urllib.parse.quote(query)}&time={at:.0f}"
    try:
        with urllib.request.urlopen(url, timeout=10) as response:
            payload = json.load(response)
    except (OSError, ValueError):
        return None
    result = (payload.get("data") or {}).get("result") or []
    if not result:
        return None
    try:
        return float(result[0]["value"][1])
    except (KeyError, IndexError, ValueError):
        return None


def vllm_metrics(summary):
    try:
        start = datetime.fromisoformat(str(summary.get("started_at")))
        end = datetime.fromisoformat(str(summary.get("finished_at")))
    except ValueError:
        return {}
    window = max(60, int((end - start).total_seconds()))
    pods = []
    for overlay in summary.get("overlays") or []:
        for entry in overlay.get("serving_pods") or []:
            name = str(entry).split(":", 1)[0]
            if name:
                pods.append(name)
    if not pods:
        return {}
    matcher = f'{{pod=~"{"|".join(pods)}"}}'
    at = end.timestamp()
    return {
        "window_seconds": window,
        "preemptions": prometheus_value(
            f"sum(increase(vllm:num_preemptions_total{matcher}[{window}s]))", at
        ),
        "kv_cache_max": prometheus_value(
            f"max_over_time(vllm:kv_cache_usage_perc{matcher}[{window}s])", at
        ),
        "waiting_avg": prometheus_value(
            f"avg_over_time(vllm:num_requests_waiting{matcher}[{window}s])", at
        ),
    }


def write_summary(namespace, config, campaign_id, gpus):
    data = fetch_pvc_bytes(
        namespace,
        config,
        f"campaign-summary-{campaign_id}"[:63].rstrip("-."),
        f"/workload/campaigns/{campaign_id}/summary.json",
        300,
    )
    if not data:
        raise RuntimeError(f"campaign {campaign_id} produced no summary.json")
    (WORKSPACE / "summary.json").write_bytes(data)
    summary = json.loads(data)
    return (
        "summary.json",
        summary_measurements(summary),
        summary_evals(summary),
        str(summary.get("status", "")),
        campaign_gpu_hours(summary, gpus),
        vllm_metrics(summary),
    )


def report():
    state = read_state()
    config = state["config"]
    namespace = state["namespace"]
    campaign_id = state["campaign_id"]
    gpus = experiment_gpus(state.get("experiment") or {})
    name = f"campaign-dl-{campaign_id}"[:63].rstrip("-.")
    page = fetch_pvc_bytes(
        namespace,
        config,
        f"campaign-fetch-{campaign_id}"[:63].rstrip("-."),
        f"/workload/campaigns/{campaign_id}/index.html",
        180,
    )
    failed = producer_output("watch", "status") == "failed"
    if failed and not page:
        page = (
            b'<!doctype html><title>Campaign failed</title><p>The campaign Job failed. '
            b'See <a href="summary.json">summary.json</a> for details.</p>'
        )
    if page:
        (WORKSPACE / "report.html").write_bytes(page)
        summary_path, measurements, evals, status, gpu_hours, vllm = write_summary(
            namespace, config, campaign_id, gpus
        )
        print(
            json.dumps(
                {
                    "campaign_id": campaign_id,
                    "report_path": "report.html",
                    "summary_path": summary_path,
                    "measurements": measurements,
                    "evals": evals,
                    "gpu_hours": gpu_hours,
                    "vllm": vllm,
                    "status": "failed" if failed else status,
                    "bytes": len(page),
                }
            )
        )
        return
    decode_fonts()
    bundle = campaign.campaign_source_bundle()
    configmap = {
        "apiVersion": "v1",
        "kind": "ConfigMap",
        "metadata": {"name": name, "namespace": namespace},
        "data": {"campaign.json": json.dumps(config)},
        "binaryData": {"source.tar.gz": base64.b64encode(bundle).decode()},
    }
    delete(f"/api/v1/namespaces/{namespace}/configmaps/{name}")
    create(f"/api/v1/namespaces/{namespace}/configmaps", configmap)
    job = {
        "apiVersion": "batch/v1",
        "kind": "Job",
        "metadata": {"name": name, "namespace": namespace},
        "spec": {
            "backoffLimit": 0,
            "template": {
                "spec": {
                    "restartPolicy": "Never",
                    "serviceAccountName": SERVICE_ACCOUNT,
                    "initContainers": [
                        {
                            "name": "unpack-source",
                            "image": config["runner_image"],
                            "command": [
                                "sh",
                                "-c",
                                "tar -xzf /campaign/source.tar.gz -C /workspace/campaign",
                            ],
                            "volumeMounts": [
                                {"name": "config", "mountPath": "/campaign", "readOnly": True},
                                {"name": "source", "mountPath": "/workspace/campaign"},
                            ],
                        }
                    ],
                    "containers": [
                        {
                            "name": "download",
                            "image": config["runner_image"],
                            "command": [
                                "sh",
                                "-c",
                                "cd /workload && python3 /workspace/campaign/run.py "
                                "download-cluster --dest /workload/report.html "
                                "/campaign/campaign.json",
                            ],
                            "volumeMounts": [
                                {"name": "config", "mountPath": "/campaign", "readOnly": True},
                                {"name": "results", "mountPath": "/workload"},
                                {"name": "source", "mountPath": "/workspace/campaign"},
                            ],
                        }
                    ],
                    "volumes": [
                        {"name": "config", "configMap": {"name": name}},
                        {
                            "name": "results",
                            "persistentVolumeClaim": {"claimName": config["results_pvc"]},
                        },
                        {"name": "source", "emptyDir": {}},
                    ],
                }
            },
        },
    }
    delete(f"/apis/batch/v1/namespaces/{namespace}/jobs/{name}")
    create(f"/apis/batch/v1/namespaces/{namespace}/jobs", job)
    wait_job(namespace, name, float(param("report_timeout_seconds", "3600")))

    page = fetch_pvc_bytes(
        namespace,
        config,
        f"campaign-fetch-{campaign_id}"[:63].rstrip("-."),
        "/workload/report.html",
        900,
    )
    if not page:
        raise RuntimeError(f"campaign {campaign_id} produced no report")
    (WORKSPACE / "report.html").write_bytes(page)
    summary_path, measurements, evals, status, gpu_hours, vllm = write_summary(
        namespace, config, campaign_id, gpus
    )
    delete(f"/apis/batch/v1/namespaces/{namespace}/jobs/{name}")
    print(
        json.dumps(
            {
                "campaign_id": campaign_id,
                "report_path": "report.html",
                "summary_path": summary_path,
                "measurements": measurements,
                "evals": evals,
                "gpu_hours": gpu_hours,
                "vllm": vllm,
                "status": status,
                "bytes": len(page),
            }
        )
    )


def check():
    decode_fonts()
    config = campaign_config(experiment())
    config = campaign.validate_config(
        {**config, "id": f"{config['id']}-{time.strftime('%Y%m%d-%H%M%S')}"}
    )
    config.setdefault("node_hardware", {})
    configmap, job = campaign.campaign_job_objects(
        config, config["runner_image"], SERVICE_ACCOUNT, "check"
    )
    print(
        json.dumps(
            {
                "id": config["id"],
                "configmap": configmap["metadata"]["name"],
                "job": job["metadata"]["name"],
                "service_account": job["spec"]["template"]["spec"]["serviceAccountName"],
                "pvc": config["results_pvc"],
            }
        )
    )


COMMANDS = {"submit": submit, "watch": watch, "report": report, "check": check}


def main():
    command = sys.argv[1] if len(sys.argv) > 1 else ""
    if command not in COMMANDS:
        raise SystemExit(f"usage: {Path(__file__).name} {'|'.join(COMMANDS)}")
    COMMANDS[command]()


if __name__ == "__main__":
    main()
