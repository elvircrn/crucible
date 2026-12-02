// The interactivity chart page's script.  The host page supplies the
// data island (SHAPES..STAT_KEYS, CHART_DEFAULTS, GPUS_PER_NODE,
// NORMALIZED_METRICS) and the chart-theme script before this file.
function baseLayoutDefaults() {
  const t = chartTheme();
  return {
    // Without autosize Plotly draws a fixed 700x450 and Plots.resize stays a no-op.
    autosize: true,
    dragmode: 'pan',
    paper_bgcolor: t.surface,
    plot_bgcolor: t.surface,
    font: { family: t.font_body, size: 12, color: t.ink2 },
    margin: { t: 40, r: 24, b: 56, l: 72 },
    xaxis: { gridcolor: t.grid, zerolinecolor: t.axis, linecolor: t.axis, ticks: 'outside', ticklen: 4, tickwidth: 1, tickcolor: t.axis,
              tickfont: { size: 11, color: t.muted, family: t.font_mono } },
    yaxis: { gridcolor: t.grid, zerolinecolor: t.axis, linecolor: t.axis, ticks: 'outside', ticklen: 4, tickwidth: 1, tickcolor: t.axis,
              tickfont: { size: 11, color: t.muted, family: t.font_mono } },
    legend: { bgcolor: 'rgba(0,0,0,0)', borderwidth: 0, font: { size: 11, color: t.ink2 } },
    hoverlabel: { bgcolor: t.surface, bordercolor: t.hair, font: { size: 12, color: t.ink } },
    modebar: { color: t.muted, activecolor: t.ink2, bgcolor: 'rgba(0,0,0,0)' },
    hovermode: 'closest',
  };
}
let LAYOUT_DEFAULTS = baseLayoutDefaults();

const DECODE_NORMALIZED_METRICS = new Set(NORMALIZED_METRICS.decode);
const PREFILL_NORMALIZED_METRICS = new Set(NORMALIZED_METRICS.prefill);
const TOTAL_NORMALIZED_METRICS = new Set(NORMALIZED_METRICS.total);
const CONFIG_KEYS = Object.keys(CONFIGS);
const ACTIVE_CONFIGS = new Set(CONFIG_KEYS);
const ACTIVE_CONCURRENCIES = new Set(CONCURRENCIES);
const COLORS = {};
function refreshConfigColors() { CONFIG_KEYS.forEach((cfg, i) => COLORS[cfg] = seriesColor(i)); }
refreshConfigColors();

onChartThemeChange(() => {
  LAYOUT_DEFAULTS = baseLayoutDefaults();
  refreshConfigColors();
  allCharts.forEach(chart => chart.update());
});

// Series keys look like "<campaign>-<overlay>-<tool>[-rN]"; the tool segment
// drives the report's per-benchmark tabs.
const toolOf = cfg => {
  const base = cfg.replace(/-r\d+$/, '');
  return base.slice(base.lastIndexOf('-') + 1);
};
// Tools produce disjoint metric sets (aiperf reports prefill rates, nyann does
// not), so axis dropdowns list only what the active tool's runs carry.
function metricsForTool(tool) {
  const produced = new Set();
  for (const cfg of CONFIG_KEYS) {
    if (tool && toolOf(cfg) !== tool) continue;
    for (const c of CONCURRENCIES) {
      const sample = DATA[cfg]?.[c];
      if (sample) Object.keys(sample).forEach(metric => produced.add(metric));
    }
  }
  return AXIS_METRICS.filter(metric => produced.has(metric));
}
let RESULTS_TOOL = null;

function refreshSummaryVisibility() {
  document.querySelectorAll('tr[data-cfg][data-conc]').forEach(row => {
    const toolShown = !RESULTS_TOOL || toolOf(row.dataset.cfg) === RESULTS_TOOL;
    row.style.display = toolShown && ACTIVE_CONFIGS.has(row.dataset.cfg)
      && ACTIVE_CONCURRENCIES.has(row.dataset.conc) ? '' : 'none';
  });
}

function refreshYamlVisibility() {
  let anyShown = false;
  document.querySelectorAll('.yaml-section[data-cfg]').forEach(section => {
    const shown = !RESULTS_TOOL || toolOf(section.dataset.cfg) === RESULTS_TOOL;
    section.style.display = shown ? '' : 'none';
    anyShown = anyShown || shown;
  });
  document.querySelectorAll('.yaml-region').forEach(node => {
    node.style.display = anyShown ? '' : 'none';
  });
}

window.setResultsTool = tool => {
  RESULTS_TOOL = tool || null;
  allCharts.forEach(chart => chart.refreshTool());
  refreshSummaryVisibility();
  refreshYamlVisibility();
};

const root = document.getElementById('root');
const sidePanel = document.getElementById('sidePanel');
const sidePanelFrame = document.getElementById('sidePanelFrame');
const sidePanelTitle = document.getElementById('sidePanelTitle');
const overlay = document.getElementById('overlay');

// Dashboards load through srcdoc, not blob URLs: srcdoc content inherits the
// page's origin, so the reports keep working when opened straight from disk
// (file://), where browsers treat every document as a unique origin and
// refuse blob: navigations and cross-frame Plotly access.
const htmlCache = {};

// Pre-decode all dashboards in the background so clicks are instant
setTimeout(() => {
  for (const [key, b64] of Object.entries(DASHBOARDS)) {
    const bin = atob(b64);
    const bytes = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
    htmlCache[key] = new TextDecoder().decode(bytes);
  }
}, 100);

