/* My School Hub dashboard charts: ONE dependency-free SVG engine (works fully offline; colours come from CSS variables so dark mode is readable).

   Public API (unchanged from V112, plus grouped bars):
     ShCharts.line(host, labels, values, {max, suffix, color, label, empty, second:{values,color,name}, name})   values may hold null (= no record: a gap)
     ShCharts.bars(host, labels, values, {colors, fixedMax, label, empty, name})
     ShCharts.grouped(host, labels, series, {groups, max, suffix, legendTotals, table, label, empty, note})   series = [{name, values, color}]
   Declarative: <div data-sh-line='{...}'>, <div data-sh-bars='{...}'>, <div data-sh-grouped='{...}'>.

   Layout rules (why charts no longer overlap, clip or squash):
   - the chart is MEASURED, not scaled: every label is measured with canvas text metrics, so the layout is computed from real text widths;
   - category labels wrap onto several lines, are never truncated, and the slot width grows until the longest word fits;
   - value labels get their own width budget (a bar is at least as wide as its number), so numbers never collide;
   - when the content needs more room than the panel has, the plot scrolls horizontally inside its own frame (the Y axis stays fixed on the left)
     rather than shrinking text to an unreadable size; when there is spare room, the plot stretches to fill it;
   - height follows the content (wrapped labels, group band, value labels);
   - the legend is real HTML above the plot, so it wraps on phones and can never sit on top of a bar;
   - the plot redraws when its panel is resized (rotation, split screen, text-size change) and when the text size changes;
   - an accessible text alternative (a table) can be attached for charts where exact figures matter. */
