/* Online-user monitoring, browser side (V154, bubble added V155).
   1) heartbeat: tells the server this signed-in person is active (every data-presence-interval seconds while the tab is visible);
   2) live counts: the top-bar bubble ([data-online-bubble], Super Admin / School Admin only) and any [data-online-widget] card refresh
      themselves from ONE request, without a page reload. Everything fails silently offline. */
(function () {
  'use strict';
  var body = document.body, url = body.getAttribute('data-presence-url'), csrf = body.getAttribute('data-presence-csrf');
  if (!url) return;
  var interval = Math.max(10, parseInt(body.getAttribute('data-presence-interval'), 10) || 30) * 1000;

  function beat() {
    if (document.hidden || navigator.onLine === false) return;
    try {
      fetch(url, { method: 'POST', credentials: 'same-origin', headers: { 'X-CSRF-Token': csrf || '', 'Content-Type': 'application/json' }, body: '{}' })
        .catch(function () {});
    } catch (e) { /* ignore */ }
  }
  beat();
  setInterval(beat, interval);

  var widget = document.querySelector('[data-online-widget]');
  var bubble = document.querySelector('[data-online-bubble]');
  document.addEventListener('visibilitychange', function () { if (!document.hidden) { beat(); refresh(); } });
  window.addEventListener('online', function () { beat(); refresh(); });
  if (!widget && !bubble) return;

  var feed = (bubble || widget).getAttribute('data-url');
  function setText(root, sel, v) { var el = root.querySelector(sel); if (el && String(el.textContent) !== String(v)) el.textContent = v; }
  function cell(tr, text, bold) { var td = document.createElement('td'); if (bold) { var b = document.createElement('b'); b.textContent = text; td.appendChild(b); } else td.textContent = text; tr.appendChild(td); }
  function minutes(d) { return String(Math.round(d.timeout / 6) / 10).replace(/\.0$/, ''); }

  function renderWidget(d) {
    setText(widget, '[data-online-total]', d.total);
    setText(widget, '[data-online-timeout]', minutes(d));
    if (d.scope === 'platform') {
      setText(widget, '[data-online-platform]', d.platform_admins);
      var tb = widget.querySelector('[data-online-schools]'); if (!tb) return;
      tb.textContent = '';
      d.schools.forEach(function (s) { var tr = document.createElement('tr'); cell(tr, s.name); cell(tr, s.total, true); cell(tr, s.admins); cell(tr, s.staff); cell(tr, s.students); cell(tr, s.parents); tb.appendChild(tr); });
    } else {
      setText(widget, '[data-online-admins]', d.admins); setText(widget, '[data-online-staff]', d.staff);
      setText(widget, '[data-online-students]', d.students); setText(widget, '[data-online-parents]', d.parents);
      var ul = widget.querySelector('[data-online-users]'); if (!ul) return;
      ul.textContent = '';
      if (!d.users.length) { var li0 = document.createElement('li'); li0.className = 'muted'; li0.textContent = 'No staff online.'; ul.appendChild(li0); }
      d.users.forEach(function (u) { var li = document.createElement('li'); li.appendChild(document.createTextNode(u.name + ' ')); var sm = document.createElement('small'); sm.textContent = u.group === 'admin' ? 'Admin' : 'Staff'; li.appendChild(sm); ul.appendChild(li); });
    }
  }

  function renderBubble(d) {
    var btn = bubble.querySelector('.online-bubble');
    setText(bubble, '[data-ob-count]', d.total > 99 ? '99+' : d.total);
    setText(bubble, '[data-ob-total]', d.total);
    setText(bubble, '[data-ob-timeout]', minutes(d));
    if (btn) btn.setAttribute('aria-label', d.total + ' online. Show who is online');
    var ul = bubble.querySelector('[data-ob-list]'); if (!ul) return;
    ul.textContent = '';
    var people = d.people || [];
    if (!people.length) { var e = document.createElement('li'); e.className = 'op-empty'; e.textContent = 'No one else is online.'; ul.appendChild(e); }
    people.forEach(function (u) {
      var li = document.createElement('li'), n = document.createElement('span'), s = document.createElement('small');
      n.className = 'op-name'; n.textContent = u.name; s.textContent = u.label + (u.school ? ' · ' + u.school : '');
      li.appendChild(n); li.appendChild(s); ul.appendChild(li);
    });
  }

  function refresh() {
    if (document.hidden || navigator.onLine === false) return;
    fetch(feed, { credentials: 'same-origin', headers: { 'Accept': 'application/json' }, cache: 'no-store' })
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (d) { if (d && d.ok) { if (widget) renderWidget(d); if (bubble) renderBubble(d); } })
      .catch(function () {});
  }
  setInterval(refresh, Math.min(interval, 15000));

  /* the bubble: click / tap opens the list; Escape, the x button or a tap outside closes it */
  if (bubble) {
    var btn = bubble.querySelector('.online-bubble'), panel = bubble.querySelector('.online-panel'), close = bubble.querySelector('.online-panel-close');
    function setOpen(open) {
      panel.hidden = !open; btn.setAttribute('aria-expanded', open ? 'true' : 'false');
      if (open) refresh();
    }
    btn.addEventListener('click', function (e) { e.stopPropagation(); setOpen(panel.hidden); });
    if (close) close.addEventListener('click', function () { setOpen(false); btn.focus(); });
    document.addEventListener('click', function (e) { if (!panel.hidden && !bubble.contains(e.target)) setOpen(false); });
    document.addEventListener('keydown', function (e) { if (e.key === 'Escape' && !panel.hidden) { setOpen(false); btn.focus(); } });
  }
})();