function openDashboard(cfg, conc) {
  const key = cfg + '_' + conc;
  sidePanelTitle.textContent = `${CONFIGS[cfg].label} @ c${C_LABELS[conc]} — Dashboard`;
  if (!DASHBOARDS[key]) {
    // A point can exist before its monitoring export lands (or after a failed
    // one); say so instead of silently ignoring the click. The closing body
    // tag stays split so no page-level closing-tag splice can ever match
    // inside this string.  srcdoc does not inherit the page's CSS variables,
    // so the tokens are read at click time.
    const t = chartTheme();
    sidePanelFrame.srcdoc = '<body style="margin:24px;font-family:' + t.font_body + ';'
      + 'color:' + t.ink2 + ';font-size:14px;background:' + t.bg + ';">No monitoring data was recorded for this run.</'
      + 'body>';
    sidePanel.classList.add('open');
    overlay.classList.add('open');
    return;
  }
  if (!htmlCache[key]) {
    const bin = atob(DASHBOARDS[key]);
    const bytes = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
    htmlCache[key] = new TextDecoder().decode(bytes);
  }
  sidePanelFrame.srcdoc = htmlCache[key];
  sidePanel.classList.add('open');
  overlay.classList.add('open');
}

function closeDashboard() {
  sidePanel.classList.remove('open');
  overlay.classList.remove('open');
  sidePanelFrame.removeAttribute('srcdoc');
  sidePanelFrame.src = 'about:blank';
}

document.getElementById('sidePanelClose').addEventListener('click', closeDashboard);
overlay.addEventListener('click', closeDashboard);
document.addEventListener('keydown', e => { if (e.key === 'Escape') closeDashboard(); });

(function() {
  const resizer = document.getElementById('sidePanelResize');
  const dragOverlay = document.createElement('div');
  dragOverlay.style.cssText = 'position:fixed;inset:0;z-index:10000;cursor:col-resize;display:none;';
  document.body.appendChild(dragOverlay);

  function stopDrag() {
    dragOverlay.style.display = 'none';
    document.removeEventListener('mousemove', onMove);
    document.removeEventListener('mouseup', stopDrag);
    dragOverlay.removeEventListener('mousemove', onMove);
    dragOverlay.removeEventListener('mouseup', stopDrag);
  }
  function onMove(e) {
    const w = window.innerWidth - e.clientX;
    sidePanel.style.width = Math.max(300, Math.min(w, window.innerWidth - 100)) + 'px';
    // The iframe's content window gets no resize event when its box
    // changes; the embedded dashboard listens for this poke to re-fit.
    try { sidePanelFrame.contentWindow.dispatchEvent(new Event('resize')); } catch (err) {}
  }
  resizer.addEventListener('mousedown', e => {
    e.preventDefault();
    dragOverlay.style.display = 'block';
    document.addEventListener('mousemove', onMove);
    document.addEventListener('mouseup', stopDrag);
    dragOverlay.addEventListener('mousemove', onMove);
    dragOverlay.addEventListener('mouseup', stopDrag);
  });
})();

function attachClickHandler(plotEl) {
  plotEl.on('plotly_click', function(eventData) {
    const pt = eventData.points[0];
    const cfg = pt.data?.meta;
    // Must match buildTraces' filter exactly, or pointIndex maps to the wrong
    // concurrency once the concurrency filter buttons hide some levels.
    const validConcs = CONCURRENCIES.filter(c => ACTIVE_CONCURRENCIES.has(c) && DATA[cfg] && DATA[cfg][c]);
    const conc = validConcs[pt.pointIndex];
    if (cfg && conc) openDashboard(cfg, conc);
  });
}

// Panel resizing: drag an edge or the corner. Width flows through the
// split-pane column logic so side-by-side charts keep sharing their line;
// height sets the panel directly.
function makePanelResizable(panel, plot, onResize) {
  const chartColumn = panel.closest('.chart-col');
  function apply(width, height) {
    if (width != null && chartColumn) setChartColumnWidth(chartColumn, width);
    if (height != null) panel.style.height = Math.max(300, height) + 'px';
  }
  for (const { cls, axis, label } of [
    { cls: 'resize-e', axis: 'x', label: 'Resize chart width' },
    { cls: 'resize-s', axis: 'y', label: 'Resize chart height' },
    { cls: 'resize-se', axis: 'xy', label: 'Resize chart' },
  ]) {
    const handle = document.createElement('div');
    handle.className = cls;
    handle.title = label;
    handle.setAttribute('role', 'separator');
    handle.setAttribute('aria-label', label);
    handle.tabIndex = 0;
    let startX = 0, startY = 0, startWidth = 0, startHeight = 0;
    handle.addEventListener('pointerdown', event => {
      event.preventDefault();
      startX = event.clientX; startY = event.clientY;
      startWidth = chartColumn ? chartColumn.getBoundingClientRect().width : 0;
      startHeight = panel.getBoundingClientRect().height;
      handle.setPointerCapture(event.pointerId);
      handle.classList.add('dragging');
    });
    handle.addEventListener('pointermove', event => {
      if (!handle.hasPointerCapture(event.pointerId)) return;
      apply(axis.includes('x') ? startWidth + event.clientX - startX : null,
            axis.includes('y') ? startHeight + event.clientY - startY : null);
    });
    for (const name of ['pointerup', 'pointercancel']) {
      handle.addEventListener(name, () => handle.classList.remove('dragging'));
    }
    handle.addEventListener('keydown', event => {
      const deltas = { ArrowLeft: [-50, 0], ArrowRight: [50, 0], ArrowUp: [0, -50], ArrowDown: [0, 50] }[event.key];
      if (!deltas) return;
      if (deltas[0] && !axis.includes('x')) return;
      if (deltas[1] && !axis.includes('y')) return;
      event.preventDefault();
      apply(deltas[0] && chartColumn ? chartColumn.getBoundingClientRect().width + deltas[0] : null,
            deltas[1] ? panel.getBoundingClientRect().height + deltas[1] : null);
    });
    panel.appendChild(handle);
  }
  // One resize per frame: column drags and window resizes otherwise run a
  // synchronous Plotly resize plus an end-label relayout per event.
  let resizeFrame = 0;
  new ResizeObserver(() => {
    if (!plot.data) return;
    cancelAnimationFrame(resizeFrame);
    resizeFrame = requestAnimationFrame(() => { Plotly.Plots.resize(plot); if (onResize) onResize(); });
  }).observe(panel);
}

