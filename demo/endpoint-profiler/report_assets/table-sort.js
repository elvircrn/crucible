for (const table of document.querySelectorAll('table.sortable')) {
  const headers = [...table.tHead.rows[0].cells];
  const sort = (column, direction) => {
    const rows = [...table.tBodies[0].rows];
    const value = row => row.cells[column].textContent.trim();
    const numeric = text => {
      const parsed = Number.parseFloat(text.replaceAll(',', ''));
      return Number.isFinite(parsed) && /^[+-]?[0-9,.]+(?:\s|$)/.test(text) ? parsed : null;
    };
    rows.sort((left, right) => {
      const a = value(left), b = value(right), an = numeric(a), bn = numeric(b);
      if (an !== null && bn !== null) return direction * (an - bn);
      if (an !== null) return -direction;
      if (bn !== null) return direction;
      return direction * a.localeCompare(b, undefined, {numeric: true, sensitivity: 'base'});
    });
    rows.forEach(row => table.tBodies[0].append(row));
  };
  headers.forEach((header, column) => {
    let direction = 1;
    header.addEventListener('click', () => { sort(column, direction); direction *= -1; });
  });
  const concurrency = headers.findIndex(header => header.textContent.trim() === 'Concurrency');
  if (concurrency >= 0) sort(concurrency, 1);
}
