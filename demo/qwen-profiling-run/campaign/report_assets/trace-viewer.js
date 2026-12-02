(() => {
  let loaded = false;
  const frame = document.getElementById('tv-embed-frame');
  const panel = frame.closest('[role="tabpanel"]');
  const tab = panel && document.querySelector('[aria-controls="' + panel.id + '"]');
  const start = () => {
    if (loaded) return;
    loaded = true;
    // The page stages its own embedded traces; this only starts it. A host
    // that frames the report sandboxed gives it an opaque origin and its
    // srcdoc child another, so nothing here can reach into that child.
    frame.srcdoc = atob(TV_EMBED_B64);
  };
  if (tab) tab.addEventListener('click', start); else start();
  ['dragover', 'drop'].forEach((type) =>
    window.addEventListener(type, (e) => e.preventDefault()));
  window.addEventListener('drop', (e) => {
    if (!loaded) return;
    if (panel && panel.hidden) return;
    const doc = frame.contentDocument;
    const canvas = doc && doc.querySelector('canvas');
    if (!canvas || !e.dataTransfer || !e.dataTransfer.files.length) return;
    const dt = new frame.contentWindow.DataTransfer();
    // Wrap each dropped file in an iframe-realm File: a parent-realm File
    // re-added to the iframe's DataTransfer doesn't show up in the app's
    // dt.files() read, so the drop would be silently ignored.
    const IF = frame.contentWindow.File;
    for (const file of e.dataTransfer.files)
      dt.items.add(new IF([file], file.name, { type: file.type }));
    const opts = { bubbles: true, cancelable: true, dataTransfer: dt };
    canvas.dispatchEvent(new frame.contentWindow.DragEvent('dragover', opts));
    canvas.dispatchEvent(new frame.contentWindow.DragEvent('drop', opts));
  });
  const shield = document.createElement('div');
  shield.textContent = 'Drop trace to load it into the viewer';
  shield.style.cssText = 'position:fixed;inset:0;z-index:10000;display:none;'
    + 'align-items:center;justify-content:center;pointer-events:auto;'
    + 'background:rgba(22,22,22,0.75);border:2px dashed rgb(48,162,255);'
    + 'font:14px -apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;color:#ccc';
  document.body.appendChild(shield);
  const tabActive = () => loaded && (!panel || !panel.hidden);
  let dragDepth = 0;
  const hideShield = () => { dragDepth = 0; shield.style.display = 'none'; };
  window.addEventListener('dragenter', (e) => {
    if (!tabActive() || !e.dataTransfer || ![...e.dataTransfer.types].includes('Files')) return;
    dragDepth++;
    shield.style.display = 'flex';
  });
  window.addEventListener('dragleave', () => { if (--dragDepth <= 0) hideShield(); });
  window.addEventListener('dragend', hideShield);
  window.addEventListener('drop', hideShield);
})();