function fixedAxis(values) {
  const finite = values.filter(Number.isFinite);
  if (!finite.length) return { tickformat: ',.2f', exponentformat: 'none', showexponent: 'none', automargin: true };
  const low = finite.reduce((value, item) => Math.min(value, item), Infinity);
  const high = finite.reduce((value, item) => Math.max(value, item), -Infinity);
  const span = high - low;
  const magnitude = Math.max(Math.abs(low), Math.abs(high));
  // Large ranges read best as compact SI ticks (25k, 22M); small ranges keep
  // fixed decimals so millisecond latencies and per-user rates stay exact.
  if (magnitude >= 1000) return { tickformat: ',.3~s', exponentformat: 'none', showexponent: 'none', automargin: true };
  const base = magnitude >= 100 ? 0 : magnitude >= 1 ? 2 : magnitude >= .01 ? 4 : 6;
  const ranged = span > 0 ? Math.max(0, Math.ceil(-Math.log10(span / 6)) + 1) : base;
  return { tickformat: `,.${Math.min(8, Math.max(base, ranged))}f`, exponentformat: 'none', showexponent: 'none', separatethousands: true, automargin: true };
}

// Candidates for direct end-of-line labels: each trace's last point, kept only
// when it sits at the data's right edge; drawEndLabels re-checks against the
// rendered geometry and drops whatever falls short of the pixel edge.
function endLabelEntries(traces) {
  const xs = traces.flatMap(trace => trace.x).filter(Number.isFinite);
  if (!xs.length) return [];
  const maxX = Math.max(...xs);
  const span = maxX - Math.min(...xs);
  const entries = [];
  traces.forEach((trace, i) => {
    if (trace.visible === 'legendonly') return;
    for (let j = trace.x.length - 1; j >= 0; j--) {
      if (!Number.isFinite(trace.x[j])) continue;
      if (Number.isFinite(trace.y[j]) && (span === 0 || maxX - trace.x[j] <= span * 0.02)) {
        entries.push({ text: trace.name, color: trace.line.color, x: trace.x[j], y: trace.y[j] });
      }
      break;
    }
  });
  return entries;
}

// ── Chart factory ──
function metricLabel(key) {
  return METRIC_LABELS[key] || key.replace(/_/g, ' ');
}

let gpuCostPerHour = 0;

function applyNorm(val, norm, meta) {
  if (val == null) return null;
  if (norm.startsWith('cost') && (val <= 0 || gpuCostPerHour <= 0)) return null;
  if (norm === 'decode') return meta.decodeGPUs > 0 ? val / meta.decodeGPUs : null;
  if (norm === 'prefill') return meta.prefillGPUs > 0 ? val / meta.prefillGPUs : null;
  if (norm === 'total') return meta.totalGPUs > 0 ? val / meta.totalGPUs : null;
  if (norm === 'cost_decode') return meta.decodeGPUs > 0 ? (meta.decodeGPUs * gpuCostPerHour * 1e6) / (val * 3600) : null;
  if (norm === 'cost_prefill') return meta.prefillGPUs > 0 ? (meta.prefillGPUs * gpuCostPerHour * 1e6) / (val * 3600) : null;
  if (norm === 'cost_total') return meta.totalGPUs > 0 ? (meta.totalGPUs * gpuCostPerHour * 1e6) / (val * 3600) : null;
  return val;
}

function normSuffix(norm) {
  if (norm === 'decode') return ' / decode GPU';
  if (norm === 'prefill') return ' / prefill GPU';
  if (norm === 'total') return ' / total GPU';
  if (norm === 'cost_decode') return ' ($/M tokens, decode)';
  if (norm === 'cost_prefill') return ' ($/M tokens, prefill)';
  if (norm === 'cost_total') return ' ($/M tokens, total)';
  return '';
}

function metricOptions(keys) {
  return keys.filter(k => METRICS[k]).map(k => ({
    value: k, text: metricLabel(k) + (METRICS[k].unit ? ` (${METRICS[k].unit})` : '')
  }));
}

function metricStats(metric, tool) {
  const available = new Set();
  for (const cfg of CONFIG_KEYS) {
    if (tool && toolOf(cfg) !== tool) continue;
    for (const c of CONCURRENCIES) {
      const sample = DATA[cfg]?.[c]?.[metric];
      if (sample) Object.keys(sample).forEach(key => available.add(key));
    }
  }
  return available;
}

function statOptionsForMetric(metric, tool) {
  const available = metricStats(metric, tool);
  const keys = STAT_KEYS.filter(s => available.has(s));
  return (keys.length ? keys : ['avg']).map(s => ({ value: s, text: s }));
}

