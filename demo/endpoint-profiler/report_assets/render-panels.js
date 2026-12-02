// Renders one dashboard's {panels, rows} payload into a container.  The
// host page supplies Plotly and the chart-theme script.  Each call replaces
// the container's contents with a self-contained render (its own queue and
// redraw set), and the panel registry never tracks detached panels, so a
// container can be re-rendered — the report's side panel — without
// stacking redraw listeners or refitting orphaned plots.
const panelViews = new Set();
onChartThemeChange(() => panelViews.forEach(view => {
  if (view.container.isConnected) view.redraw();
}));

const UNIT_LABEL = {
  tps: 'tokens/s',
  reqps: 'requests/s',
  ops: 'ops/s',
  percentunit: '%',
  percent: '%',
  s: 'seconds',
  bytes: 'bytes',
  Bps: 'bytes/s',
  watt: 'watts',
  short: 'count',
};

function seriesLabel(q, s, queries) {
  // An rx/tx-style pair of queries returns series with identical labels;
  // the metric name from the expr is the only discriminator left.
  const tag = twinMetricTag(q, s, queries);
  const prefix = tag ? tag + ', ' : '';
  let l = q.legend;
  if (l) {
    for (const [k,v] of Object.entries(s.labels)) l = l.replace('{{'+k+'}}', v);
    if (!l.includes('{{')) return prefix + l;
  }
  // Varying labels sort first: truncation keeps the head, and the head must
  // carry what tells the series apart.
  const varying = varyingKeys(q);
  const parts = Object.entries(s.labels).filter(([k]) => k !== '__name__')
    .sort((a, b) => (varying.has(b[0]) ? 1 : 0) - (varying.has(a[0]) ? 1 : 0));
  return prefix + (parts.length ? parts.map(([k,v])=>k+'='+v).join(', ') : q.expr.slice(0,60));
}

