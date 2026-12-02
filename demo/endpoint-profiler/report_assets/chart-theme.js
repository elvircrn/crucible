// Chart themes arrive as the CHART_THEMES const from the page's data island.
let chartThemeMode = 'dark';
function chartTheme() { return CHART_THEMES[chartThemeMode]; }
function seriesColor(i) { const s = chartTheme().series; return s[((i % s.length) + s.length) % s.length]; }
function withAlpha(hex, alpha) {
  const n = parseInt(hex.slice(1), 16);
  return alpha >= 1 ? hex : 'rgba(' + (n >> 16) + ',' + ((n >> 8) & 255) + ',' + (n & 255) + ',' + alpha + ')';
}
const chartThemeListeners = [];
function onChartThemeChange(fn) { chartThemeListeners.push(fn); }
(() => {
  const query = matchMedia('(prefers-color-scheme: light)');
  chartThemeMode = query.matches ? 'light' : 'dark';
  query.addEventListener('change', () => {
    const mode = query.matches ? 'light' : 'dark';
    if (mode === chartThemeMode) return;
    chartThemeMode = mode;
    chartThemeListeners.forEach(fn => fn());
    document.dispatchEvent(new CustomEvent('charttheme'));
  });
})();

// End-of-line direct labels with collision avoidance: one annotation per
// trace at its last point, pushed apart to a 14px minimum gap.  Only traces
// whose last point sits at the plot's right edge get a label; the legend
// carries the rest.  Pixel math reads the rendered axes, so the caller must
// re-run it after zoom, resize, or legend toggles.
function drawEndLabels(gd, entries) {
  if (!gd._fullLayout) return;
  const xa = gd._fullLayout.xaxis, ya = gd._fullLayout.yaxis;
  const axisPx = (ax, v) => {
    let t = v;
    if (ax.type === 'log') t = Math.log10(Math.max(v, Number.MIN_VALUE));
    return ax._offset + (t - ax.range[0]) / (ax.range[1] - ax.range[0]) * ax._length;
  };
  const annotations = [];
  if (entries.length && entries.length <= 12 && xa._length >= 380) {
    const rightEdge = xa._offset + xa._length;
    const bottom = ya._offset + ya._length;
    const ends = entries
      .filter(e => Number.isFinite(e.x) && Number.isFinite(e.y))
      .map(e => ({ ...e, px: axisPx(xa, e.x), py: axisPx(ya, e.y) }))
      .filter(e => rightEdge - e.px <= 6)
      .sort((a, b) => a.py - b.py);
    let previous = -Infinity;
    for (const e of ends) {
      const ly = Math.min(Math.max(e.py, previous + 14), bottom - 4);
      previous = ly;
      annotations.push({
        x: e.x, y: e.y, xref: 'x', yref: 'y', text: e.text,
        showarrow: false, xanchor: 'left', yanchor: 'middle',
        xshift: 10, yshift: ly - e.py,
        font: { size: 11, color: chartTheme().ink2 },
      });
    }
  }
  Plotly.relayout(gd, { annotations });
}

// Legend names come from Prometheus labels and run long; the legend shows a
// truncated form and the hovercard keeps the full one.  Both ends stay: the
// head carries the run and metric, the tail the label fragment (a pod hash,
// a quantile) that actually tells series apart.
function legendName(name, maxLength = 30) {
  if (name.length <= maxLength) return name;
  return name.slice(0, maxLength - 13) + '…' + name.slice(-12);
}

// Truncation must never merge two series into one legend string: names that
// differ only inside the dropped window (an rx/tx metric name) would render
// as the same label.  Colliding entries widen their kept window until the
// strings split or the full name shows; identical full names can never
// split, so the repeats take an occurrence number — no two legend entries
// may read the same string.
function uniqueLegendNames(names, maxLength = 30) {
  const limits = names.map(() => maxLength);
  const shorts = names.map((name, i) => legendName(name, limits[i]));
  for (let round = 0; round < 40; round++) {
    const groups = new Map();
    shorts.forEach((short, i) => {
      if (!groups.has(short)) groups.set(short, []);
      groups.get(short).push(i);
    });
    let collided = false;
    for (const idxs of groups.values()) {
      if (idxs.length < 2) continue;
      collided = true;
      idxs.forEach(i => {
        limits[i] = Math.min(limits[i] + 12, names[i].length);
        shorts[i] = legendName(names[i], limits[i]);
      });
    }
    if (!collided) break;
  }
  let renumbered = true;
  while (renumbered) {
    renumbered = false;
    const seen = new Map();
    for (let i = 0; i < shorts.length; i++) {
      const count = (seen.get(shorts[i]) || 0) + 1;
      seen.set(shorts[i], count);
      if (count > 1) { shorts[i] += ' (' + count + ')'; renumbered = true; }
    }
  }
  return shorts;
}

// Widening cannot split identical full names; each colliding entry takes
// its hint (the metric name from the expr, a config key) so the legend
// still says where the line came from.  Only the colliding entries are
// rewritten; the return value is the same array.
function disambiguateNames(names, hints) {
  const groups = new Map();
  names.forEach((name, i) => {
    if (!groups.has(name)) groups.set(name, []);
    groups.get(name).push(i);
  });
  for (const idxs of groups.values()) {
    if (idxs.length < 2) continue;
    idxs.forEach(i => { if (hints[i]) names[i] += ' · ' + hints[i]; });
  }
  return names;
}