function normOptionsForMetric(metric, axis) {
  const opts = [{ value: 'none', text: 'none' }];
  if (DECODE_NORMALIZED_METRICS.has(metric)) {
    opts.push({ value: 'decode', text: '/ decode GPUs' });
    opts.push({ value: 'total', text: '/ total GPUs' });
    if (axis === 'y') opts.push({ value: 'cost_decode', text: '$/M tok (decode GPUs)' });
  }
  if (PREFILL_NORMALIZED_METRICS.has(metric)) {
    opts.push({ value: 'prefill', text: '/ prefill GPUs' });
    opts.push({ value: 'total', text: '/ total GPUs' });
    if (axis === 'y') opts.push({ value: 'cost_prefill', text: '$/M tok (prefill GPUs)' });
  }
  if (TOTAL_NORMALIZED_METRICS.has(metric)) {
    opts.push({ value: 'total', text: '/ total GPUs' });
    if (axis === 'y') opts.push({ value: 'cost_total', text: '$/M tok (total GPUs)' });
  }
  return opts;
}

function setSelectOptions(sel, options, value) {
  sel.replaceChildren();
  options.forEach(o => {
    const opt = document.createElement('option');
    opt.value = o.value;
    opt.textContent = o.text;
    sel.appendChild(opt);
  });
  const values = new Set(options.map(o => o.value));
  sel.value = values.has(value) ? value : options[0]?.value;
  return sel.value;
}

function hoverText(cfg, c, d, identity) {
  const meta = CONFIGS[cfg];
  const out = d.output_token_throughput;
  const itl = d.inter_token_latency;
  const otpu = d.output_token_throughput_per_user;
  const ttft = d.time_to_first_token;
  const tpot = d.time_per_output_token;
  const e2e = d.request_latency;
  const norm = out && meta.decodeGPUs > 0 ? (out.avg / meta.decodeGPUs).toFixed(1) : '?';
  return `<b>${identity} @ c${C_LABELS[c]}</b><br>` +
    `Output: ${out?.avg?.toFixed(1) ?? '?'} tok/s (${norm} tok/s/decode GPU)<br>` +
    `ITL p50: ${itl?.p50?.toFixed(1) ?? '?'} ms · p99: ${itl?.p99?.toFixed(1) ?? '?'} ms<br>` +
    `Per-user: ${otpu?.avg?.toFixed(1) ?? '?'} tok/s/user<br>` +
    `TTFT p50: ${ttft ? (ttft.p50/1000).toFixed(1) : '?'}s · p99: ${ttft ? (ttft.p99/1000).toFixed(1) : '?'}s<br>` +
    `TPOT p90: ${tpot?.p90?.toFixed(1) ?? '?'} ms · E2E p90: ${e2e?.p90?.toFixed(1) ?? '?'} ms`;
}

const allCharts = [];

let draggedChartColumn = null;
function sameLineSiblingAfter(column) {
  let sibling = column.nextElementSibling;
  while (sibling) {
    if (Math.abs(sibling.getBoundingClientRect().top - column.getBoundingClientRect().top) < 4) return sibling;
    sibling = sibling.nextElementSibling;
  }
  return null;
}
// Split-pane resizing: a chart that shares its row line with a neighbor takes
// width from that neighbor when growing and gives it back when shrinking, so
// side-by-side charts never wrap out from under the drag. A chart alone on
// its line (stacked below another, or last in the row) resizes freely.
function setChartColumnWidth(column, width) {
  width = Math.max(360, width);
  const partner = sameLineSiblingAfter(column);
  if (partner) {
    const total = column.getBoundingClientRect().width + partner.getBoundingClientRect().width;
    width = Math.min(width, Math.max(360, total - 360));
    partner.style.width = Math.max(360, total - width) + 'px';
  }
  column.style.width = width + 'px';
}
function makeChartColumnMovable(container) {
  const columnId = container.dataset.chartColumnId || '';
  const handle = document.createElement('div');
  handle.className = 'chart-move-handle';
  handle.textContent = 'Drag chart to rearrange';
  handle.title = 'Drop beside a chart for side-by-side, or on its lower half to stack below';
  handle.draggable = true;
  handle.addEventListener('dragstart', event => {
    draggedChartColumn = container;
    container.classList.add('dragging');
    event.dataTransfer.effectAllowed = 'move';
    // Safari and Firefox refuse to start an HTML5 drag until data is set.
    event.dataTransfer.setData('text/plain', columnId);
  });
  handle.addEventListener('dragend', () => {
    draggedChartColumn = null;
    container.classList.remove('dragging');
  });
  container.addEventListener('dragenter', event => event.preventDefault());
  container.addEventListener('dragover', event => {
    event.preventDefault();
    if (!draggedChartColumn || draggedChartColumn === container) return;
    container.classList.add('drag-over');
    container.parentElement.insertBefore(draggedChartColumn, event.clientX < container.getBoundingClientRect().left + container.offsetWidth / 2 ? container : container.nextSibling);
  });
  container.addEventListener('dragleave', event => {
    if (!container.contains(event.relatedTarget)) container.classList.remove('drag-over');
  });
  container.addEventListener('drop', event => {
    event.preventDefault();
    container.classList.remove('drag-over');
    if (!draggedChartColumn || draggedChartColumn === container) return;
    // Dropping on a chart's lower half stacks the dragged chart below it at
    // full width; dropping beside it restores the side-by-side default.
    const bounds = container.getBoundingClientRect();
    draggedChartColumn.style.width = event.clientY > bounds.top + bounds.height / 2 ? '100%' : '';
  });
  container.appendChild(handle);
}

function makeChartRowDroppable(row) {
  row.addEventListener('dragenter', event => event.preventDefault());
  row.addEventListener('dragover', event => {
    if (event.target !== row || !draggedChartColumn) return;
    event.preventDefault();
    row.appendChild(draggedChartColumn);
  });
  row.addEventListener('drop', event => {
    if (event.target !== row) return;
    event.preventDefault();
  });
}