function drawPanel(div) {
  const p = div._panelData;
  const allSeries = p.queries.flatMap(q => q.series.map(s => ({q, s})));
  const plotDiv = div.querySelector('.plot');
  const kept = allSeries.filter(x => x.s.values.length > 0);
  const fullNames = disambiguateNames(kept.map(x => seriesLabel(x.q, x.s, p.queries)),
                                      kept.map(x => metricIdent(x.q.expr)));
  const shortNames = uniqueLegendNames(fullNames);
  const traces = kept.map((x, i) => ({
    x: x.s.values.map(v => new Date(v[0] * 1000)),
    y: x.s.values.map(v => parseFloat(v[1])),
    name: shortNames[i],
    customdata: x.s.values.map(() => fullNames[i].replace(/, /g, ',\n')),
    type: 'scatter',
    mode: 'lines',
    line: { width: 1.75, color: seriesColor(i) },
    hovertemplate: '%{y}<extra>%{customdata}</extra>',
  }));
  const yTitle = UNIT_LABEL[p.unit] || p.unit || '';
  const allY = traces.flatMap(trace => trace.y).filter(Number.isFinite);
  const largestY = allY.reduce((largest, value) => Math.max(largest, value), -Infinity);
  const smallestY = allY.reduce((smallest, value) => Math.min(smallest, value), Infinity);
  const decimals = yTickDecimals(largestY, smallestY);
  const yFormat = `,.${decimals}f`;
  const widestLabel = Math.max(
    largestY.toLocaleString('en-US', {minimumFractionDigits: decimals, maximumFractionDigits: decimals}).length,
    smallestY.toLocaleString('en-US', {minimumFractionDigits: decimals, maximumFractionDigits: decimals}).length,
  );
  if (!window.Plotly) {
    plotDiv.innerHTML = '<div class="empty">Plotly unavailable</div>';
    return;
  }
  const t = chartTheme();
  const showLegend = !!div._showLegend;
  const legendFit = showLegend
    ? belowPlotLegend(t, traces.map(tr => tr.name), plotDiv.clientWidth - 96, plotDiv.clientHeight, 4)
    : null;
  Plotly.newPlot(plotDiv, traces, {
    // Without autosize Plotly draws a fixed 700x450 and Plots.resize stays a no-op.
    autosize: true,
    // Explicit px: under the index's parent-realm Plotly, isPlotDiv's
    // instanceof check fails on this document's divs, so autosize never
    // measures the container.
    width: plotDiv.clientWidth, height: plotDiv.clientHeight,
    margin: { l: Math.max(76, (widestLabel + 2) * 8), r: 16, t: 4, b: legendFit ? legendFit.bottomMargin : 40 },
    paper_bgcolor: 'transparent',
    plot_bgcolor: 'transparent',
    font: { color: t.ink2, size: 10, family: t.font_body },
    xaxis: { gridcolor: t.grid, linecolor: t.axis, tickformat: '%H:%M', exponentformat: 'none', showexponent: 'none',
              tickfont: { size: 10, color: t.muted, family: t.font_mono } },
    yaxis: { gridcolor: t.grid, linecolor: t.axis,
              title: yTitle ? { text: yTitle, font: { size: 10, color: t.ink2 } } : undefined,
              tickformat: yFormat, hoverformat: yFormat, exponentformat: 'none', showexponent: 'none', separatethousands: true, automargin: true,
              tickfont: { size: 10, color: t.muted, family: t.font_mono } },
    legend: legendFit ? legendFit.legend : { font: { size: 9, color: t.ink2 } },
    // Long pod/rank names otherwise cover the data; the panel button
    // reveals a legend below the plot instead.
    showlegend: showLegend,
    hovermode: 'x unified',
    hoverlabel: { bgcolor: t.surface, bordercolor: t.hair, font: { size: 11, color: t.ink } },
    uirevision: p.id,
    dragmode: 'pan',
  // Wheel scrolls the page; zoom stays on the modebar tools.  Wheel-zoom
  // centers on the cursor, so an attempted page scroll instead shoves the
  // data off to one side.
  }, { responsive: true, displayModeBar: true, displaylogo: false, scrollZoom: false, modeBarButtonsToRemove: ['lasso2d','select2d'] }).then(() => legendTooltips(plotDiv));
}

function renderPanelsInto(container, panels, rows) {
  for (let i = interactivePlots.length - 1; i >= 0; i--)
    if (!interactivePlots[i].panel.isConnected) interactivePlots.splice(i, 1);
  panelViews.forEach(view => { if (!view.container.isConnected) panelViews.delete(view); });
  container.replaceChildren();

  // Every panel renders at load, time-sliced across frames: one synchronous
  // pass over dozens of charts blocks the page, and deferring renders to
  // scroll pops charts in mid-scroll.
  const drawn = new Set();
  const renderQueue = [];
  let renderDraining = false;
  function drainRenderQueue() {
    renderDraining = false;
    const deadline = performance.now() + 8;
    while (renderQueue.length && performance.now() < deadline) {
      const div = renderQueue.shift();
      drawn.add(div);
      drawPanel(div);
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
  function renderPanel(grid, pid, p) {
    const div = document.createElement('div');
    div.className = 'panel';
    div.innerHTML = panelHeaderHtml(p.title);

    const allSeries = p.queries.flatMap(q => q.series.map(s => ({q, s})));
    const hasData = allSeries.some(x => x.s.values.length > 0 && x.s.values.some(v => !isNaN(parseFloat(v[1]))));

    if (!hasData) {
      div.innerHTML += '<div class="empty">No data</div>';
      grid.appendChild(div);
      return;
    }

    const plotDiv = document.createElement('div');
    plotDiv.className = 'plot';
    div.appendChild(plotDiv);
    grid.appendChild(div);
    makePanelInteractive(div, plotDiv);
    div._panelData = p;
    div._redraw = () => drawPanel(div);
    queuePanelRender(div);
  }
  scaffoldRows(container, rows, panels, renderPanel);
  panelViews.add({ container, redraw: () => drawn.forEach(drawPanel) });
}
