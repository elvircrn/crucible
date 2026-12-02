(() => {
  for (const tablist of document.querySelectorAll('.campaign-tablist')) {
    const buttons = [...tablist.querySelectorAll('[role="tab"]')];
    const panels = buttons
      .map(button => document.getElementById(button.getAttribute('aria-controls')))
      .filter(Boolean);
    const select = (button) => {
      for (const other of buttons) {
        other.setAttribute('aria-selected', String(other === button));
        other.tabIndex = other === button ? 0 : -1;
      }
      for (const panel of panels) panel.hidden = panel.getAttribute('aria-labelledby') !== button.id;
      const results = document.getElementById('results-root');
      if (!results) return;
      const tool = button.dataset.resultsTool || null;
      results.hidden = !tool;
      if (!tool) return;
      if (window.setResultsTool) window.setResultsTool(tool);
      if (window.setParetoBenchmark) window.setParetoBenchmark(tool);
    };
    buttons.forEach((button, index) => {
      button.addEventListener('click', () => select(button));
      button.addEventListener('keydown', (event) => {
        const step = event.key === 'ArrowRight' ? 1 : event.key === 'ArrowLeft' ? -1 : 0;
        if (!step) return;
        event.preventDefault();
        const next = buttons[(index + step + buttons.length) % buttons.length];
        next.focus();
        select(next);
      });
    });
  }
})();