function createChart(container, defaults) {
  makeChartColumnMovable(container);
  const state = {
    xMetric: defaults.xMetric || 'output_token_throughput_per_user',
    xStat: defaults.xStat || 'avg',
    xNorm: defaults.xNorm || 'none',
    xLog: false,
    yMetric: defaults.yMetric || 'output_token_throughput',
    yStat: defaults.yStat || 'avg',
    yNorm: defaults.yNorm || 'decode',
    yLog: false,
    el: null,
  };

  // Controls
  const axisMetricOpts = metricOptions(AXIS_METRICS);
  const columnId = container.dataset.chartColumnId || '';

  // X row
  const xDiv = document.createElement('div');
  xDiv.className = 'axis-controls';
  xDiv.style.borderBottom = '1px solid var(--hair)';
  function mkSelIn(parent, label, options, value, onChange) {
    const lbl = document.createElement('label');
    lbl.textContent = label;
    const sel = document.createElement('select');
    options.forEach(o => {
      const opt = document.createElement('option');
      opt.value = o.value;
      opt.textContent = o.text;
      sel.appendChild(opt);
    });
    sel.value = value;
    sel.addEventListener('change', () => onChange(sel.value));
    lbl.appendChild(sel);
    parent.appendChild(lbl);
    return sel;
  }
  function mkCheck(parent, label, checked, onChange) {
    const lbl = document.createElement('label');
    const box = document.createElement('input');
    box.type = 'checkbox';
    box.checked = checked;
    box.addEventListener('change', () => onChange(box.checked));
    lbl.appendChild(box);
    lbl.appendChild(document.createTextNode(label));
    parent.appendChild(lbl);
  }

  const xMetricSel = mkSelIn(xDiv, 'X:', axisMetricOpts, state.xMetric, v => {
    state.xMetric = v;
    state.xStat = setSelectOptions(xStatSel, statOptionsForMetric(v, RESULTS_TOOL), state.xStat);
    state.xNorm = setSelectOptions(xNormSel, normOptionsForMetric(v, 'x'), state.xNorm);
    update();
  });
  const xStatSel = mkSelIn(xDiv, 'stat:', statOptionsForMetric(state.xMetric, RESULTS_TOOL), state.xStat, v => { state.xStat = v; update(); });
  const xNormSel = mkSelIn(xDiv, 'norm:', normOptionsForMetric(state.xMetric, 'x'), state.xNorm, v => { state.xNorm = v; update(); });
  mkCheck(xDiv, 'log', state.xLog, v => { state.xLog = v; update(); });
  state.xMetric = xMetricSel.value;
  state.xStat = xStatSel.value;
  state.xNorm = xNormSel.value;
  container.appendChild(xDiv);

  // Y row
  const yDiv = document.createElement('div');
  yDiv.className = 'axis-controls';
  const yMetricSel = mkSelIn(yDiv, 'Y:', axisMetricOpts, state.yMetric, v => {
    state.yMetric = v;
    state.yStat = setSelectOptions(yStatSel, statOptionsForMetric(v, RESULTS_TOOL), state.yStat);
    state.yNorm = setSelectOptions(yNormSel, normOptionsForMetric(v, 'y'), state.yNorm);
    update();
  });
  const yStatSel = mkSelIn(yDiv, 'stat:', statOptionsForMetric(state.yMetric, RESULTS_TOOL), state.yStat, v => { state.yStat = v; update(); });
  const yNormSel = mkSelIn(yDiv, 'norm:', normOptionsForMetric(state.yMetric, 'y'), state.yNorm, v => { state.yNorm = v; update(); });
  mkCheck(yDiv, 'log', state.yLog, v => { state.yLog = v; update(); });
  state.yMetric = yMetricSel.value;
  state.yStat = yStatSel.value;
  state.yNorm = yNormSel.value;
  container.appendChild(yDiv);

  // Panel
  const panel = document.createElement('div');
  panel.className = 'panel';
  panel.style.height = '500px';
  const plot = document.createElement('div');
  plot.className = 'plot';
  panel.appendChild(plot);
  container.appendChild(panel);
  makePanelResizable(panel, plot, () => drawEndLabels(plot, endLabelEntries(plot.data)));
  state.el = plot;

  function axisTitle(metric, stat, norm) {
    const name = metricLabel(metric);
    const unit = METRICS[metric]?.unit || '';
    const ss = stat === 'avg' ? '' : ` (${stat})`;
    const ns = normSuffix(norm);
    if (norm.startsWith('cost')) return `${name}${ss}${ns}`;
    return `${name}${ss}${ns} (${unit})`;
  }

  function buildTraces() {
    const keys = CONFIG_KEYS.filter(cfg => !RESULTS_TOOL || toolOf(cfg) === RESULTS_TOOL);
    const fullNames = keys.map(cfg => `${CONFIGS[cfg].label} (${CONFIGS[cfg].decodeGPUs} decode GPUs)`);
    const shortNames = uniqueLegendNames(fullNames);
    const traces = keys.map((cfg, i) => {
      const meta = CONFIGS[cfg];
      const validConcs = CONCURRENCIES.filter(c => ACTIVE_CONCURRENCIES.has(c) && DATA[cfg] && DATA[cfg][c]);
      return {
        x: validConcs.map(c => {
          const m = DATA[cfg][c][state.xMetric];
          return m ? applyNorm(m[state.xStat], state.xNorm, meta) : null;
        }),
        y: validConcs.map(c => {
          const m = DATA[cfg][c][state.yMetric];
          return m ? applyNorm(m[state.yStat], state.yNorm, meta) : null;
        }),
        // Points carry their concurrency: neither axis encodes it.
        text: validConcs.map(c => `c${C_LABELS[c]}`),
        hovertext: validConcs.map(c => hoverText(cfg, c, DATA[cfg][c], fullNames[i])),
        hoverinfo: 'text',
        mode: 'lines+markers+text',
        textposition: 'top center',
        textfont: { size: 10, color: chartTheme().ink2, family: chartTheme().font_mono },
        name: shortNames[i],
        customdata: validConcs.map(() => fullNames[i]),
        // Legend visibility survives redraws by series key, not trace index:
        // the tool filter changes which configs occupy which index.
        meta: cfg,
        line: { color: COLORS[cfg], width: 2 },
        marker: { size: 8, symbol: SHAPES[cfg], color: COLORS[cfg], line: { width: 2, color: chartTheme().surface } },
      };
    });
    return traces;
  }

  function getLayout(traces) {
    const t = chartTheme();
    const xValues = traces.flatMap(trace => trace.x).filter(value => value != null);
    const yValues = traces.flatMap(trace => trace.y).filter(value => value != null);
    // rangemode:'tozero' is invalid on log axes; log ticks need their own
    // format so decades do not render as fixed-decimal noise.
    const fixedX = state.xLog ? { tickformat: ',.4g', exponentformat: 'none', showexponent: 'none', automargin: true } : fixedAxis(xValues);
    const fixedY = state.yLog ? { tickformat: ',.4g', exponentformat: 'none', showexponent: 'none', automargin: true } : fixedAxis(yValues);
    const yAxis = { ...LAYOUT_DEFAULTS.yaxis, ...fixedY, type: state.yLog ? 'log' : 'linear',
                     title: { text: axisTitle(state.yMetric, state.yStat, state.yNorm), font: { size: 11, color: t.ink2 } } };
    if (!state.yNorm.startsWith('cost') && !state.yLog) yAxis.rangemode = 'tozero';
    const labeled = endLabelEntries(traces);
    const endWidth = labeled.length && labeled.length <= 12 ? Math.min(200, Math.max(...labeled.map(e => e.text.length)) * 6.4 + 24) : 24;
    // The legend wraps at the plot width and grows up from the plot area, so
    // the top margin reserve tracks the expected row count; the title is
    // pinned to the container top because its auto position centers in the
    // margin and lands on the legend once the reserve grows.
    const legendAvail = Math.max(state.el.clientWidth - LAYOUT_DEFAULTS.margin.l - endWidth, 60);
    const legendRows = Math.min(Math.max(1, Math.ceil(traces.reduce((sum, tr) => sum + 46 + (tr.name || '').length * 6.2, 0) / legendAvail)), 5);
    return {
      ...LAYOUT_DEFAULTS,
      title: { text: `${metricLabel(state.yMetric)}${normSuffix(state.yNorm)} vs ${metricLabel(state.xMetric)}${normSuffix(state.xNorm)}`, font: { size: 13, color: t.ink }, x: 0.01, xanchor: 'left', y: 0.98, yanchor: 'top' },
      xaxis: { ...LAYOUT_DEFAULTS.xaxis, ...fixedX, type: state.xLog ? 'log' : 'linear',
                title: { text: axisTitle(state.xMetric, state.xStat, state.xNorm), font: { size: 11, color: t.ink2 } } },
      yaxis: yAxis,
      legend: { ...LAYOUT_DEFAULTS.legend, orientation: 'h', y: 1, yanchor: 'bottom', x: 0 },
      margin: { ...LAYOUT_DEFAULTS.margin, t: 36 + legendRows * 24, r: endWidth },
    };
  }

  function update() {
    const traces = buildTraces();
    if (state.el.data) {
      const legendHidden = new Set(state.el.data
        .filter(old => old.visible === 'legendonly' || old.visible === false)
        .map(old => old.meta));
      traces.forEach(tr => { if (legendHidden.has(tr.meta)) tr.visible = 'legendonly'; });
    }
    Plotly.react(state.el, traces, getLayout(traces), { responsive: true, edits: { legendPosition: true }, displaylogo: false })
      .then(() => { drawEndLabels(state.el, endLabelEntries(state.el.data)); legendTooltips(state.el); });
  }

  // A tool switch must re-derive the axis selects, not just re-filter traces:
  // the opening tool's defaults can name a metric the new tool never produces.
  function applyAxis(tool, axis) {
    const metricSel = axis === 'x' ? xMetricSel : yMetricSel;
    const statSel = axis === 'x' ? xStatSel : yStatSel;
    const normSel = axis === 'x' ? xNormSel : yNormSel;
    const options = metricOptions(metricsForTool(tool));
    const fallback = (tool && TOOL_CHART_DEFAULTS[tool]?.[columnId]) || {};
    let metric = state[axis + 'Metric'], stat = state[axis + 'Stat'], norm = state[axis + 'Norm'];
    if (!options.some(option => option.value === metric)) {
      metric = fallback[axis + 'Metric'] || options[0]?.value;
      stat = fallback[axis + 'Stat'] || 'avg';
      norm = fallback[axis + 'Norm'] || 'none';
    }
    state[axis + 'Metric'] = setSelectOptions(metricSel, options, metric);
    state[axis + 'Stat'] = setSelectOptions(statSel, statOptionsForMetric(state[axis + 'Metric'], tool), stat);
    state[axis + 'Norm'] = setSelectOptions(normSel, normOptionsForMetric(state[axis + 'Metric'], axis), norm);
  }
  function refreshTool() {
    applyAxis(RESULTS_TOOL, 'x');
    applyAxis(RESULTS_TOOL, 'y');
    update();
  }

  const initialTraces = buildTraces();
  Plotly.newPlot(state.el, initialTraces, getLayout(initialTraces), { responsive: true, edits: { legendPosition: true }, displaylogo: false })
    .then(() => { drawEndLabels(state.el, endLabelEntries(state.el.data)); legendTooltips(state.el); });
  attachClickHandler(state.el);

  // Legend sync → table
  state.el.on('plotly_restyle', function() {
    state.el.data.forEach(trace => {
      if (!trace.meta) return;
      if (trace.visible === 'legendonly' || trace.visible === false) ACTIVE_CONFIGS.delete(trace.meta);
      else ACTIVE_CONFIGS.add(trace.meta);
    });
    refreshSummaryVisibility();
    drawEndLabels(state.el, endLabelEntries(state.el.data));
    legendTooltips(state.el);
  });

  const chart = { state, update, refreshTool };
  allCharts.push(chart);
  return chart;
}

