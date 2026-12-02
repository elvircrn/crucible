#!/usr/bin/env python3
"""
Render the interactive interactivity-vs-throughput HTML chart for a set of
benchmark runs.

This module is a pure renderer: live-aiperf/report.py discovers runs, loads
their metrics and saved Grafana dashboards, and passes everything in through
generate_html(), which writes the page to output_path (conventionally
index.html).
"""

# generate_html binds the name `html` for the page, so the escaper imports
# under its own name.
from html import escape as html_escape
import importlib.util
import re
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

GPUS_PER_NODE = 8
STAT_KEYS = ['avg', 'min', 'p10', 'p50', 'p90', 'p95', 'p99', 'max']

# Nine marker shapes against the eight palette slots: coprime cycles, so a
# color never reappears with the same shape until 72 series have passed.
SHAPES = [
    'circle', 'square', 'diamond', 'triangle-up', 'cross',
    'star', 'hexagon', 'pentagon', 'x',
]


def highlight_yaml(text):
    import html as htmlmod
    lines = text.split('\n')
    out = []
    for line in lines:
        escaped = htmlmod.escape(line)
        if not escaped.strip():
            out.append(escaped)
            continue
        if escaped.lstrip().startswith('#'):
            out.append(re.sub(r'(#.*)', r'<span class="yc">\1</span>', escaped))
            continue
        m = re.match(r'^(\s*)(- )?([A-Za-z_][\w./\-]*):(.*)$', escaped)
        if m:
            indent, dash, key, rest = m.groups()
            dash = dash or ''
            rest = rest.strip()
            if rest.startswith('#'):
                rest = f' <span class="yc">{rest}</span>'
            elif rest.startswith('"') or rest.startswith('&#x27;') or rest.startswith("'"):
                rest = f' <span class="ys">{rest}</span>'
            elif re.match(r'^-?\d[\d.]*$', rest):
                rest = f' <span class="yn">{rest}</span>'
            elif rest in ('true', 'false', 'null', 'True', 'False', 'None', '""', "''"):
                rest = f' <span class="yn">{rest}</span>'
            elif rest == '|' or rest == '>':
                rest = f' <span class="yv">{rest}</span>'
            elif rest:
                rest = f' <span class="yv">{rest}</span>'
            out.append(f'{indent}{dash}<span class="yk">{key}</span>:{rest}')
        else:
            out.append(escaped)
    return '\n'.join(out)


