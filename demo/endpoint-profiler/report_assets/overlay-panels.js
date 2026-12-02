// Renders the merged multi-run monitoring overlay into a container: a
// toolbar of run/concurrency filters above the scaffolded panels.  The
// host page supplies Plotly and the chart-theme script.  Each call replaces
// the container's contents; the view registry never tracks detached
// containers, so the report's side panel can re-render overlays.
const overlayViews = new Set();
onChartThemeChange(() => overlayViews.forEach(view => {
  if (view.container.isConnected) view.redraw();
}));

function renderOverlayInto(container, merged, rows, labels) {
  for (let i = interactivePlots.length - 1; i >= 0; i--)
    if (!interactivePlots[i].panel.isConnected) interactivePlots.splice(i, 1);
  overlayViews.forEach(view => { if (!view.container.isConnected) overlayViews.delete(view); });
  container.replaceChildren();

  // Labels and series keep their palette slot index, not a hex, so a scheme
  // flip re-resolves the color instead of leaving stale values in the DOM.
  const LABEL_SLOTS = {};
  labels.forEach((l, i) => { LABEL_SLOTS[l] = i; });
  const activeLabels = new Set(labels);
  // Dash is the second identity axis: the run/concurrency picks the color
  // (the toolbar filter swatch shows the same one), the metric within the
  // panel picks the dash.  Slots are assigned per panel so every chart
  // starts at solid; a page-wide counter drifts the patterns across charts
  // instead of separating the lines inside one.
  const DASH_STYLES = ['solid', 'dash', 'dot', 'dashdot', 'longdash', 'longdashdot'];

  // Keep the legend readable without losing the full identity.  A label such
  // as "sweep-id / c4-r1" becomes "c4-r1" when unique, or "run2 · c4-r1"
  // when multiple sweeps contain the same concurrency/rerun point.  The full
  // label remains available as a toolbar tooltip and in each trace hovercard.
  const SHORT_LABELS = {};
  const pointCounts = {};
  const sourceIds = {};
  labels.forEach(label => {
    const split = label.lastIndexOf(' / ');
    const point = split >= 0 ? label.slice(split + 3) : label;
    pointCounts[point] = (pointCounts[point] || 0) + 1;
  });
  labels.forEach(label => {
    const split = label.lastIndexOf(' / ');
    if (split < 0) { SHORT_LABELS[label] = label; return; }
    const source = label.slice(0, split);
    const point = label.slice(split + 3);
    if (!sourceIds[source]) sourceIds[source] = Object.keys(sourceIds).length + 1;
    SHORT_LABELS[label] = pointCounts[point] === 1 ? point : `run${sourceIds[source]} · ${point}`;
  });
  // A derived short can land on a string another label owns outright (both
  // "sweep / c4" and a bare "c4" shorten to "c4"); those keep their full
  // label so no two toolbar entries read the same.
  const shortCounts = {};
  labels.forEach(label => { shortCounts[SHORT_LABELS[label]] = (shortCounts[SHORT_LABELS[label]] || 0) + 1; });
  labels.forEach(label => { if (shortCounts[SHORT_LABELS[label]] > 1) SHORT_LABELS[label] = label; });
  function shortLabel(label) { return SHORT_LABELS[label] || label; }

  const toolbar = document.createElement('div');
  toolbar.className = 'toolbar';
  const toolbarLabel = document.createElement('span');
  toolbarLabel.className = 'toolbar-label';
  toolbarLabel.textContent = 'Run / concurrency';
  const filterRoot = document.createElement('span');
  filterRoot.id = 'concurrencyFilters';
  const showAll = document.createElement('button');
  showAll.id = 'showAll';
  showAll.textContent = 'All';
  const showNone = document.createElement('button');
  showNone.id = 'showNone';
  showNone.textContent = 'None';
  toolbar.appendChild(toolbarLabel);
  toolbar.appendChild(filterRoot);
  toolbar.appendChild(showAll);
  toolbar.appendChild(showNone);
  container.appendChild(toolbar);
  const root = document.createElement('div');
  root.id = 'root';
  container.appendChild(root);

  function applyConcurrencyFilter() {
    container.querySelectorAll('.plot[data-ready="true"]').forEach(plot => {
      const visible = (plot._traceConcurrencies || []).map(label => activeLabels.has(label));
      if (visible.length) Plotly.restyle(plot, { visible });
    });
    container.querySelectorAll('.concurrency-filter').forEach(button => button.classList.toggle('active', activeLabels.has(button.dataset.label)));
  }

  const filterButtons = [];
  labels.forEach(label => {
    const button = document.createElement('button');
    button.className = 'concurrency-filter active';
    button.dataset.label = label;
    button.title = label;
    // The swatch square carries the series color; the button itself stays in
    // the quiet/selected chrome so a scheme flip never repints the label.
    const swatch = document.createElement('span');
    swatch.className = 'swatch';
    button.appendChild(swatch);
    button.appendChild(document.createTextNode(shortLabel(label)));
    button.style.setProperty('--filter-color', seriesColor(LABEL_SLOTS[label]));
    button.addEventListener('click', () => { activeLabels.has(label) ? activeLabels.delete(label) : activeLabels.add(label); applyConcurrencyFilter(); });
    filterRoot.appendChild(button);
    filterButtons.push({ button, label });
  });
  showAll.addEventListener('click', () => { labels.forEach(label => activeLabels.add(label)); applyConcurrencyFilter(); });
  showNone.addEventListener('click', () => { activeLabels.clear(); applyConcurrencyFilter(); });

  function compactText(value, maxLength = 26) {
    const text = String(value || '');
    return text.length <= maxLength ? text : '…' + text.slice(-(maxLength - 1));
  }

  function metricSuffix(q, s, seriesIndex, queries) {
    // Labels constant across the query's series name the metric; labels that
    // vary between them name the series.  Dropping the varying ones collapses
    // the legend names and the dash slots onto one entry — dcgm per-device
    // series differ only in gpu/UUID-style labels.
    const varies = key => varyingKeys(q).has(key);
    const parts = [];
    const seen = [];
    const push = text => {
      if (parts.length >= 6 || seen.includes(text)) return;
      seen.push(text);
      parts.push(text);
    };
    // An rx/tx-style pair of queries returns series with identical labels, so
    // neither the labels nor a label-templated legend can tell them apart;
    // the metric name from the expr is the only discriminator left.
    const twinTag = twinMetricTag(q, s, queries);
    if (twinTag) push(compactText(twinTag, 34));
    let legend = q.legend;
    if (legend) {
      for (const [k,v] of Object.entries(s.labels)) legend = legend.replace('{{'+k+'}}', v);
      if (!legend.includes('{{') && legend.trim()) {
        const segments = legend.split('/').map(part => part.trim()).filter(Boolean);
        if (segments.length) push(compactText(segments[segments.length - 1]));
      }
    }
    if (!parts.length) {
      for (const key of ['quantile', 'percentile', 'stat', 'phase', 'pod', 'instance', 'engine']) {
        if (s.labels[key] != null && s.labels[key] !== '') push(`${key}=${compactText(s.labels[key])}`);
        if (parts.length === 2) break;
      }
    }
    for (const key of Object.keys(s.labels)) {
      if (s.labels[key] !== '' && varies(key)) push(`${key}=${compactText(s.labels[key])}`);
    }
    return parts.length ? parts.join(', ') : `series ${seriesIndex + 1}`;
  }

  function seriesName(label, q, s, seriesIndex, queries) {
    return shortLabel(label) + ' / ' + metricSuffix(q, s, seriesIndex, queries);
  }

  // Every panel renders at load, time-sliced across frames: one synchronous
  // pass over dozens of charts blocks the window, and deferring renders to
  // scroll pops charts in mid-scroll.  renderPlot stays on the div so a scheme
  // flip can redraw every panel.
  const renderedPanels = new Set();
  const renderQueue = [];
  let renderDraining = false;
  function drainRenderQueue() {
    renderDraining = false;
    const deadline = performance.now() + 8;
    while (renderQueue.length && performance.now() < deadline) {
      const div = renderQueue.shift();
      renderedPanels.add(div);
      div.renderPlot();
    }
    if (renderQueue.length) requestAnimationFrame(drainRenderQueue);
  }
  function queuePanelRender(div) {
    renderQueue.push(div);
    if (!renderDraining) {
      renderDraining = true;
      requestAnimationFrame(drainRenderQueue);
    }
  }

  overlayViews.add({
    container,
    redraw: () => {
      filterButtons.forEach(({button, label}) => button.style.setProperty('--filter-color', seriesColor(LABEL_SLOTS[label])));
      renderedPanels.forEach(div => div.renderPlot());
    },
  });

  function renderPanel(grid, pid, m) {
    const div = document.createElement('div');
    div.className = 'panel';
    div.innerHTML = panelHeaderHtml(m.title);

    let hasAny = false;
    for (const e of m.entries) {
      for (const q of e.panel.queries) {
        for (const s of q.series) {
          if (s.values.length > 0 && s.values.some(v => !isNaN(parseFloat(v[1])))) hasAny = true;
        }
      }
    }

    if (!hasAny) {
      div.innerHTML += '<div class="empty">No data</div>';
      grid.appendChild(div);
      return;
    }

    const plotDiv = document.createElement('div');
    plotDiv.className = 'plot';
    div.appendChild(plotDiv);
    grid.appendChild(div);
    // Attached once here, not inside renderPlot: the theme handler re-runs
    // renderPlot, and a second attachment would double every button toggle.
    makePanelInteractive(div, plotDiv);

    div.renderPlot = () => {
    const allY = [];
    for (const e of m.entries) for (const q of e.panel.queries) for (const s of q.series)
      for (const v of s.values) { const value = parseFloat(v[1]); if (Number.isFinite(value)) allY.push(value); }
    const largestY = allY.reduce((largest, value) => Math.max(largest, value), -Infinity);
    const smallestY = allY.reduce((smallest, value) => Math.min(smallest, value), Infinity);
    const decimals = yTickDecimals(largestY, smallestY);
    const yFormat = `,.${decimals}f`;
    const formattedLargest = largestY.toLocaleString('en-US', {minimumFractionDigits: decimals, maximumFractionDigits: decimals});
    const formattedSmallest = smallestY.toLocaleString('en-US', {minimumFractionDigits: decimals, maximumFractionDigits: decimals});
    const leftMargin = Math.max(76, (Math.max(formattedLargest.length, formattedSmallest.length) + 2) * 8);
    const hoverFormat = '%{y:' + yFormat + '}<extra>%{customdata}</extra>';
    const pending = [];
    for (const e of m.entries) {
      let si = 0;
      for (const q of e.panel.queries) {
        for (const s of q.series) {
          if (s.values.length === 0) continue;
          const t0 = s.values[0][0];
          const fullName = seriesName(e.label, q, s, si, e.panel.queries);
          const metricKey = `${q.expr}::${metricSuffix(q, s, si)}`;
          pending.push({ entry: e, query: q, series: s, t0, fullName, metricKey });
          si++;
        }
      }
    }
    const fullNames = disambiguateNames(pending.map(p => p.fullName), pending.map(p => metricIdent(p.query.expr)));
    const shortNames = uniqueLegendNames(fullNames);
    const metricSlots = new Map();
    pending.forEach(p => { if (!metricSlots.has(p.metricKey)) metricSlots.set(p.metricKey, metricSlots.size); });
    const traces = [];
    const traceConcurrencies = [];
    pending.forEach((p, i) => {
      const color = seriesColor(LABEL_SLOTS[p.entry.label]);
      const dash = DASH_STYLES[metricSlots.get(p.metricKey) % DASH_STYLES.length];
      // The hovercard breaks each label fragment onto its own line; one
      // long line clips at the plot edge and hides exactly the fragment
      // that tells the series apart.
      const hoverName = (fullNames[i] + ' · ' + p.entry.label).replace(/ · | \/ |, /g, '\n');
      traces.push({
        x: p.series.values.map(v => (v[0] - p.t0)),
        y: p.series.values.map(v => parseFloat(v[1])),
        name: shortNames[i],
        type: 'scatter',
        mode: 'lines',
        customdata: p.series.values.map(() => hoverName),
        // Series from one run/concurrency share that run's solid color;
        // the dash pattern separates the metrics within it when a panel
        // holds many lines.  Opacity shades would blur related metrics.
        line: { width: 1.75, color, dash },
        // Keep legend clicks independent.  The toolbar still filters all
        // traces belonging to the same run/concurrency label together.
        legendgroup: `${p.entry.label}::${i}`,
        hovertemplate: hoverFormat,
      });
      traceConcurrencies.push(p.entry.label);
    })

    const t = chartTheme();
    const legendFit = belowPlotLegend(t, traces.map(tr => tr.name), plotDiv.clientWidth - leftMargin - 16, plotDiv.clientHeight, 4);
    // Dense panels open without a legend: dozens of wrapped entries below the
    // plot read as noise and squeeze the plot area.  Hover names every line
    // and the panel button still reveals the legend on demand.
    const showLegend = div._showLegend === true || (div._showLegend == null && legendFit.rows <= 4);
    Plotly.newPlot(plotDiv, traces, {
      // Without autosize Plotly draws a fixed 700x450 and Plots.resize stays a no-op.
      autosize: true,
      // Explicit px: under the index's parent-realm Plotly, isPlotDiv's
      // instanceof check fails on this document's divs, so autosize never
      // measures the container.
      width: plotDiv.clientWidth, height: plotDiv.clientHeight,
      margin: { l: leftMargin, r: 16, t: 4, b: legendFit ? legendFit.bottomMargin : 30 },
      paper_bgcolor: 'transparent',
      plot_bgcolor: 'transparent',
      font: { color: t.ink2, size: 10, family: t.font_body },
      xaxis: { gridcolor: t.grid, linecolor: t.axis, title: 'seconds', tickformat: ',d', exponentformat: 'none', showexponent: 'none',
                tickfont: { size: 10, color: t.muted, family: t.font_mono } },
      yaxis: { gridcolor: t.grid, linecolor: t.axis, tickformat: yFormat, hoverformat: yFormat, exponentformat: 'none', showexponent: 'none', separatethousands: true, automargin: true,
                tickfont: { size: 10, color: t.muted, family: t.font_mono } },
      legend: legendFit ? legendFit.legend : { font: { size: 9, color: t.ink2 }, itemclick: 'toggle', itemdoubleclick: 'toggleothers' },
      // Every individual run/concurrency series stays clickable on or off;
      // the block lives below the plot so it never covers the data.  The
      // Legend button compacts dense panels.
      showlegend: showLegend,
      hovermode: 'x unified',
      hoverlabel: { bgcolor: t.surface, bordercolor: t.hair, font: { size: 11, color: t.ink } },
      uirevision: pid,
      dragmode: 'pan',
    }, { responsive: true, edits: { legendPosition: true }, displayModeBar: true, displaylogo: false, scrollZoom: false, modeBarButtonsToRemove: ['lasso2d','select2d'] }).then(() => {
      plotDiv._traceConcurrencies = traceConcurrencies;
      plotDiv.dataset.ready = 'true';
      legendTooltips(plotDiv);
      applyConcurrencyFilter();
    });
    };
    div._redraw = div.renderPlot;
    queuePanelRender(div);
  }

  scaffoldRows(root, rows, merged, renderPanel);
}