// ── Top bar: hint + cost input ──
const topBar = document.createElement('div');
topBar.className = 'top-bar';
const hint = document.createElement('span');
hint.className = 'hint';
hint.textContent = 'Click any data point to open its Prometheus dashboard.';
topBar.appendChild(hint);
const concurrencyFilters = document.createElement('div');
concurrencyFilters.className = 'conc-filters';
const filterLabel = document.createElement('span');
filterLabel.textContent = 'Concurrency:';
filterLabel.className = 'filter-label';
concurrencyFilters.appendChild(filterLabel);
CONCURRENCIES.forEach(concurrency => {
  const button = document.createElement('button');
  button.className = 'conc-filter active';
  button.textContent = `c${C_LABELS[concurrency]}`;
  button.addEventListener('click', () => {
    ACTIVE_CONCURRENCIES.has(concurrency) ? ACTIVE_CONCURRENCIES.delete(concurrency) : ACTIVE_CONCURRENCIES.add(concurrency);
    button.classList.toggle('active', ACTIVE_CONCURRENCIES.has(concurrency));
    allCharts.forEach(chart => chart.update());
    refreshSummaryVisibility();
  });
  concurrencyFilters.appendChild(button);
});
topBar.appendChild(concurrencyFilters);

root.appendChild(topBar);

