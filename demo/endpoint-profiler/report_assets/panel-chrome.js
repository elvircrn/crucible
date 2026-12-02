let draggedPanel = null;

// Inline px is the change-detection key for drainRefits.
function fitPlotToPanel(panel, plot) {
  plot.style.width = panel.clientWidth + 'px';
  plot.style.height = Math.max(panel.clientHeight - 36, 0) + 'px';
}

const interactivePlots = [];
const refitPending = new Map();
let refitScheduled = false;
function scheduleRefits() {
  if (refitScheduled) return;
  refitScheduled = true;
  requestAnimationFrame(drainRefits);
}
function drainRefits() {
  refitScheduled = false;
  const toRefit = [];
  // A side-panel drag resizes every panel at once; refitting them all in a
  // single frame janks the drag, so cap the work per frame and let the
  // rest wait for the next one.
  let budget = 6;
  for (const [plot, panel] of refitPending) {
    if (budget-- <= 0) break;
    refitPending.delete(plot);
    const width = panel.clientWidth;
    const height = Math.max(panel.clientHeight - 36, 0);
    if (plot.style.width === width + 'px' && plot.style.height === height + 'px') continue;
    plot.style.width = width + 'px';
    plot.style.height = height + 'px';
    if (plot.data) toRefit.push([plot, width, height]);
  }
  // All style writes happen before the Plotly relayouts, so the batch forces
  // one layout pass instead of one per panel.  Relayout with explicit px,
  // not Plots.resize: the parent-realm Plotly the index embeds cannot
  // measure this document's divs, so resize would re-use the stale size.
  if (window.Plotly) toRefit.forEach(([plot, width, height]) => Plotly.relayout(plot, { width, height }));
  if (refitPending.size) scheduleRefits();
}
function refitPlot(panel, plot) {
  refitPending.set(plot, panel);
  scheduleRefits();
}
// Iframe pages learn about side-panel drags through a synthetic resize the
// index dispatches; standalone pages get the native window event.
window.addEventListener('resize', () => interactivePlots.forEach(({ panel, plot }) => refitPlot(panel, plot)));

function makePanelInteractive(panel, plot) {
  const grip = panel.querySelector('.panel-grip');
  grip.draggable = true;
  grip.addEventListener('dragstart', event => {
    draggedPanel = panel;
    panel.classList.add('dragging');
    event.dataTransfer.effectAllowed = 'move';
    // Browsers refuse to start an HTML5 drag until data is set.
    event.dataTransfer.setData('text/plain', '');
    event.dataTransfer.setDragImage(panel, 16, 18);
  });
  grip.addEventListener('dragend', () => { draggedPanel = null; panel.classList.remove('dragging'); });
  panel.addEventListener('dragover', event => {
    event.preventDefault();
    if (!draggedPanel || draggedPanel === panel || draggedPanel.parentElement !== panel.parentElement) return;
    panel.parentElement.insertBefore(draggedPanel, event.clientY < panel.getBoundingClientRect().top + panel.offsetHeight / 2 ? panel : panel.nextSibling);
  });
  grip.addEventListener('dblclick', () => panel.classList.toggle('wide'));
  panel.querySelector('[data-action="shorter"]').addEventListener('click', () => { panel.style.height = Math.max(300, panel.offsetHeight - 120) + 'px'; });
  panel.querySelector('[data-action="taller"]').addEventListener('click', () => { panel.style.height = Math.min(1200, panel.offsetHeight + 160) + 'px'; });
  panel.querySelector('[data-action="wide"]').addEventListener('click', () => panel.classList.toggle('wide'));
  panel.querySelector('[data-action="legend"]').addEventListener('click', () => {
    panel._showLegend = !panel._showLegend;
    if (panel._redraw) panel._redraw();
  });
  fitPlotToPanel(panel, plot);
  interactivePlots.push({ panel, plot });
  new ResizeObserver(() => refitPlot(panel, plot)).observe(panel);
}

function panelHeaderHtml(title) {
  return '<div class="panel-title"><span class="panel-grip" title="Drag to reorder · double-click for full width">⠿</span><span class="panel-name">' + title + '</span><span class="panel-actions">' +
    '<button data-action="shorter" title="Shorter">−</button><button data-action="taller" title="Taller">+</button>' +
    '<button data-action="wide" title="Toggle full width">↔</button><button data-action="legend" title="Toggle legend">Legend</button></span></div>';
}

// Fixed-point formatting is intentional: monitoring values must never flip to
// exponent notation.  Keep only precision that remains meaningful.
function yTickDecimals(largestY, smallestY) {
  const spanY = largestY - smallestY;
  const magnitude = Math.max(Math.abs(largestY), Math.abs(smallestY));
  const magnitudeDecimals = magnitude >= 100 ? 0 : magnitude >= 1 ? 2 : magnitude >= 0.01 ? 4 : 6;
  const rangeDecimals = spanY > 0 ? Math.max(0, Math.ceil(-Math.log10(spanY / 6)) + 1) : magnitudeDecimals;
  return Math.min(8, Math.max(magnitudeDecimals, rangeDecimals));
}

function scaffoldRows(root, rows, panels, renderPanel) {
  let currentGrid = null;
  if (rows.length === 0) {
    currentGrid = document.createElement('div');
    currentGrid.className = 'grid';
    root.appendChild(currentGrid);
    for (const [pid, panel] of Object.entries(panels)) renderPanel(currentGrid, pid, panel);
  } else {
    for (const item of rows) {
      if (item.type === 'row') {
        const h = document.createElement('div');
        h.className = 'row-header';
        h.innerHTML = '<span class="arrow">▾</span> ' + item.title;
        currentGrid = document.createElement('div');
        currentGrid.className = 'grid';
        h.addEventListener('click', () => {
          h.classList.toggle('collapsed');
          currentGrid.classList.toggle('hidden');
        });
        root.appendChild(h);
        root.appendChild(currentGrid);
      } else if (item.type === 'panel' && panels[item.id]) {
        if (!currentGrid) {
          currentGrid = document.createElement('div');
          currentGrid.className = 'grid';
          root.appendChild(currentGrid);
        }
        renderPanel(currentGrid, item.id, panels[item.id]);
      }
    }
  }
}
