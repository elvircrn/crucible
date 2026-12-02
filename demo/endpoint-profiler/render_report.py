"""Render the run's numbers through the campaign report renderer into report.html."""

import base64
import importlib.util
import json
import os
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def render(doc):
    bench = doc.get("bench") or {}
    params = doc.get("params") or {}
    requests = int(bench.get("requests") or 0)
    failures = int(bench.get("failures") or 0)
    wall = float(bench.get("wall_s") or 0) or 1.0
    profile = {
        "request_throughput": {"avg": round(requests / wall, 3), "unit": "req/s"},
        "output_token_throughput": {"avg": bench.get("output_tps") or 0, "unit": "tokens/s"},
        "request_latency": {
            "avg": bench.get("mean_latency_s") or 0,
            "p95": bench.get("p95_latency_s") or 0,
            "unit": "s",
        },
        "request_error_rate": {
            "avg": round(100 * failures / requests, 2) if requests else 0,
            "unit": "%",
        },
        "output_tokens_total": {"avg": bench.get("output_tokens") or 0, "unit": "tokens"},
    }
    metadata = {
        "run_id": os.environ.get("CRUCIBLE_RUN_NAME", "endpoint-profiler"),
        "pack": "endpoint-profiler",
        "base_url": params.get("base_url", ""),
        "model": bench.get("model", ""),
        "requests": requests,
        "concurrency": params.get("concurrency", ""),
        "max_tokens": params.get("max_tokens", ""),
        "warmup": params.get("warmup", ""),
        "profiled": bool(bench.get("profiled")),
        "trace_dir": bench.get("trace_dir", ""),
        "failures": failures,
    }
    fonts = ROOT / "crucible-fonts.css.gz.b64"
    if fonts.is_file():
        (ROOT / "crucible-fonts.css.gz").write_bytes(base64.b64decode(fonts.read_text()))

    spec = importlib.util.spec_from_file_location("campaign_report", ROOT / "report_html.py")
    if spec is None or spec.loader is None:
        raise SystemExit("the campaign report renderer is missing")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    source = Path(tempfile.mkdtemp(prefix="endpoint-profiler-report-"))
    (source / "profile_export_aiperf.json").write_text(json.dumps(profile))
    (source / "benchmark-metadata.json").write_text(json.dumps(metadata))
    module.write_run(source)
    page = (source / "report.html").read_bytes()
    Path("report.html").write_bytes(page)
    print(
        json.dumps(
            {
                "report_path": "report.html",
                "bytes": len(page),
                "model": metadata["model"],
                "requests": requests,
                "failures": failures,
            }
        )
    )


def main():
    doc = json.loads(Path(os.environ["CRUCIBLE_INPUTS_FILE"]).read_text())
    render(doc)


if __name__ == "__main__":
    main()