// ── Charts: independently sized columns ──
const chartRow = document.createElement('div');
chartRow.className = 'chart-row';
root.appendChild(chartRow);
makeChartRowDroppable(chartRow);

const chartCol1 = document.createElement('div');
chartCol1.className = 'chart-col';
chartCol1.dataset.chartColumnId = 'throughput';
const chartCol2 = document.createElement('div');
chartCol2.className = 'chart-col';
chartCol2.dataset.chartColumnId = 'latency';
chartRow.appendChild(chartCol1);
chartRow.appendChild(chartCol2);

createChart(chartCol1, CHART_DEFAULTS.throughput);
createChart(chartCol2, CHART_DEFAULTS.latency);

// ── Cost input ──
const costWrap = document.createElement('label');
costWrap.style.cssText = 'color:var(--ink-2); font-family:var(--font-mono); font-size:11px; letter-spacing:.04em; display:flex; align-items:center; gap:6px; padding:12px 4px 4px;';
costWrap.textContent = '$/node/hr:';
const costInput = document.createElement('input');
costInput.type = 'number';
costInput.step = '0.01';
costInput.min = '0';
costInput.value = '21.68';
costInput.placeholder = '21.68';
costInput.style.cssText = 'background:var(--surface); color:var(--ink); border:1px solid var(--hair); padding:4px 8px; font-size:11px; width:80px; font-family:var(--font-mono);';
costInput.addEventListener('input', () => {
  gpuCostPerHour = (parseFloat(costInput.value) || 0) / GPUS_PER_NODE;
  allCharts.forEach(ch => {
    if (ch.state.xNorm.startsWith('cost') || ch.state.yNorm.startsWith('cost')) ch.update();
  });
});
gpuCostPerHour = (parseFloat(costInput.value) || 0) / GPUS_PER_NODE;
costWrap.appendChild(costInput);
root.appendChild(costWrap);

// ── Section 2: Sortable summary table ──
const sec2Hdr = document.createElement('div');
sec2Hdr.className = 'row-header';
sec2Hdr.innerHTML = '<span class="arrow">&#9660;</span> Data Summary';
const sec2Wrap = document.createElement('div');
sec2Wrap.id = 'sec-table';
sec2Hdr.addEventListener('click', () => { sec2Hdr.classList.toggle('collapsed'); sec2Wrap.classList.toggle('hidden'); });
root.appendChild(sec2Hdr);
root.appendChild(sec2Wrap);

