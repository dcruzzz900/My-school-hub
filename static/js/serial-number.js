/* S/N renumbering. A table with data-sn-table keeps its S/N column equal to each VISIBLE student row's position in the list
   being shown, counted from data-sn-start (0 unless the table is page 2+ of a paginated list). It runs after search/filter
   (rows hidden), sorting (rows reordered) or any row change. Numbers are display only: nothing is saved or synced. */
(function () {
  function number(table) {
    var n = parseInt(table.getAttribute('data-sn-start') || '0', 10) || 0;
    table.querySelectorAll('tbody tr[data-sn-row]').forEach(function (tr) {
      if (tr.hidden || tr.style.display === 'none') return;
      var cell = tr.querySelector('td.sn-col');
      n += 1;
      if (cell && cell.textContent !== String(n)) cell.textContent = n;     // only write on change: no observer loop
    });
  }
  function sortBy(th) {
    var table = th.closest('table'), body = table.tBodies[0], idx = th.cellIndex;
    var dir = th.getAttribute('aria-sort') === 'ascending' ? 'descending' : 'ascending';
    table.querySelectorAll('th[data-sort]').forEach(function (h) { h.removeAttribute('aria-sort'); });
    th.setAttribute('aria-sort', dir);
    var rows = Array.prototype.slice.call(body.querySelectorAll('tr[data-sn-row]'));
    var key = function (r) { var c = r.cells[idx]; return ((c && (c.getAttribute('data-sort-value') || c.textContent)) || '').trim(); };
    rows.sort(function (a, b) { return key(a).localeCompare(key(b), undefined, { numeric: true, sensitivity: 'base' }) * (dir === 'ascending' ? 1 : -1); });
    rows.forEach(function (r) { body.appendChild(r); });
  }
  function init(table) {
    number(table);
    if (table.tBodies[0]) new MutationObserver(function () { number(table); })
      .observe(table.tBodies[0], { childList: true, subtree: true, attributes: true, attributeFilter: ['hidden', 'style'] });
    table.querySelectorAll('th[data-sort]').forEach(function (th) {
      th.tabIndex = 0; th.setAttribute('role', 'columnheader');
      th.addEventListener('click', function () { sortBy(th); });
      th.addEventListener('keydown', function (e) { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); sortBy(th); } });
    });
  }
  function boot() { document.querySelectorAll('table[data-sn-table]').forEach(init); }
  window.shSerial = { refresh: function () { document.querySelectorAll('table[data-sn-table]').forEach(number); } };
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', boot); else boot();
})();
