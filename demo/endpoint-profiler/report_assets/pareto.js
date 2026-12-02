(() => {
  const section = document.getElementById('pareto-front-section');
  const controls = document.getElementById('pareto-controls');
  const rangeControls = document.getElementById('pareto-range-controls');
  const summary = document.getElementById('pareto-summary');
  const plot = document.getElementById('pareto-plot');
  const table = document.getElementById('pareto-table');
  const frontTable = document.getElementById('pareto-front-table');
  if (!section || !controls || !rangeControls || !summary || !plot || !table || !frontTable) return;

  const metricState = {
    xMetric: 'output_token_throughput_per_user', xStat: 'avg', xNorm: 'none', xGoal: 'max',
    yMetric: 'output_token_throughput', yStat: 'avg', yNorm: 'none', yGoal: 'max'
  };
  const fields = {};

  // A Pareto comparison is only meaningful between repeated runs of the same
  // benchmark workload; nyann and aiperf series must never share a frontier.
  const TOOLS = [...new Set(CONFIG_KEYS.map(toolOf))];
  const initialTool = document.getElementById('results-root')?.dataset.initialTool;
  const benchmarkState = { tool: TOOLS.includes(initialTool) ? initialTool
    : TOOLS.includes('aiperf') ? 'aiperf' : TOOLS[0] };

  function addField(key, label, options, selected) {
    const wrapper = document.createElement('label');
    wrapper.textContent = label;
    wrapper.style.cssText = 'display:flex;flex-direction:column;gap:3px;color:var(--ink-2);font-family:var(--font-mono);font-size:11px;letter-spacing:.04em';
    const select = document.createElement('select');
    select.style.cssText = 'background:var(--surface);color:var(--ink);border:1px solid var(--hair);padding:4px 6px;font:11px var(--font-mono);max-width:320px';
    options.forEach(option => {
      const item = document.createElement('option');
      item.value = option.value;
      item.textContent = option.text;
      select.appendChild(item);
    });
    select.value = selected;
    wrapper.appendChild(select);
    controls.appendChild(wrapper);
    fields[key] = select;
    return select;
  }
  function resetSelect(select, options, selected) {
    select.replaceChildren();
    options.forEach(option => {
      const item = document.createElement('option');
      item.value = option.value;
      item.textContent = option.text;
      select.appendChild(item);
    });
    select.value = options.some(option => option.value === selected) ? selected : options[0].value;
    return select.value;
  }
  function goalOptions() {
    return [{value:'max', text:'maximize'}, {value:'min', text:'minimize'}];
  }
  function defaultGoal(metric) {
    return /(latency|time_to_|duration|error_rate|error_count)/.test(metric) ? 'min' : 'max';
  }
  addField('benchmark', 'Benchmark', TOOLS.map(tool => ({value: tool, text: tool})), benchmarkState.tool);
  addField('xMetric', 'X metric', metricOptions(metricsForTool(benchmarkState.tool)), metricState.xMetric);
  addField('xStat', 'X statistic', statOptionsForMetric(metricState.xMetric, benchmarkState.tool), metricState.xStat);
  addField('xNorm', 'X normalization', normOptionsForMetric(metricState.xMetric, 'x'), metricState.xNorm);
  addField('xGoal', 'X objective', goalOptions(), metricState.xGoal);
  addField('yMetric', 'Y metric', metricOptions(metricsForTool(benchmarkState.tool)), metricState.yMetric);
  addField('yStat', 'Y statistic', statOptionsForMetric(metricState.yMetric, benchmarkState.tool), metricState.yStat);
  addField('yNorm', 'Y normalization', normOptionsForMetric(metricState.yMetric, 'y'), metricState.yNorm);
  addField('yGoal', 'Y objective', goalOptions(), metricState.yGoal);

  // Metric dropdowns list only what the selected benchmark produces; a
  // benchmark switch re-derives them instead of keeping the old tool's axes.
  function refreshBenchmark() {
    const tool = fields.benchmark.value;
    const defaults = (typeof TOOL_CHART_DEFAULTS !== 'undefined'
      && TOOL_CHART_DEFAULTS[tool]?.throughput) || {};
    for (const axis of ['x', 'y']) {
      const options = metricOptions(metricsForTool(tool));
      if (!options.some(option => option.value === metricState[axis + 'Metric'])) {
        metricState[axis + 'Metric'] = defaults[axis + 'Metric'] || options[0].value;
        metricState[axis + 'Stat'] = defaults[axis + 'Stat'] || 'avg';
        metricState[axis + 'Norm'] = defaults[axis + 'Norm'] || 'none';
      }
      metricState[axis + 'Metric'] = resetSelect(fields[axis + 'Metric'], options, metricState[axis + 'Metric']);
      metricState[axis + 'Stat'] = resetSelect(fields[axis + 'Stat'],
        statOptionsForMetric(metricState[axis + 'Metric'], tool), metricState[axis + 'Stat']);
      metricState[axis + 'Norm'] = resetSelect(fields[axis + 'Norm'],
        normOptionsForMetric(metricState[axis + 'Metric'], axis), metricState[axis + 'Norm']);
      metricState[axis + 'Goal'] = defaultGoal(metricState[axis + 'Metric']);
      fields[axis + 'Goal'].value = metricState[axis + 'Goal'];
    }
  }
  refreshBenchmark();

  function rangeField(label, selected) {
    const wrapper = document.createElement('label');
    wrapper.textContent = label;
    wrapper.style.cssText = 'display:flex;flex-direction:column;gap:3px;color:var(--ink-2);font-family:var(--font-mono);font-size:11px;letter-spacing:.04em';
    const select = document.createElement('select');
    select.style.cssText = 'background:var(--surface);color:var(--ink);border:1px solid var(--hair);padding:4px 6px;font:11px var(--font-mono)';
    CONCURRENCIES.forEach(concurrency => {
      const option = document.createElement('option');
      option.value = concurrency;
      option.textContent = concurrency;
      select.appendChild(option);
    });
    select.value = selected;
    wrapper.appendChild(select);
    rangeControls.appendChild(wrapper);
    return select;
  }
  const rangeFrom = rangeField('Concurrency from', CONCURRENCIES[0]);
  const rangeTo = rangeField('Concurrency to', CONCURRENCIES[CONCURRENCIES.length - 1]);

  function activeConcurrencies() {
    const low = Math.min(Number(rangeFrom.value.replace(/^c/, '')), Number(rangeTo.value.replace(/^c/, '')));
    const high = Math.max(Number(rangeFrom.value.replace(/^c/, '')), Number(rangeTo.value.replace(/^c/, '')));
    return CONCURRENCIES.filter(concurrency => {
      const value = Number(concurrency.replace(/^c/, ''));
      return value >= low && value <= high;
    });
  }
  function finiteValue(cfg, concurrency, metric, stat, norm) {
    const sample = DATA[cfg]?.[concurrency]?.[metric];
    if (!sample || !Number.isFinite(sample[stat])) return null;
    const value = applyNorm(sample[stat], norm, CONFIGS[cfg]);
    return Number.isFinite(value) ? value : null;
  }
  function chooseBest(points, state) {
    if (!points.length) return null;
    const orientedX = point => state.xGoal === 'max' ? point.x : -point.x;
    const orientedY = point => state.yGoal === 'max' ? point.y : -point.y;
    const xs = points.map(orientedX), ys = points.map(orientedY);
    const minX = Math.min(...xs), maxX = Math.max(...xs);
    const minY = Math.min(...ys), maxY = Math.max(...ys);
    const scale = (value, low, high) => high === low ? 1 : (value - low) / (high - low);
    return [...points].sort((a, b) => {
      const scoreA = scale(orientedX(a), minX, maxX) + scale(orientedY(a), minY, maxY);
      const scoreB = scale(orientedX(b), minX, maxX) + scale(orientedY(b), minY, maxY);
      return scoreB - scoreA || orientedX(b) - orientedX(a) || orientedY(b) - orientedY(a) || a.label.localeCompare(b.label);
    })[0];
  }
  function paretoFront(points, state) {
    const orientedX = point => state.xGoal === 'max' ? point.x : -point.x;
    const orientedY = point => state.yGoal === 'max' ? point.y : -point.y;
    const ordered = [...points].sort((a, b) =>
      orientedX(b) - orientedX(a) || orientedY(b) - orientedY(a) ||
      a.label.localeCompare(b.label) || a.n - b.n);
    let bestY = -Infinity;
    return ordered.filter(point => {
      const y = orientedY(point);
      if (y <= bestY) return false;
      bestY = y;
      return true;
    }).sort((a, b) => a.x - b.x);
  }
  function format(value) {
    return Number(value).toLocaleString(undefined, {maximumFractionDigits: 3});
  }
  function drawTable(selected, state) {
    const body = table.querySelector('tbody');
    body.replaceChildren();
    selected.forEach(point => {
      const row = document.createElement('tr');
      [point.concurrency, point.label, format(point.x), format(point.y)].forEach(value => {
        const cell = document.createElement('td');
        cell.textContent = value;
        row.appendChild(cell);
      });
      body.appendChild(row);
    });
  }
  function drawFrontTable(front) {
    const body = frontTable.querySelector('tbody');
    body.replaceChildren();
    front.forEach(point => {
      const row = document.createElement('tr');
      [point.label, point.concurrency, format(point.x), format(point.y)].forEach(value => {
        const cell = document.createElement('td');
        cell.textContent = value;
        row.appendChild(cell);
      });
      body.appendChild(row);
    });
  }
  function attachDashboardClick() {
    if (plot.__paretoDashboardClick || typeof plot.on !== 'function') return;
    plot.on('plotly_click', eventData => {
      const point = eventData?.points?.[0];
      const metadata = point?.customdata;
      if (!Array.isArray(metadata)) return;
      const cfg = metadata[0];
      const concurrency = metadata[1];
      if (cfg && concurrency) openDashboard(cfg, concurrency);
    });
    plot.__paretoDashboardClick = true;
  }
  function draw() {
    const state = {
      xMetric: fields.xMetric.value, xStat: fields.xStat.value, xNorm: fields.xNorm.value, xGoal: fields.xGoal.value,
      yMetric: fields.yMetric.value, yStat: fields.yStat.value, yNorm: fields.yNorm.value, yGoal: fields.yGoal.value
    };
    const selectedConcurrencies = activeConcurrencies();
    const benchmarkConfigs = CONFIG_KEYS.filter(cfg => toolOf(cfg) === fields.benchmark.value);
    const points = [];
    benchmarkConfigs.forEach(cfg => selectedConcurrencies.forEach(concurrency => {
      const x = finiteValue(cfg, concurrency, state.xMetric, state.xStat, state.xNorm);
      const y = finiteValue(cfg, concurrency, state.yMetric, state.yStat, state.yNorm);
      if (x == null || y == null) return;
      points.push({cfg, concurrency, n:Number(concurrency.replace(/^c/, '')), label:CONFIGS[cfg].label, x, y});
    }));
    const selected = selectedConcurrencies.map(concurrency => chooseBest(points.filter(point => point.concurrency === concurrency), state)).filter(Boolean);
    selected.sort((a, b) => a.n - b.n);
    const front = paretoFront(points, state);
    const xTitle = metricLabel(state.xMetric) + (state.xNorm !== 'none' ? ' ' + normSuffix(state.xNorm) : '');
    const yTitle = metricLabel(state.yMetric) + (state.yNorm !== 'none' ? ' ' + normSuffix(state.yNorm) : '');
    const traces = [{
      x: points.map(point => point.x), y: points.map(point => point.y), mode:'markers', name:'All rerun points',
      customdata: points.map(point => [point.cfg, point.concurrency, point.label]),
      hovertemplate:'%{customdata[1]}<br>%{customdata[2]}<br>%{x:.4g}<br>%{y:.4g}<extra></extra>',
      marker:{color:chartTheme().muted, size:6, opacity:0.35}
    }];
    if (selected.length) traces.push({
      x:selected.map(point => point.x), y:selected.map(point => point.y), text:selected.map(point => point.concurrency),
      customdata:selected.map(point => [point.cfg, point.concurrency, point.label]),
      mode:selected.length >= 2 ? 'lines+markers+text' : 'markers+text', textposition:'top center',
      name:selected.length >= 2 ? 'Best per concurrency' : 'Selected concurrency point',
      hovertemplate:'%{text}<br>%{customdata[2]}<br>%{x:.4g}<br>%{y:.4g}<extra></extra>',
      line:{color:seriesColor(1), width:2.5},
      marker:{color:seriesColor(1), size:10, symbol:'diamond', line:{width:2, color:chartTheme().surface}}
    });
    if (front.length) traces.push({
      x:front.map(point => point.x), y:front.map(point => point.y),
      text:front.map(point => point.concurrency),
      customdata:front.map(point => [point.cfg, point.concurrency, point.label]),
      mode:front.length >= 2 ? 'lines+markers+text' : 'markers+text', textposition:'bottom center',
      name:'Pareto frontier',
      hovertemplate:'%{text}<br>%{customdata[2]}<br>%{x:.4g}<br>%{y:.4g}<extra></extra>',
      line:{color:seriesColor(0), width:2.5},
      marker:{color:seriesColor(0), size:9, symbol:'circle', line:{width:2, color:chartTheme().surface}}
    });
    const layout = {
      ...LAYOUT_DEFAULTS, title:{text:'Pareto frontier', font:{size:14, color:chartTheme().ink}, x:0.01, xanchor:'left', y:0.98, yanchor:'top'},
      xaxis:{...LAYOUT_DEFAULTS.xaxis, ...fixedAxis(points.map(point => point.x)), title:{text:xTitle}},
      yaxis:{...LAYOUT_DEFAULTS.yaxis, ...fixedAxis(points.map(point => point.y)), title:{text:yTitle}},
      showlegend:true, legend:{orientation:'h', y:1, yanchor:'bottom', x:0}, hovermode:'closest',
      margin:{...LAYOUT_DEFAULTS.margin, t:64, b:72}
    };
    const rendered = plot.data ? Plotly.react(plot, traces, layout, {responsive:true, displaylogo:false}) : Plotly.newPlot(plot, traces, layout, {responsive:true, displaylogo:false});
    Promise.resolve(rendered).then(attachDashboardClick);
    drawTable(selected, state);
    drawFrontTable(front);
    const first = selectedConcurrencies[0], last = selectedConcurrencies[selectedConcurrencies.length - 1];
    summary.textContent = fields.benchmark.value + ' benchmark, range ' + first + '–' + last + ': ' + points.length + ' usable points, ' + front.length + ' on the Pareto frontier, and ' + selected.length + ' best-per-concurrency points.';
  }
  fields.xMetric.addEventListener('change', () => {
    metricState.xMetric = fields.xMetric.value;
    metricState.xStat = resetSelect(fields.xStat, statOptionsForMetric(metricState.xMetric, fields.benchmark.value), metricState.xStat);
    metricState.xNorm = resetSelect(fields.xNorm, normOptionsForMetric(metricState.xMetric, 'x'), metricState.xNorm);
    metricState.xGoal = defaultGoal(metricState.xMetric);
    fields.xGoal.value = metricState.xGoal;
    draw();
  });
  fields.yMetric.addEventListener('change', () => {
    metricState.yMetric = fields.yMetric.value;
    metricState.yStat = resetSelect(fields.yStat, statOptionsForMetric(metricState.yMetric, fields.benchmark.value), metricState.yStat);
    metricState.yNorm = resetSelect(fields.yNorm, normOptionsForMetric(metricState.yMetric, 'y'), metricState.yNorm);
    metricState.yGoal = defaultGoal(metricState.yMetric);
    fields.yGoal.value = metricState.yGoal;
    draw();
  });
  fields.benchmark.addEventListener('change', () => {
    refreshBenchmark();
    draw();
  });
  [fields.xStat, fields.xNorm, fields.xGoal, fields.yStat, fields.yNorm, fields.yGoal, rangeFrom, rangeTo].forEach(select => select.addEventListener('change', draw));
  window.setParetoBenchmark = tool => {
    if (!TOOLS.includes(tool) || fields.benchmark.value === tool) return;
    fields.benchmark.value = tool;
    refreshBenchmark();
    draw();
  };
  draw();
  // The charttheme event fires after the index has refreshed LAYOUT_DEFAULTS,
  // so this redraw picks up the new theme tokens.
  document.addEventListener('charttheme', draw);
})();