// A pair of queries can return series with identical label sets (an rx/tx
// metric pair); the metric name in the expr is the only discriminator left.
// The tag is the '_' separated tokens of the metric name that no twin
// shares, so an NVLink tx/rx pair tags its series "TX" and "RX".  The
// label-set index is memoized on the queries array: recomputing it per
// series would be quadratic in the panel's series count.
function labelSetKey(s) {
  return Object.entries(s.labels || {})
    .filter(([k]) => k !== '__name__')
    .map(([k, v]) => k + '=' + v).sort().join(',');
}

// The series name an expr names.  A matcher-wrapped identifier (m{...},
// m[1m]) is the series; rate()/sum() only open a call, and by-clauses name
// grouping labels, not series.  With no matcher the longest identifier that
// does not open a call stands in: metric names outgrow the wrappers around
// them, so sum by(name) (llm_d_epp_x) yields the series, not "by".
function metricIdent(expr) {
  const src = String(expr || '').replace(/\b(?:by|without|on|ignoring)\s*\([^)]*\)/g, '');
  let tokens = src.match(/[A-Za-z_:][A-Za-z0-9_:]*(?=\s*[{\[])/g);
  if (!tokens) tokens = src.match(/[A-Za-z_:][A-Za-z0-9_:]*(?!\s*\()/g) || [];
  return tokens.reduce((best, token) => token.length > best.length ? token : best, '');
}

function twinMetricTag(q, s, queries) {
  if (!queries) return '';
  if (!queries._twinIdx) {
    const idx = new Map();
    for (const qq of queries) {
      for (const os of qq.series) {
        const key = labelSetKey(os);
        if (!idx.has(key)) idx.set(key, new Set());
        idx.get(key).add(qq);
      }
    }
    queries._twinIdx = idx;
  }
  const twins = queries._twinIdx.get(labelSetKey(s));
  if (!twins) return '';
  const mine = metricIdent(q.expr);
  if (!mine) return '';
  const shared = new Set();
  let hasTwin = false;
  for (const other of twins) {
    if (other === q) continue;
    hasTwin = true;
    metricIdent(other.expr).split('_').forEach(tok => shared.add(tok));
  }
  if (!hasTwin) return '';
  const diff = mine.split('_').filter(tok => !shared.has(tok));
  return diff.length ? diff.join('_') : mine;
}

// Keys whose values differ between one query's series — memoized on the
// query so a panel of n series costs O(n·labels), not O(n²·labels).  A key
// present on only some series counts as varying: absence is a value.
function varyingKeys(q) {
  if (!q._varyingKeys) {
    const vals = new Map();
    for (const os of q.series) {
      for (const key of Object.keys(os.labels || {})) {
        if (!vals.has(key)) vals.set(key, new Set());
      }
    }
    for (const os of q.series) {
      for (const [key, set] of vals) set.add((os.labels || {})[key]);
    }
    const varying = new Set();
    vals.forEach((set, key) => { if (set.size > 1) varying.add(key); });
    q._varyingKeys = varying;
  }
  return q._varyingKeys;
}

// A horizontal legend below the plot never covers the data.  Plotly wraps
// its entries at the plot width, so the bottom margin is sized from the
// expected row count; row height and per-character width are measured
// against the vendored bundle at font size 9.  Beyond six rows the margin
// would starve the plot area, so the reserve caps and the overflow clips
// at the panel edge instead.
function belowPlotLegend(t, names, availWidth, plotH, topMargin) {
  const tickBottom = 36;
  const entryPx = name => 46 + name.length * 5.5;
  const rows = Math.max(1, Math.ceil(names.reduce((sum, name) => sum + entryPx(name), 0) / Math.max(availWidth, 60)));
  const bottom = tickBottom + 4 + Math.min(rows, 6) * 20 + 6;
  const plotAreaH = Math.max(plotH - topMargin - bottom, 60);
  return {
    legend: {
      orientation: 'h', x: 0, xanchor: 'left',
      y: -(tickBottom + 4) / plotAreaH, yanchor: 'top',
      font: { size: 9, color: t.ink2 },
      bgcolor: 'transparent', borderwidth: 0,
      itemsizing: 'constant', itemwidth: 30,
      itemclick: 'toggle', itemdoubleclick: 'toggleothers',
    },
    bottomMargin: bottom,
    rows,
  };
}

// Truncated legend entries carry the full series name in a native tooltip:
// the hovercard names a line, the legend is where several are compared.
// Plotly lays one g.traces per data-order trace, so the entry index maps
// straight back to the trace.
function legendTooltips(plot) {
  plot.querySelectorAll('.legend g.traces').forEach((entry, i) => {
    const trace = plot.data[i];
    if (!trace || !trace.customdata || !trace.customdata.length) return;
    let title = entry.querySelector('title');
    if (!title) {
      title = document.createElementNS('http://www.w3.org/2000/svg', 'title');
      entry.appendChild(title);
    }
    title.textContent = trace.customdata[0];
  });
}
