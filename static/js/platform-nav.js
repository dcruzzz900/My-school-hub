/* Super Admin sidebar behaviour (V154): collapsible submenus, reliable active item, and a drawer that can never get stuck open.
   The drawer open/close itself (hamburger, backdrop tap, Escape) stays in modern-shell.js; this file only adds what that one lacks. */
(function () {
  'use strict';
  var side = document.getElementById('platformSidebar'), nav = document.getElementById('platformNav');
  if (!side || !nav) return;
  var KEY = 'platformNavOpen';

  function saved() { try { return JSON.parse(sessionStorage.getItem(KEY) || '{}') || {}; } catch (e) { return {}; } }
  function save(map) { try { sessionStorage.setItem(KEY, JSON.stringify(map)); } catch (e) { /* storage may be blocked */ } }

  function setOpen(wrap, open, remember) {
    var btn = wrap.querySelector('.nav-toggle'), panel = wrap.querySelector('.nav-sub');
    if (!btn || !panel) return;
    btn.setAttribute('aria-expanded', open ? 'true' : 'false');
    panel.hidden = !open;
    wrap.classList.toggle('open', open);
    if (remember) { var m = saved(); m[wrap.getAttribute('data-nav-group')] = open ? 1 : 0; save(m); }
  }

  nav.addEventListener('click', function (e) {
    var btn = e.target.closest && e.target.closest('.nav-toggle');
    if (!btn) return;
    e.preventDefault(); e.stopPropagation();          // opening a submenu must not close the drawer
    var wrap = btn.closest('.nav-group-wrap');
    setOpen(wrap, btn.getAttribute('aria-expanded') !== 'true', true);
  });

  /* Active item: the server marks it by endpoint; this re-checks by URL (longest matching path wins) so pages reached by a deep
     link or a route the server map does not list still light up the right entry and open its group. */
  (function markActive() {
    var path = location.pathname.replace(/\/+$/, '') || '/';
    var links = nav.querySelectorAll('a.nav-item, a.nav-sub-item'), best = null, bestLen = -1;
    links.forEach(function (a) {
      var h = (a.getAttribute('href') || '').split('?')[0].split('#')[0].replace(/\/+$/, '') || '/';
      if (h === '/platform/logout') return;
      if (path === h || (h.length > 1 && path.indexOf(h + '/') === 0)) { if (h.length > bestLen) { best = a; bestLen = h.length; } }
    });
    if (best && !nav.querySelector('.active')) {
      best.classList.add('active'); best.setAttribute('aria-current', 'page');
      var wrap = best.closest('.nav-group-wrap'); if (wrap) setOpen(wrap, true, false);
    }
    var m = saved();                                   // groups the user opened earlier in this tab stay open
    nav.querySelectorAll('.nav-group-wrap').forEach(function (w) { if (m[w.getAttribute('data-nav-group')] === 1) setOpen(w, true, false); });
    var cur = nav.querySelector('.active'); if (cur) { var w2 = cur.closest('.nav-group-wrap'); if (w2) setOpen(w2, true, false); }
  })();

  /* A tap on any link inside the drawer closes it (the page is about to change); the back/forward cache must never restore it open. */
  function closeDrawer() {
    side.classList.remove('open');
    var b = document.querySelector('.sidebar-backdrop'); if (b) b.classList.remove('show');
    var h = document.querySelector('.hamburger'); if (h) { h.classList.remove('open'); h.setAttribute('aria-expanded', 'false'); h.setAttribute('aria-label', 'Open menu'); }
    document.body.style.overflow = '';
  }
  nav.addEventListener('click', function (e) { if (e.target.closest && e.target.closest('a.nav-sub-item')) closeDrawer(); });
  window.addEventListener('pageshow', function (ev) { if (ev.persisted) closeDrawer(); });
  /* Rotating a tablet / resizing a window while the drawer is open keeps it consistent. */
  window.addEventListener('resize', function () { if (side.classList.contains('open')) document.body.style.overflow = 'hidden'; });
  /* Keep the active entry in view when the drawer opens on a short screen. */
  var ham = document.querySelector('.hamburger');
  if (ham) ham.addEventListener('click', function () { setTimeout(function () { var c = nav.querySelector('.active'); if (c && c.scrollIntoView) c.scrollIntoView({ block: 'nearest' }); }, 280); });
})();