def generate_html(configs, output_path, results_dir, metric_units, model_label=None, chart_defaults=None,
                  plotly_tag=None, tool_chart_defaults=None):
    model_label = model_label or 'Live llm-d'
    chart_defaults = chart_defaults or {
        'throughput': {'xMetric': 'e2e_output_token_throughput', 'yMetric': 'output_token_throughput', 'yNorm': 'decode'},
        'latency': {'xMetric': 'e2e_output_token_throughput', 'yMetric': 'output_token_throughput', 'yNorm': 'decode'},
    }
    shape_map = {}
    slot_of = {}
    for i, cfg in enumerate(sorted(configs.keys())):
        shape_map[cfg] = SHAPES[i % len(SHAPES)]
        slot_of[cfg] = i

    # Every surface on this page names a config by its label alone; two
    # configs can carry the same one (a live deployment falls back to its
    # source ref), so a repeat takes the config key.
    label_counts: dict[str, int] = {}
    for meta in configs.values():
        label_counts[meta['label']] = label_counts.get(meta['label'], 0) + 1
    config_labels = {cfg: f"{meta['label']} · {cfg}" if label_counts[meta['label']] > 1 else meta['label']
                     for cfg, meta in configs.items()}

    configs_js = {}
    data_js = {}
    concurrencies = set()
    for cfg, meta in sorted(configs.items()):
        configs_js[cfg] = {
            'label': config_labels[cfg],
            'decodeGPUs': meta['decode_gpus'],
            'prefillGPUs': meta['prefill_gpus'],
            'totalGPUs': meta.get('total_gpus', meta['decode_gpus'] + meta['prefill_gpus']),
            'pods': meta['pods'],
        }
        data_js[cfg] = {}
        for c_val, metrics in meta['runs'].items():
            key = f'c{c_val}'
            concurrencies.add(c_val)
            data_js[cfg][key] = metrics

    sorted_conc = sorted(concurrencies)
    conc_list_js = [f'c{c}' for c in sorted_conc]
    c_labels_js = {f'c{c}': c for c in sorted_conc}

    metrics_js = {k: {'unit': v} for k, v in sorted(metric_units.items())}
    axis_metrics = sorted(metric_units)
    decode_normalized_metrics = [
        'output_token_throughput',
        'output_token_throughput_per_user',
        'e2e_output_token_throughput',
        'effective_decode_throughput',
        'active_decode_throughput',
    ]
    prefill_normalized_metrics = [
        'output_token_throughput',
        'input_token_throughput',
        'effective_prefill_throughput',
        'active_prefill_throughput',
    ]
    total_normalized_metrics = [
        'output_token_throughput',
        'total_token_throughput',
        'effective_total_throughput',
        'active_total_throughput',
    ]
    metric_labels = {
        'active_decode_throughput': 'Active decode throughput',
        'active_decode_throughput_per_user': 'Active decode throughput/user',
        'active_prefill_throughput': 'Active prefill throughput',
        'active_prefill_throughput_per_user': 'Active prefill throughput/user',
        'active_total_throughput': 'Active total throughput',
        'credit_to_start_latency': 'Credit-to-start latency',
        'e2e_output_token_throughput': 'E2E output token throughput',
        'effective_concurrency': 'Effective concurrency',
        'effective_decode_concurrency': 'Effective decode concurrency',
        'effective_decode_throughput': 'Effective decode throughput',
        'effective_decode_throughput_per_user': 'Effective decode throughput/user',
        'effective_latency': 'Effective latency',
        'effective_prefill_concurrency': 'Effective prefill concurrency',
        'effective_prefill_throughput': 'Effective prefill throughput',
        'effective_prefill_throughput_per_user': 'Effective prefill throughput/user',
        'effective_total_throughput': 'Effective total throughput',
        'input_sequence_length': 'Input sequence length',
        'input_token_throughput': 'Input token throughput',
        'inter_token_latency': 'Inter-token latency',
        'output_sequence_length': 'Output sequence length',
        'output_token_throughput': 'Output token throughput',
        'output_token_throughput_per_user': 'Output token throughput/user',
        'output_tokens_per_request': 'Output tokens per request',
        'prompt_tokens_per_request': 'Prompt tokens per request',
        'concurrency': 'Concurrency',
        'stage_duration': 'Stage duration',
        'total_request_count': 'Total requests',
        'successful_request_count': 'Successful requests',
        'error_request_count': 'Error requests',
        'conversation_count': 'Conversations',
        'turns_per_conversation': 'Turns per conversation',
        'total_prompt_tokens': 'Total prompt tokens',
        'request_count': 'Request count',
        'request_latency': 'End-to-end request latency',
        'request_error_rate': 'Request error rate',
        'request_throughput': 'Request throughput',
        'theoretical_prefix_cache_hit': 'Theoretical prefix cache hit',
        'time_to_first_token': 'Time to first token',
        'time_per_output_token': 'Time per output token (TPOT)',
        'time_to_second_token': 'Time to second token',
        'tokens_in_flight': 'Tokens in flight',
        'total_output_tokens': 'Total output tokens',
        'total_token_throughput': 'Total token throughput',
        'total_usage_completion_tokens': 'Total completion tokens',
        'total_usage_prompt_tokens': 'Total prompt tokens',
        'total_usage_total_tokens': 'Total tokens',
    }

    versions = set(meta['version'] for meta in configs.values() if meta['version'])
    version_str = ', '.join(sorted(versions)) if versions else 'unknown'

    # Dashboards arrive already base64-encoded by the caller (report.py).
    embedded_dashboards = {}
    for cfg in configs:
        for c_val in configs[cfg]['runs']:
            key = f'c{c_val}'
            saved_dashboard = configs[cfg].get('dashboards', {}).get(key)
            if saved_dashboard:
                embedded_dashboards[f'{cfg}_{key}'] = saved_dashboard

    yaml_parts = []
    configs_with_yamls = {cfg: meta for cfg, meta in sorted(configs.items()) if meta.get('yamls')}
    if configs_with_yamls:
        yaml_parts.append('<div class="row-header yaml-region" onclick="this.classList.toggle(\'collapsed\');'
                          'this.nextElementSibling.classList.toggle(\'hidden\')">'
                          '<span class="arrow">&#9660;</span> Pod Specs (YAML)</div>')
        yaml_parts.append('<div style="padding: 0 4px;" class="yaml-region">')
        for cfg in sorted(configs_with_yamls):
            meta = configs_with_yamls[cfg]
            slot = f'series-{slot_of[cfg] % 8}'
            for yname, ycontent in sorted(meta['yamls'].items()):
                # A toggle renders only for a document that exists; an empty
                # capture would expand to a dead section.
                if not ycontent.strip():
                    continue
                uid = f'yaml-{cfg}-{yname.replace(".", "-")}'
                label = f'{config_labels[cfg]} — {yname}'
                highlighted = highlight_yaml(ycontent)
                yaml_parts.append(
                    f'<div class="yaml-section" data-cfg="{html_escape(cfg)}">'
                    f'<button class="yaml-toggle {slot}" '
                    f'onclick="document.getElementById(\'{uid}\').classList.toggle(\'open\')">'
                    f'<span class="swatch"></span>{label}</button>'
                    f'<div class="yaml-block" id="{uid}"><pre>{highlighted}</pre></div>'
                    f'</div>'
                )
        yaml_parts.append('</div>')
    yaml_sections_html = '\n'.join(yaml_parts)

    # The caller (report.py) inlines the vendored bundle so the page works
    # offline; standalone use falls back to the CDN.
    plotly_tag = plotly_tag or COMMON.plotly_tag()

    script = (COMMON.chart_script()
              + COMMON.data_island(SHAPES=shape_map, CONFIGS=configs_js, CONCURRENCIES=conc_list_js,
                                   C_LABELS=c_labels_js, DATA=data_js, DASHBOARDS=embedded_dashboards,
                                   METRICS=metrics_js, AXIS_METRICS=axis_metrics,
                                   TOOL_CHART_DEFAULTS=tool_chart_defaults or {}, METRIC_LABELS=metric_labels,
                                   STAT_KEYS=STAT_KEYS, CHART_DEFAULTS=chart_defaults, GPUS_PER_NODE=GPUS_PER_NODE,
                                   NORMALIZED_METRICS={'decode': decode_normalized_metrics,
                                                       'prefill': prefill_normalized_metrics,
                                                       'total': total_normalized_metrics})
              + COMMON.inline_script("interactivity.js"))

    html = COMMON.build_page(
        f"{model_label} — Interactivity vs Throughput — vLLM {version_str}",
        head=plotly_tag,
        css=COMMON.report_asset("interactivity.css"),
        body=f"""<h1>{model_label} Disaggregated Serving — Interactivity vs Throughput</h1>
<div class="subtitle">vLLM {version_str} &middot; {len(configs)} deployment configs &middot; {len(sorted_conc)} concurrency levels</div>

<div class="side-overlay" id="overlay"></div>
<div class="side-panel" id="sidePanel">
  <div class="side-panel-resize" id="sidePanelResize"></div>
  <div class="side-panel-header">
    <span id="sidePanelTitle"></span>
    <button class="side-panel-close" id="sidePanelClose">Close</button>
  </div>
  <iframe id="sidePanelFrame"></iframe>
</div>

<div id="results-root">
<div id="root"></div>

{script}
{yaml_sections_html}
<!-- RESULTS-END -->
</div>""",
    )

    with open(output_path, 'w') as f:
        f.write(html)
    return output_path