(function () {
  'use strict';
  var NS = 'http://www.w3.org/2000/svg';
  var COLORS = { boys: '#2563eb', girls: '#db2777', total: '#d97706' };
  var PALETTE = ['#1a6fe8', '#db2777', '#d97706', '#0f766e', '#7c3aed', '#64748b'];

  function el(n, a, t) { var e = document.createElementNS(NS, n); for (var k in a) { e.setAttribute(k, a[k]); } if (t != null) { e.textContent = t; } return e; }
  function div(cls, html) { var d = document.createElement('div'); d.className = cls; if (html != null) { d.innerHTML = html; } return d; }
  function clear(h) { while (h.firstChild) { h.removeChild(h.firstChild); } }
  function esc(s) { return String(s).replace(/[&<>"]/g, function (c) { return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]; }); }
  function msg(h, t) { clear(h); h.__shc = null; var p = document.createElement('p'); p.className = 'shc-empty'; p.textContent = t; h.appendChild(p); }

  /* ---------- text measuring ---------- */
  var cv, cx;
  function fontPx() { var r = parseFloat(getComputedStyle(document.documentElement).fontSize) || 16; return Math.max(10.5, Math.round(r * 0.72 * 10) / 10); }
  function fam(h) { return getComputedStyle(h).fontFamily || 'Inter, system-ui, sans-serif'; }
  function tw(text, px, weight, family) {
    text = String(text);
    try {
      if (!cx) { cv = document.createElement('canvas'); cx = cv.getContext('2d'); }
      cx.font = (weight || 400) + ' ' + px + 'px ' + (family || 'sans-serif');
      var w = cx.measureText(text).width;
      if (w > 0) { return w; }
    } catch (e) { /* fall through */ }
    return text.length * px * 0.6;
  }
  /* Break a label into lines no wider than maxW. Never drops a character: a single word wider than maxW stays whole on its own line
     (the caller widens the slot to fit it). */
  function wrap(text, maxW, px, family) {
    var words = String(text).split(/\s+/).filter(Boolean), lines = [], cur = '';
    if (!words.length) { return ['']; }
    words.forEach(function (w) {
      var t = cur ? cur + ' ' + w : w;
      if (!cur || tw(t, px, 400, family) <= maxW) { cur = t; } else { lines.push(cur); cur = w; }
    });
    lines.push(cur);
    return lines;
  }
  function longestWord(labels, px, family) {
    var m = 0;
    labels.forEach(function (l) { String(l).split(/\s+/).forEach(function (w) { m = Math.max(m, tw(w, px, 400, family)); }); });
    return m;
  }

  /* ---------- numbers ---------- */
  function fmt(v) { if (v == null) { return '—'; } return (Math.round(v * 10) / 10).toString(); }
  function niceScale(max, ints) {
    if (!(max > 0)) { return { top: ints ? 4 : 1, step: ints ? 1 : 0.25 }; }
    var raw = max / 4, p = Math.pow(10, Math.floor(Math.log(raw) / Math.LN10)), step = p;
    (ints ? [1, 2, 5, 10] : [1, 2, 2.5, 5, 10]).some(function (m) { step = m * p; return step >= raw; });
    if (ints && step < 1) { step = 1; }
    return { top: Math.ceil(max / step - 1e-9) * step, step: step };
  }

  /* ---------- the engine ---------- */
  function cartesian(host, cfg) {
    var labels = cfg.labels || [], series = cfg.series || [], n = labels.length;
    var hasData = series.some(function (s) { return s.values.some(function (v) { return v != null && (cfg.allowZero || v > 0); }); });
    if (!n || !hasData) { msg(host, cfg.empty || 'No data recorded yet.'); return; }
    host.__shc = cfg;
    var lastW = -1, raf = 0;

    function draw() {
      var cs = getComputedStyle(host), pad = (parseFloat(cs.paddingLeft) || 0) + (parseFloat(cs.paddingRight) || 0);
      lastW = host.clientWidth;
      var hostW = Math.max(0, (host.clientWidth || (host.parentElement ? host.parentElement.clientWidth : 0)) - pad) || 320;
      var px = fontPx(), family = fam(host), valFont = 'bold';
      var bars = series.filter(function (s) { return s.type !== 'line'; }), lines = series.filter(function (s) { return s.type === 'line'; });
      var ints = series.every(function (s) { return s.values.every(function (v) { return v == null || Math.abs(v - Math.round(v)) < 1e-9; }); });
      var dmax = 0; series.forEach(function (s) { s.values.forEach(function (v) { if (v != null && v > dmax) { dmax = v; } }); });
      var top, ticks = [];
      if (cfg.max) { top = cfg.max; var st = top / 4; for (var i = 0; i <= 4; i++) { ticks.push(st * i); } }
      else { var ns = niceScale(dmax, ints); top = ns.top; for (var v = 0; v <= top + 1e-9; v += ns.step) { ticks.push(v); } }
      var suffix = cfg.suffix || '';
      var yTickW = 0; ticks.forEach(function (t) { yTickW = Math.max(yTickW, tw(fmt(t) + suffix, px, 400, family)); });
      var yW = Math.ceil(yTickW) + 12;

      /* width budget per category slot */
      var valW = 0;
      series.forEach(function (s) { s.values.forEach(function (v) { if (v != null) { valW = Math.max(valW, tw(fmt(v) + suffix, px, 700, family)); } }); });
      var gap = 3, barW = Math.max(12, Math.ceil(valW) + 2), nb = bars.length;
      var minSlotBars = nb ? nb * barW + (nb - 1) * gap + 10 : 0;
      var minSlotVals = lines.length ? Math.ceil(valW) + 14 : 0;
      var minSlot = Math.max(minSlotBars, minSlotVals, cfg.minSlot || 40);
      var avail = Math.max(120, hostW - yW - 2);

      /* labels: wrap, or rotate when many short-ish labels would otherwise force a very wide plot */
      var rotate = false, wide = 0;
      labels.forEach(function (l) { wide = Math.max(wide, tw(l, px, 400, family)); });
      var nat = Math.max(minSlot, longestWord(labels, px, family) + 8);
      if (!nb && n > 8 && wide + 8 > avail / n && wide < 130) { rotate = true; nat = Math.max(minSlot, px * 1.6); }
      var plotW = Math.max(avail, Math.ceil(n * nat)), slot = plotW / n;
      var wrapped = rotate ? labels.map(function (l) { return [String(l)]; }) : labels.map(function (l) { return wrap(l, slot - 8, px, family); });
      var maxLines = 1; wrapped.forEach(function (w) { maxLines = Math.max(maxLines, w.length); });
      var lineH = Math.round(px * 1.25);
      var labelBand = rotate ? Math.ceil(wide * 0.72) + 14 : maxLines * lineH + 10;

      var groups = (cfg.groups && cfg.groups.length > 1) ? cfg.groups : null;
      var groupBand = groups ? Math.round(px * 2.3) : 0;
      var padTop = Math.round(px * 1.6) + 6;
      var plotH = cfg.height || Math.max(190, Math.min(300, 150 + Math.round(avail / 6)));
      var H = padTop + plotH + labelBand + groupBand + 6;
      var yOf = function (v) { return padTop + plotH * (1 - Math.min(Math.max(v, 0), top) / top); };
      var xMid = function (i) { return slot * i + slot / 2; };

      var style = 'max-width:none;max-height:none;';
      /* y axis (fixed) */
      var ax = el('svg', { 'class': 'shc2-axis', width: yW, height: H, viewBox: '0 0 ' + yW + ' ' + H, 'aria-hidden': 'true', style: style + 'width:' + yW + 'px;height:' + H + 'px' });
      ticks.forEach(function (t) { ax.appendChild(el('text', { x: yW - 6, y: yOf(t) + px * 0.35, 'text-anchor': 'end', 'class': 'shc-ax', style: 'font-size:' + px + 'px' }, fmt(t) + suffix)); });
      /* plot */
      var svg = el('svg', { 'class': 'shc2-plot', width: plotW, height: H, viewBox: '0 0 ' + plotW + ' ' + H, role: 'img', 'aria-label': cfg.label || 'Chart', style: style + 'width:' + plotW + 'px;height:' + H + 'px' });
      ticks.forEach(function (t) { svg.appendChild(el('line', { x1: 0, x2: plotW, y1: yOf(t), y2: yOf(t), 'class': 'shc-grid' })); });
      if (groups) {            /* faint separators between level groups so SS1 | SS2 | SS3 read as blocks */
        groups.forEach(function (g, gi) { if (gi) { svg.appendChild(el('line', { x1: g.start * slot, x2: g.start * slot, y1: padTop, y2: padTop + plotH + labelBand, 'class': 'shc2-sep' })); } });
      }
      var fs = 'font-size:' + px + 'px';
      /* bars */
      bars.forEach(function (s, si) {
        var bw = Math.min(barW + 14, Math.max(barW, (slot - 10 - (nb - 1) * gap) / nb));
        var groupW = nb * bw + (nb - 1) * gap;
        s.values.forEach(function (v, i) {
          if (v == null) { return; }
          var x = slot * i + (slot - groupW) / 2 + si * (bw + gap), y = yOf(v), h = Math.max(padTop + plotH - y, 0);
          var col = (s.colors && s.colors[i]) || s.color || PALETTE[si % PALETTE.length];
          var r = el('rect', { x: x.toFixed(1), y: y.toFixed(1), width: bw.toFixed(1), height: h.toFixed(1), rx: 3, fill: col, 'class': 'shc2-bar' });
          r.appendChild(el('title', {}, labels[i] + (nb > 1 || s.name ? ' · ' + (s.name || '') : '') + ': ' + fmt(v) + suffix)); svg.appendChild(r);
          svg.appendChild(el('text', { x: (x + bw / 2).toFixed(1), y: (y - 4).toFixed(1), 'text-anchor': 'middle', 'class': 'shc-val', style: fs }, fmt(v) + suffix));
        });
      });
      /* lines */
      lines.forEach(function (s, si) {
        var col = s.color || PALETTE[si % PALETTE.length], seg = [];
        function flush() { if (seg.length > 1) { svg.appendChild(el('polyline', { points: seg.join(' '), fill: 'none', stroke: col, 'stroke-width': 2.5, 'stroke-linejoin': 'round', 'stroke-linecap': 'round', 'stroke-dasharray': s.dashed ? '6 4' : '' })); } seg = []; }
        s.values.forEach(function (v, i) { if (v == null) { flush(); } else { seg.push(xMid(i).toFixed(1) + ',' + yOf(v).toFixed(1)); } }); flush();
        s.values.forEach(function (v, i) {
          if (v == null) { return; }
          var x = xMid(i), y = yOf(v), c = el('circle', { cx: x.toFixed(1), cy: y.toFixed(1), r: 4, fill: col, 'stroke-width': 1.5, style: 'stroke:var(--card,#fff)' });
          c.appendChild(el('title', {}, labels[i] + (s.name ? ' · ' + s.name : '') + ': ' + fmt(v) + suffix)); svg.appendChild(c);
          if (!s.noValues) { svg.appendChild(el('text', { x: x.toFixed(1), y: (si ? y + px + 4 : y - 8).toFixed(1), 'text-anchor': 'middle', 'class': 'shc-val', style: fs }, fmt(v) + suffix)); }
        });
      });
      /* category labels */
      var baseY = padTop + plotH;
      svg.appendChild(el('line', { x1: 0, x2: plotW, y1: baseY, y2: baseY, 'class': 'shc2-base' }));
      labels.forEach(function (l, i) {
        var x = xMid(i);
        if (rotate) {
          svg.appendChild(el('text', { x: x.toFixed(1), y: baseY + 12, 'text-anchor': 'end', transform: 'rotate(-40 ' + x.toFixed(1) + ' ' + (baseY + 12) + ')', 'class': 'shc-ax', style: fs }, String(l)));
        } else {
          var t = el('text', { x: x.toFixed(1), y: baseY + px + 3, 'text-anchor': 'middle', 'class': 'shc-ax', style: fs });
          wrapped[i].forEach(function (ln, k) { t.appendChild(el('tspan', { x: x.toFixed(1), dy: k ? lineH : 0 }, ln)); });
          svg.appendChild(t);
        }
      });
      /* level groups (SS1 / SS2 / SS3): bracket + name + head-count under the class labels */
      if (groups) {
        var gy = baseY + labelBand;
        groups.forEach(function (g) {
          var x1 = g.start * slot + 6, x2 = (g.end + 1) * slot - 6, mid = (x1 + x2) / 2;
          svg.appendChild(el('line', { x1: x1, x2: x2, y1: gy, y2: gy, 'class': 'shc2-bracket' }));
          var gt = el('text', { x: mid.toFixed(1), y: gy + px + 4, 'text-anchor': 'middle', 'class': 'shc2-group', style: 'font-size:' + (px + 1) + 'px' });
          gt.appendChild(document.createTextNode(g.label + (g.sub ? '  ·  ' + g.sub : ''))); svg.appendChild(gt);
        });
      }
      /* assemble */
      clear(host);
      if (cfg.note) { host.appendChild(div('shc2-note', esc(cfg.note))); }
      if (cfg.legend !== false && (series.length > 1 || cfg.legendAlways)) {
        var lg = div('shc2-legend'); lg.setAttribute('role', 'list');
        series.forEach(function (s, si) {
          var sw = (s.color || (s.colors && s.colors[0]) || PALETTE[si % PALETTE.length]);
          var sum = ''; if (cfg.legendTotals && s.type !== 'line') { var t = 0; s.values.forEach(function (v) { t += v || 0; }); sum = ' <b>' + fmt(t) + '</b>'; }
          var it = div('shc2-key', '<i style="background:' + sw + '"></i>' + esc(s.name || '') + sum); it.setAttribute('role', 'listitem'); lg.appendChild(it);
        });
        host.appendChild(lg);
      }
      var frame = div('shc2-frame'), sc = div('shc2-scroll');
      sc.setAttribute('tabindex', '0'); sc.setAttribute('role', 'group'); sc.setAttribute('aria-label', (cfg.label || 'Chart') + (plotW > avail + 1 ? ' (scrolls sideways)' : ''));
      sc.appendChild(svg); frame.appendChild(ax); frame.appendChild(sc);
      host.appendChild(frame);
      if (plotW > avail + 1) { host.appendChild(div('shc2-hint', 'Swipe or scroll sideways to see every item →')); }
      if (cfg.table) { host.appendChild(buildTable(cfg)); }
      host.setAttribute('data-shc-ready', '1');
    }

    cfg.redraw = draw;
    draw();
    if (typeof ResizeObserver !== 'undefined') {
      var ro = host.__shcRO; if (ro) { ro.disconnect(); }
      ro = new ResizeObserver(function () { if (!host.__shc) { return; } if (Math.abs(host.clientWidth - lastW) < 2) { return; } cancelAnimationFrame(raf); raf = requestAnimationFrame(function () { if (host.__shc) { host.__shc.redraw(); } }); });
      ro.observe(host); host.__shcRO = ro;
    }
  }

  function buildTable(cfg) {
    var d = document.createElement('details'); d.className = 'shc2-table';
    var s = document.createElement('summary'); s.textContent = 'View as table'; d.appendChild(s);
    var w = div('table-responsive'), html = '<table class="table table-sm"><thead><tr><th scope="col">' + esc(cfg.rowHead || 'Class') + '</th>';
    cfg.series.forEach(function (x) { html += '<th scope="col" class="text-end">' + esc(x.name || '') + '</th>'; });
    html += '</tr></thead><tbody>';
    cfg.labels.forEach(function (l, i) { html += '<tr><th scope="row">' + esc(l) + '</th>'; cfg.series.forEach(function (x) { html += '<td class="text-end">' + fmt(x.values[i]) + (cfg.suffix || '') + '</td>'; }); html += '</tr>'; });
    if (cfg.tableTotals) { html += '<tr class="shc2-sum"><th scope="row">All</th>'; cfg.series.forEach(function (x) { var t = 0; x.values.forEach(function (v) { t += v || 0; }); html += '<td class="text-end"><b>' + fmt(t) + '</b></td>'; }); html += '</tr>'; }
    html += '</tbody></table>'; w.innerHTML = html; d.appendChild(w); return d;
  }

  /* ---------- the three public chart kinds ---------- */
  function line(host, labels, values, o) {
    o = o || {};
    var ser = [{ name: o.name || '', values: values, type: 'line', color: o.color || '#1a6fe8' }];
    if (o.second && o.second.values) { ser.push({ name: o.second.name || '', values: o.second.values, type: 'line', color: o.second.color || '#94a3b8', dashed: true, noValues: true }); }
    cartesian(host, { labels: labels, series: ser, max: o.max, suffix: o.suffix, label: o.label || 'Line chart', empty: o.empty || 'No data recorded for this period.', legendAlways: !!(o.second && o.second.name), allowZero: true });
  }
  function bars(host, labels, values, o) {
    o = o || {};
    var cols = o.colors || ['#1a6fe8', '#3b82f6', '#2563eb', '#1d4ed8', '#0a2a6b'];
    cartesian(host, { labels: labels, series: [{ name: o.name || '', values: values, colors: labels.map(function (l, i) { return cols[i % cols.length]; }) }], max: o.fixedMax, suffix: o.suffix, label: o.label || 'Bar chart', empty: o.empty || 'No data recorded yet.', table: o.table });
  }
  function grouped(host, labels, series, o) {
    o = o || {};
    var ser = series.map(function (s, i) { return { name: s.name, values: s.values, color: s.color || COLORS[String(s.name).toLowerCase()] || PALETTE[i % PALETTE.length] }; });
    cartesian(host, { labels: labels, series: ser, groups: o.groups, max: o.max, suffix: o.suffix, legendTotals: o.legendTotals !== false, table: o.table !== false, tableTotals: o.tableTotals !== false, label: o.label || 'Grouped bar chart', empty: o.empty || 'No data recorded yet.', note: o.note, rowHead: o.rowHead });
  }
  window.ShCharts = { line: line, bars: bars, grouped: grouped, wrap: wrap, measure: tw };

  /* ---- declarative: <div data-sh-line=...>, <div data-sh-bars=...>, <div data-sh-grouped=...> ---- */
  function scoreCols(d) { return d.values.map(function (v) { return v == null ? '#cbd5e1' : v >= 70 ? '#27c25a' : v >= 50 ? '#1a6fe8' : '#ffae1a'; }); }
  function mountDeclarative(root) {
    (root || document).querySelectorAll('[data-sh-line]').forEach(function (h) { try { var d = JSON.parse(h.getAttribute('data-sh-line')); line(h, d.labels, d.values, { max: d.max, suffix: d.suffix, color: d.color, label: d.label, empty: d.empty, second: d.second }); } catch (e) { /* bad JSON: leave empty */ } });
    (root || document).querySelectorAll('[data-sh-bars]').forEach(function (h) { try { var d = JSON.parse(h.getAttribute('data-sh-bars')); bars(h, d.labels, d.values, { label: d.label, empty: d.empty, suffix: d.suffix, colors: d.scoreColors ? scoreCols(d) : d.colors, fixedMax: d.max }); } catch (e) { /* ignore */ } });
    (root || document).querySelectorAll('[data-sh-grouped]').forEach(function (h) { try { var d = JSON.parse(h.getAttribute('data-sh-grouped')); grouped(h, d.labels, d.series, Object.assign({ note: d.unspecified ? d.unspecified + ' active student(s) have no gender recorded, so they are not in Boys, Girls or Total.' : '' }, d)); } catch (e) { /* ignore */ } });
  }
  mountDeclarative();
  window.ShCharts.mount = mountDeclarative;
  function redrawAll() { document.querySelectorAll('[data-shc-ready]').forEach(function (h) { if (h.__shc && h.__shc.redraw) { h.__shc.redraw(); } }); }
  window.addEventListener('sh-font-change', redrawAll);
  window.addEventListener('orientationchange', function () { setTimeout(redrawAll, 250); });

  /* ---- admin dashboard wiring (reads <script id="adChartsData">) ---- */
  var src = document.getElementById('adChartsData'); if (!src) { return; } var D; try { D = JSON.parse(src.textContent); } catch (e) { return; }
  var st = { group: 'students', range: 'this_week', mode: 'term' };
  function press(sel, attr, val) { document.querySelectorAll(sel).forEach(function (b) { b.setAttribute('aria-pressed', b.getAttribute(attr) === val ? 'true' : 'false'); }); }
  function drawAtt() {
    var host = document.getElementById('attChart'); if (!host || !D.attendance) { return; } var d = D.attendance[st.group][st.range];
    var who = st.group === 'students' ? 'Student' : 'Staff'; var note = document.getElementById('attNote'); if (note) { note.textContent = who + ' attendance · ' + d.note; }
    line(host, d.labels, d.values, { max: 100, suffix: '%', color: st.group === 'students' ? '#1a6fe8' : '#8b5cf6', label: who + ' attendance, ' + d.note, empty: 'No ' + who.toLowerCase() + ' attendance recorded for this period.' });
    press('[data-att-group]', 'data-att-group', st.group); press('[data-att-range]', 'data-att-range', st.range);
  }
  function drawEnrol() { var host = document.getElementById('enrolChart'); if (!host || !D.enrol) { return; } var d = D.enrol[st.mode];
    bars(host, d.labels, d.values, { label: 'Enrolment by ' + st.mode, empty: 'No enrolment recorded yet.' }); press('[data-enrol-mode]', 'data-enrol-mode', st.mode); }
  function drawClasses() { var host = document.getElementById('classEnrolChart'); if (!host || !D.classes) { return; } var d = D.classes;
    var note = d.unspecified ? d.unspecified + ' active student(s) have no gender recorded, so they are not in Boys, Girls or Total.' : '';
    grouped(host, d.labels, d.series, { groups: d.groups, label: d.label, empty: d.empty, note: note }); }
  document.addEventListener('click', function (e) { var b = e.target.closest && e.target.closest('button'); if (!b) { return; }
    if (b.hasAttribute('data-att-group')) { st.group = b.getAttribute('data-att-group'); drawAtt(); }
    else if (b.hasAttribute('data-att-range')) { st.range = b.getAttribute('data-att-range'); drawAtt(); }
    else if (b.hasAttribute('data-enrol-mode')) { st.mode = b.getAttribute('data-enrol-mode'); drawEnrol(); } });
  drawAtt(); drawEnrol(); drawClasses();
})();
