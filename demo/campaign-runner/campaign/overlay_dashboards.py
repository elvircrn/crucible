#!/usr/bin/env python3
import argparse
import html
import importlib.util
import json
import os
import re
from collections import Counter
from pathlib import Path


def _load_common():
    path = Path(__file__).with_name("dashboard_common.py")
    spec = importlib.util.spec_from_file_location("agentx_dashboard_common", path)
    if spec is None or spec.loader is None:
        raise SystemExit(f"Missing shared dashboard plumbing: {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


COMMON = _load_common()


def extract_data(html_path):
    # Prefer the JSON sidecar written next to the page by export_dashboard;
    # fall back to scraping the page for artifacts that predate it.
    sidecar = os.path.splitext(html_path)[0] + ".json"
    if os.path.exists(sidecar):
        with open(sidecar) as f:
            payload = json.load(f)
        return payload["panels"], payload.get("rows", [])
    with open(html_path) as f:
        content = f.read()
    panels_match = re.search(r'const panels = ({.*?});\s*\n\s*const rows', content, re.DOTALL)
    rows_match = re.search(r'const rows = (\[.*?\]);\s*\n', content, re.DOTALL)
    if not panels_match:
        raise ValueError(f"Could not extract panel data from {html_path}")
    panels = json.loads(panels_match.group(1))
    rows = json.loads(rows_match.group(1)) if rows_match else []
    return panels, rows


def guess_label(path):
    dirname = os.path.basename(os.path.dirname(path))
    return dirname


def merge(file_data):
    all_panel_ids = set()
    for panels, _, _ in file_data:
        all_panel_ids.update(panels.keys())

    # Set order is hash-randomized per process; the serialized page must be
    # byte-reproducible across regenerations.
    merged = {}
    for pid in sorted(all_panel_ids):
        entries = []
        for panels, _, label in file_data:
            if pid in panels:
                entries.append({"label": label, "panel": panels[pid]})
        if entries:
            merged[pid] = {
                "title": entries[0]["panel"]["title"],
                "unit": entries[0]["panel"]["unit"],
                "entries": entries,
            }
    return merged


def generate_html(merged, rows, labels, *, notes=None):
    # A merged view must keep every input distinguishable: two runs sharing
    # a label would share a color, filter, and legend prefix.
    repeated = sorted(label for label, n in Counter(labels).items() if n > 1)
    if repeated:
        raise SystemExit(f"Overlay labels must be unique; repeated: {', '.join(repeated)}")
    notice_html = "".join(f'<p class="subtitle">{html.escape(note)}</p>' for note in (notes or []))

    return COMMON.build_page(
        "Overlay — " + ", ".join(labels),
        head=COMMON.plotly_tag(),
        css=COMMON.report_asset("panels.css") + COMMON.report_asset("overlay.css"),
        body=f"""<h1>Overlay Dashboard</h1>
<div class="subtitle">{", ".join(labels)}</div>
{notice_html}
<div id="overlayRoot"></div>""",
        script=(COMMON.parent_shim_tag() + COMMON.chart_script()
                + COMMON.data_island(merged=merged, rows=rows, labels=labels)
                + COMMON.inline_script("panel-chrome.js", "overlay-panels.js")
                + "<script>\nrenderOverlayInto(document.getElementById('overlayRoot'), merged, rows, labels);\n</script>"),
    )


def main():
    parser = argparse.ArgumentParser(description="Overlay multiple dashboard HTML exports into one comparison view")
    parser.add_argument("files", nargs="+", help="HTML dashboard files to overlay")
    parser.add_argument("--label", action="append", help="Labels for each file (default: auto-detect from directory name)")
    parser.add_argument("--output", "-o", default="overlay.html", help="Output HTML file (default: overlay.html)")
    args = parser.parse_args()

    if args.label and len(args.label) != len(args.files):
        parser.error(f"Got {len(args.label)} labels for {len(args.files)} files")

    raw_labels = [args.label[i] if args.label else guess_label(path) for i, path in enumerate(args.files)]
    counts = {}
    for label in raw_labels:
        counts[label] = counts.get(label, 0) + 1
    file_data = []
    labels = []
    used = set()
    for i, path in enumerate(args.files):
        label = raw_labels[i]
        if counts[label] > 1:
            # A repeated label would merge two runs into one color, filter,
            # and legend prefix.  Every colliding label is rewritten from its
            # file path so each names where it came from; explicit labels
            # get a counter instead.
            if args.label:
                n = 2
                while f"{label} ({n})" in used:
                    n += 1
                label = f"{label} ({n})"
            else:
                parent = str(Path(path).parent)
                label = parent
                n = 2
                while label in used:
                    label = f"{parent} ({n})"
                    n += 1
        used.add(label)
        labels.append(label)
        print(f"  [{label}] {path}")
        panels, rows = extract_data(path)
        file_data.append((panels, rows, label))

    merged = merge(file_data)
    rows = file_data[0][1]

    html = generate_html(merged, rows, labels)
    with open(args.output, "w") as f:
        f.write(html)

    panel_count = len([m for m in merged.values() if any(
        s["values"] for e in m["entries"] for q in e["panel"]["queries"] for s in q["series"]
    )])
    print(f"\nOverlaid {len(labels)} runs across {panel_count} panels → {args.output}")


if __name__ == "__main__":
    main()