(function() {
  const div = document.createElement('div');
  div.className = 'summary';
  const table = document.createElement('table');
  const thead = document.createElement('thead');
  const tbody = document.createElement('tbody');
  table.appendChild(thead);
  table.appendChild(tbody);

  const colDefs = [
    'Config', 'Concurrency', 'Prefill GPUs', 'Decode GPUs',
    'Prefill KV Cache (tokens)', 'Decode KV Cache (tokens)',
    'Output tok/s', 'Input tok/s', 'Total tok/s',
    'Output tok/s/GPU', 'Input tok/s/GPU', 'Total tok/s/GPU',
    'ITL p50 (ms)', 'ITL p99 (ms)', 'Per-user tok/s',
    'TTFT p50 (s)', 'TTFT p99 (s)',
    'TPOT p50 (ms)', 'TPOT p90 (ms)', 'E2E p90 (ms)',
    '$/M input', '$/M output',
  ];
  const headerRow = document.createElement('tr');
  colDefs.forEach((label, i) => {
    const th = document.createElement('th');
    th.textContent = label;
    th.dataset.col = i;
    th.dataset.label = label;
    th.addEventListener('click', () => sortTableBy(i, th));
    headerRow.appendChild(th);
  });
  thead.appendChild(headerRow);

  const costCells = [];

  for (const cfg of CONFIG_KEYS) {
    const meta = CONFIGS[cfg];
    const totalGPUs = meta.totalGPUs;
    for (const c of CONCURRENCIES) {
      if (!DATA[cfg] || !DATA[cfg][c]) continue;
      const d = DATA[cfg][c];
      const out = d.output_token_throughput;
      const inp = d.input_token_throughput;
      const total = d.total_token_throughput;
      const itl = d.inter_token_latency;
      const otpu = d.output_token_throughput_per_user;
      const ttft = d.time_to_first_token;
      const tpot = d.time_per_output_token;
      const e2e = d.request_latency;
      const outPerGpu = out && meta.decodeGPUs > 0 ? (out.avg / meta.decodeGPUs).toFixed(1) : '-';
      const inpPerGpu = inp && meta.prefillGPUs > 0 ? (inp.avg / meta.prefillGPUs).toFixed(1) : '-';
      const totalTps = total?.avg ?? ((out?.avg ?? 0) + (inp?.avg ?? 0));
      const totalPerGpu = totalTps > 0 && totalGPUs > 0 ? (totalTps / totalGPUs).toFixed(1) : '-';

      const tr = document.createElement('tr');
      tr.dataset.cfg = cfg;
      tr.dataset.conc = c;

      const kvCache = d._kv_cache_tokens;
      const kvStr = v => v == null ? '-' : typeof v === 'number' ? v.toLocaleString() : v;
      const prefillKvStr = kvStr(kvCache?.prefill);
      const decodeKvStr = kvStr(kvCache?.decode);

      const vals = [
        meta.label, C_LABELS[c], meta.prefillGPUs, meta.decodeGPUs,
        prefillKvStr, decodeKvStr,
        out?.avg?.toFixed(1) ?? '-', inp?.avg?.toFixed(1) ?? '-', totalTps > 0 ? totalTps.toFixed(1) : '-',
        outPerGpu, inpPerGpu, totalPerGpu,
        itl?.p50?.toFixed(1) ?? '-', itl?.p99?.toFixed(1) ?? '-',
        otpu?.avg?.toFixed(1) ?? '-',
        ttft ? (ttft.p50/1000).toFixed(1) : '-',
        ttft ? (ttft.p99/1000).toFixed(1) : '-',
        tpot?.p50?.toFixed(1) ?? '-', tpot?.p90?.toFixed(1) ?? '-',
        e2e?.p90?.toFixed(1) ?? '-',
        '-', '-',
      ];
      vals.forEach((v, i) => {
        const td = document.createElement('td');
        if (i === 0) {
          const swatch = document.createElement('span');
          swatch.className = 'swatch';
          swatch.dataset.cfg = cfg;
          swatch.style.background = COLORS[cfg];
          td.appendChild(swatch);
          td.appendChild(document.createTextNode(v));
          td.style.fontWeight = '500';
        } else {
          td.textContent = v;
        }
        if (i >= 9 && i <= 11) td.className = 'highlight';
        tr.appendChild(td);
      });

      const ci = colDefs.length;
      costCells.push({
        inpTd: tr.cells[ci-2],
        outTd: tr.cells[ci-1],
        inpTps: inp?.avg ?? 0,
        outTps: out?.avg ?? 0,
        prefillGPUs: meta.prefillGPUs,
        decodeGPUs: meta.decodeGPUs,
      });

      tbody.appendChild(tr);
    }
  }

  function costPerMTok(gpus, tps) {
    return (gpuCostPerHour > 0 && tps > 0) ? ((gpus * gpuCostPerHour * 1e6) / (tps * 3600)).toFixed(2) : '-';
  }
  function updateCostCols() {
    costCells.forEach(cc => {
      cc.inpTd.textContent = costPerMTok(cc.prefillGPUs, cc.inpTps);
      cc.outTd.textContent = costPerMTok(cc.decodeGPUs, cc.outTps);
    });
  }
  updateCostCols();
  costInput.addEventListener('input', updateCostCols);

  let sortCol = -1, sortAsc = true;
  function sortTableBy(col, th) {
    if (sortCol === col) sortAsc = !sortAsc;
    else { sortCol = col; sortAsc = true; }

    thead.querySelectorAll('th').forEach(h => h.textContent = h.dataset.label);
    th.textContent = th.dataset.label + (sortAsc ? ' \u25B2' : ' \u25BC');

    const cfgOrder = {};
    CONFIG_KEYS.forEach((k, i) => cfgOrder[k] = i);
    const rows = Array.from(tbody.querySelectorAll('tr'));
    rows.sort((a, b) => {
      const va = parseFloat(a.cells[col]?.textContent) || 0;
      const vb = parseFloat(b.cells[col]?.textContent) || 0;
      const diff = sortAsc ? va - vb : vb - va;
      if (diff !== 0) return diff;
      return cfgOrder[a.dataset.cfg] - cfgOrder[b.dataset.cfg];
    });
    rows.forEach(r => tbody.appendChild(r));
  }

  div.appendChild(table);
  sec2Wrap.appendChild(div);
  onChartThemeChange(() => {
    div.querySelectorAll('.swatch').forEach(swatch => { swatch.style.background = COLORS[swatch.dataset.cfg]; });
  });
})();

// data-initial-tool is set when the page opens on a benchmark tab; standalone
// pages keep every series.
const initialTool = document.getElementById('results-root')?.dataset.initialTool;
if (initialTool) setResultsTool(initialTool);
