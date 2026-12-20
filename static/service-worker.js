/* My School Hub - offline service worker (V114).
   Several people can use one device, online or offline:
   - every person has their OWN page cache (sh-pages-<version>-<user>), and every cached page is stored ENCRYPTED with that
     person's key. The key only exists in this browser while that person is signed in (it is opened with their password), so
     pages of a person who is signed out - or of anybody else - cannot be read from the device;
   - /static files and the shell are shared (they hold no school data) and answered from the cache first;
   - page navigations: network first; if the network is down or slow, the signed-in person's last copy is decrypted and shown;
     with nobody signed in (locked) the ONE sign-in page (/login) is shown from a cached, anonymous copy - it detects the connection
     itself and signs in through the server (online) or on this device (offline, only for people who signed in here before);
   - writes are NOT handled here: the page scripts keep a queue in IndexedDB (encrypted per person) and replay it.
   Never cached as a person's page: /api/, /login, /logout, /platform (Super Admin stays online-only). The login page is kept
   separately as an ANONYMOUS copy (fetched without cookies, so it holds no session, flash message or person's data). */
/* V151 notes (additive; everything above still holds):
   - the cache version is stamped by the server from the static files themselves (see app.py), so a changed file always means a new worker;
   - an UPDATE waits: the new worker installs in the background and only takes over when the person agrees (SKIP_WAITING) or every tab is closed -
     it never swaps itself under an open page. Updates never touch IndexedDB (waiting records) or the people's page caches;
   - Background Sync / periodic sync run the SAME sync engine the pages use (offline-core.js), guarded by the same IndexedDB lease, so a change
     can never be sent twice; where Background Sync does not exist the pages sync on start, reconnect, focus and on a timer;
   - page caches are capped and evicted oldest-first when storage runs low; a read-only allow-list of JSON/image requests is cached per person,
     encrypted, with the same tenant tag check as pages. */
const BUILD = '__SH_BUILD__';                                              // replaced by the Flask route; a plain copy of this file runs as 'dev'
const VERSION = /^__/.test(BUILD) ? 'dev' : BUILD;
try { importScripts('/static/js/offline/offline-core.js'); } catch (e) { /* engine unavailable: Background Sync is skipped, pages still sync */ }
const STATIC_CACHE = 'sh-static-' + VERSION;
// People's cached pages are named by the page-cache FORMAT, not by the worker version: a worker update (new CSS/JS) must never throw
// away the pages a person already has for offline use. Change PAGES_VERSION only if the stored format changes.
const PAGES_VERSION = 'v114';
const PAGE_PREFIX = 'sh-pages-' + PAGES_VERSION + '-';
const LOGIN_PATH = '/login';
const META_CACHE = 'sh-meta';
const USER_KEY = '/__sh_active_user';
const NAV_TIMEOUT_MS = 4000;                                                // saved copy is shown after this long (800 ms on a weak link)
const NAV_GIVE_UP_MS = 45000;                                               // nothing saved: a slow page is still waited for
const AFTER_WRITE_MS = 30000;
let lastWriteAt = 0;
const weakNet = () => { const c = self.navigator && self.navigator.connection; return !!c && (c.saveData || /2g/.test(c.effectiveType || '')); };
const checkedAt = new Map();                                                // static files already revalidated recently
const PAGE_MAX = 700;                                                       // cached pages / images / API answers per person (oldest are evicted first)
const API_READ = /^\/api\/(dashboard\/analytics|preferences)$/;              // read-only JSON that may be kept per person (never anything that writes)
const TENANT_IMAGE = /^\/(school-logo|staff\/\d+\/photo|students\/\d+\/photo)$/;
const SYNC_TAG = 'sh-sync';
const SHELL = [
  '/offline', '/manifest.json',
  '/static/icons/icon-192.png?v=3', '/static/icons/icon-512.png?v=3',
  '/static/css/modern.css', '/static/css/modern-compat.css', '/static/css/v115-layout.css', '/static/css/charts.css', '/static/css/theme.css', '/static/css/responsive-ui.css', '/static/css/offline.css',
  '/static/js/offline/offline-core.js', '/static/js/offline/offline-ui.js', '/static/js/offline/offline-login.js', '/static/js/offline/unified-login.js',
  '/static/js/shell-ui.js', '/static/js/modern-shell.js', '/static/js/theme-toggle.js', '/static/js/top-search.js',
  '/static/js/floating-settings.js', '/static/js/student-more.js', '/static/js/password-toggle.js', '/static/js/table-filter.js',
  '/static/js/react-ui/lib.js', '/static/js/react-ui/forms.js', '/static/js/react-ui/score-entry.js', '/static/js/serial-number.js',
  '/static/css/platform-nav.css', '/static/css/v154.css', '/static/js/platform-nav.js', '/static/js/presence.js'
];
// Third-party files are fetched in the background (never awaited), so a slow or blocked CDN cannot delay installation.
const EXTERNAL = [
  'https://cdn.jsdelivr.net/npm/bootstrap@5.3.3/dist/js/bootstrap.bundle.min.js',
  'https://cdn.jsdelivr.net/npm/bootstrap@5.3.3/dist/css/bootstrap.min.css',
  'https://cdn.jsdelivr.net/npm/react@18.3.1/umd/react.production.min.js',
  'https://cdn.jsdelivr.net/npm/react-dom@18.3.1/umd/react-dom.production.min.js',
  'https://cdn.jsdelivr.net/npm/chart.js@4.4.4/dist/chart.umd.min.js',
  'https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700;800&display=swap'
];
const NEVER_CACHE = /^\/(api\/|login|logout|platform|student\/logout|parent\/logout|service-worker\.js)/;
const EXTERNAL_HOSTS = /^https:\/\/(cdn\.jsdelivr\.net|cdnjs\.cloudflare\.com|unpkg\.com|fonts\.googleapis\.com|fonts\.gstatic\.com)\//;

// fetch that gives up (and releases the connection) after ms, so a blocked host never leaves requests hanging
function fetchT(req, ms, opts) {
  const ctl = new AbortController(), t = setTimeout(() => ctl.abort(), ms);
  const ext = opts && opts.signal;                                   // an outside signal (e.g. "the person is signing out") cancels this request too
  if (ext) { if (ext.aborted) ctl.abort(); else ext.addEventListener('abort', () => ctl.abort(), { once: true }); }
  return fetch(req, Object.assign({}, opts || {}, { signal: ctl.signal })).finally(() => clearTimeout(t));
}
function timeout(ms) { return new Promise((_, rej) => setTimeout(() => rej(new Error('timeout')), ms)); }
// Third-party assets are fetched in CORS mode (the pages ask for them with crossorigin="anonymous"); no-cors only as a fallback
async function fetchExternal(u, ms) {
  try { const r = await fetchT(new Request(u, { mode: 'cors', credentials: 'omit' }), ms); if (r.ok) return r; } catch (e) { /* fall through */ }
  const r = await fetchT(new Request(u, { mode: 'no-cors' }), ms); return r.type === 'opaque' ? r : null;
}


/* ---- the ONE login page, kept for offline use ----
   An anonymous copy of /login (no cookies are sent, so it holds no session, flash message or person's data) is stored in the shared
   static cache, together with the /static files it needs. It is shown when the server cannot be reached; the page's own script
   (unified-login.js) then signs the person in on this device. Refreshed whenever the login page is reached online. */
let loginShellAt = 0;
async function refreshLoginShell(force) {
  if (!force && Date.now() - loginShellAt < 10 * 60 * 1000) return;
  try {
    const res = await fetchT(new Request(LOGIN_PATH, { credentials: 'omit', cache: 'no-store' }), 8000);
    const type = res.headers.get('Content-Type') || '';
    if (!res.ok || res.redirected || !/text\/html/i.test(type)) return;
    const cache = await caches.open(STATIC_CACHE), html = await res.clone().text();
    await cache.put(LOGIN_PATH, res);
    loginShellAt = Date.now();
    const assets = [...new Set([...html.matchAll(/(?:href|src)="(\/static\/[^"#]+)"/g)].map((m) => m[1].replace(/&amp;/g, '&')))].slice(0, 60);
    for (let i = 0; i < assets.length; i += 6) {
      await Promise.all(assets.slice(i, i + 6).map(async (u) => {
        try { if (await cache.match(u, { ignoreVary: true })) return; const r = await fetchT(new Request(u, { credentials: 'same-origin' }), 8000); if (r && r.ok) await cache.put(u, r); } catch (e) { /* runtime caching fills it in */ }
      }));
    }
  } catch (e) { /* offline or blocked: keep the copy we already have */ }
}
async function loginShell() {
  const hit = await (await caches.open(STATIC_CACHE)).match(LOGIN_PATH, { ignoreVary: true });
  return hit ? new Response(await hit.clone().blob(), { status: 200, headers: { 'Content-Type': 'text/html; charset=utf-8', 'Cache-Control': 'no-store' } }) : null;
}

self.addEventListener('install', (event) => {
  event.waitUntil((async () => {
    const cache = await caches.open(STATIC_CACHE);
    await Promise.all(SHELL.map(async (u) => {                // one missing file must not fail the whole install
      try { const res = await fetch(new Request(u, { credentials: 'same-origin', cache: 'reload' })); if (res && res.ok) await cache.put(u, res); } catch (e) { /* filled in later */ }
    }));
    // V117: ALL static files, not just the short list above, so a page that was never opened still has its CSS / JS / charts offline.
    // (Static files hold no school data. Failures are ignored: a file that could not be fetched now is cached the first time it is used.)
    try {
      const m = await fetchT(new Request('/api/sync/static-manifest', { credentials: 'omit', cache: 'no-store' }), 8000);
      const files = m.ok ? ((await m.json()).files || []) : [];
      for (let i = 0; i < files.length; i += 8) {
        await Promise.all(files.slice(i, i + 8).map(async (u) => {
          try { if (await cache.match(u)) return; const r = await fetchT(new Request(u, { credentials: 'same-origin', cache: 'reload' }), 10000); if (r && r.ok) await cache.put(u, r); } catch (e) { /* filled in later */ }
        }));
      }
    } catch (e) { /* offline during install: the short list above and runtime caching still apply */ }
    EXTERNAL.forEach((u) => { fetchAsset(u, cache).catch(() => {}); });     // third-party files (and the font files named in the font stylesheet) in the background
    await refreshLoginShell(true);
    if (!self.registration.active) await self.skipWaiting();            // first install takes over at once; an UPDATE waits for the person (or for every tab to close)
  })());
});

self.addEventListener('activate', (event) => {
  event.waitUntil((async () => {
    // drop caches of older worker versions (and pre-V114 caches); NEVER touch other people's current page caches
    const keys = await caches.keys();
    await Promise.all(keys.filter((k) => (k.startsWith('sh-static-') && k !== STATIC_CACHE) || (k.startsWith('sh-pages-') && !k.startsWith(PAGE_PREFIX))
      || !k.startsWith('sh-')).map((k) => caches.delete(k)));
    await self.clients.claim();
  })());
});

/* ---- who is signed in right now on this device ---- */
async function activeUser() {
  try { const r = await (await caches.open(META_CACHE)).match(USER_KEY); return r ? (await r.text()) : ''; } catch (e) { return ''; }
}
async function setActiveUser(fp) {
  const c = await caches.open(META_CACHE);
  if (fp) await c.put(USER_KEY, new Response(fp)); else await c.delete(USER_KEY);
}

/* ---- the person's key lives in IndexedDB only while they are signed in (see offline-core.js) ---- */
/* V152: offline access of a remembered person = their key is on this device AND the server confirmed their session within the allowed
   window (the page stamps 'verifiedAt' every time the server says "signed in"; sign-out, an ended or revoked session clear it).
   After that window the worker stops serving their pages until they are online and verified again. */
function metaValue(key) {
  return new Promise((resolve) => {
    try {
      const r = indexedDB.open('sh-offline-v1');
      r.onerror = () => resolve(undefined);
      r.onsuccess = () => {
        const db = r.result; db.onversionchange = () => db.close();
        try {
          if (!db.objectStoreNames.contains('meta')) { db.close(); return resolve(undefined); }
          const g = db.transaction('meta').objectStore('meta').get(key);
          g.onsuccess = () => { db.close(); resolve(g.result); };
          g.onerror = () => { db.close(); resolve(undefined); };
        } catch (e) { db.close(); resolve(undefined); }
      };
    } catch (e) { resolve(undefined); }
  });
}
function setMetaValue(key, value) {
  return new Promise((resolve) => {
    try {
      const r = indexedDB.open('sh-offline-v1');
      r.onerror = () => resolve(false);
      r.onsuccess = () => {
        const db = r.result; db.onversionchange = () => db.close();
        try {
          if (!db.objectStoreNames.contains('meta')) { db.close(); return resolve(false); }
          const t = db.transaction('meta', 'readwrite'); t.objectStore('meta').put(value, key);
          t.oncomplete = () => { db.close(); resolve(true); }; t.onerror = t.onabort = () => { db.close(); resolve(false); };
        } catch (e) { db.close(); resolve(false); }
      };
    } catch (e) { resolve(false); }
  });
}
/* The server answered a protected page with its sign-in page: the session ended (expired, signed out elsewhere, account or school revoked).
   That person's offline access ends HERE - their saved pages are deleted and nothing of theirs is served again until the server signs them in.
   (Changes still waiting are untouched: they live in IndexedDB and are sent after the next sign-in.) */
async function endAccessFor(fp) {
  if (!fp) return;
  await setMetaValue('verifiedAt:' + fp, 0);
  try { await caches.delete(PAGE_PREFIX + fp); } catch (e) { /* ignore */ }
  await setActiveUser('');
  await broadcast({ type: 'ACCESS_ENDED' });
}
let lastSessionProbe = 0;
async function checkSessionAfterRedirect() {
  const user = await activeUser(); if (!user || Date.now() - lastSessionProbe < 30000) return; lastSessionProbe = Date.now();
  try {
    const r = await fetchT(new Request('/api/sync/session', { credentials: 'same-origin', cache: 'no-store' }), 4000), j = await r.json();
    if (j && j.authenticated === false) await endAccessFor(user);                // the server no longer knows this person (ended / revoked / signed out elsewhere)
  } catch (e) { /* unreachable or unreadable: say nothing, change nothing */ }
}
async function accessOk(fp) {
  if (!fp) return false;
  const v = await metaValue('verifiedAt:' + fp), days = (await metaValue('windowDays')) || 7;
  return !!v && Date.now() - v <= days * 86400000;
}
async function accessKey(fp) {                                              // the person's key, but only while their offline access is valid
  const key = await unlockedKey(fp);
  return key && (await accessOk(fp)) ? key : null;
}
function unlockedKey(fp) {
  return new Promise((resolve) => {
    if (!fp) return resolve(null);
    try {
      const r = indexedDB.open('sh-offline-v1');
      r.onerror = () => resolve(null);
      r.onsuccess = () => {
        const db = r.result; db.onversionchange = () => db.close();
        try {
          if (!db.objectStoreNames.contains('keys')) { db.close(); return resolve(null); }
          const g = db.transaction('keys').objectStore('keys').get('unlocked:' + fp);
          g.onsuccess = () => { db.close(); resolve(g.result || null); };
          g.onerror = () => { db.close(); resolve(null); };
        } catch (e) { db.close(); resolve(null); }
      };
    } catch (e) { resolve(null); }
  });
}
async function seal(res, key) {
  const buf = await res.clone().arrayBuffer(), iv = crypto.getRandomValues(new Uint8Array(12));
  const ct = new Uint8Array(await crypto.subtle.encrypt({ name: 'AES-GCM', iv }, key, buf));
  const out = new Uint8Array(12 + ct.length); out.set(iv, 0); out.set(ct, 12);
  return new Response(out, { status: 200, headers: { 'Content-Type': 'application/octet-stream', 'X-SH-Enc': '1', 'X-SH-CT': res.headers.get('Content-Type') || 'text/html; charset=utf-8' } });
}
async function unseal(res, key) {
  const u = new Uint8Array(await res.arrayBuffer());
  const pt = await crypto.subtle.decrypt({ name: 'AES-GCM', iv: u.slice(0, 12) }, key, u.slice(12));
  return new Response(pt, { status: 200, headers: { 'Content-Type': res.headers.get('X-SH-CT') || 'text/html; charset=utf-8', 'X-SH-Offline': '1' } });
}
/* '/?source=pwa' (the installed app's start URL) and '/' are the same page: tracking-only parameters are not part of the cache key */
function canon(path) {
  try { const u = new URL(path, self.location.origin); ['source', 'utm_source', 'utm_medium', 'utm_campaign'].forEach((k) => u.searchParams.delete(k)); return u.pathname + u.search; } catch (e) { return path; }
}
const isQuota = (e) => !!e && (e.name === 'QuotaExceededError' || /quota/i.test(String(e.message || e)));
async function evictOldest(name, n) {                                          // Cache keys() are in write order: the first ones are the oldest
  try { const c = await caches.open(name), keys = await c.keys(); await Promise.all(keys.slice(0, n).map((k) => c.delete(k))); } catch (e) { /* nothing to evict */ }
}
async function putPage(fp, key, path, res) {
  const name = PAGE_PREFIX + fp, sealed = await seal(res, key), k = canon(path);
  let cache = await caches.open(name);
  try { await cache.put(k, sealed.clone()); }
  catch (e) {
    if (!isQuota(e)) throw e;
    await evictOldest(name, 40);                                               // storage is full: drop this person's oldest copies and try once more
    try { await cache.put(k, sealed.clone()); } catch (e2) { await broadcast({ type: 'STORAGE_LOW' }); return false; }
  }
  const keys = await cache.keys();                                             // cap
  if (keys.length > PAGE_MAX) await Promise.all(keys.slice(0, keys.length - PAGE_MAX).map((x) => cache.delete(x)));
  return true;
}
async function getPage(fp, key, path) {
  const hit = await (await caches.open(PAGE_PREFIX + fp)).match(canon(path));
  if (!hit) return null;
  try { return await unseal(hit, key); } catch (e) { return null; }
}

self.addEventListener('message', (event) => {
  const d = event.data || {};
  event.waitUntil((async () => {
    if (d.type === 'SET_USER') await setActiveUser(d.fingerprint || '');                      // does NOT delete anyone's cache
    else if (d.type === 'LOCK') {                                                               // signed out: cache stays, but is unreadable
      // Stop the silent page download NOW. A page requested with the old session cookie that answers after /logout has cleared it would
      // hand the old session back to the browser and the person would still be signed in.
      if (prepCtl) { try { prepCtl.abort(); } catch (e) { /* already done */ } }
      await setActiveUser('');
    }
    else if (d.type === 'PURGE_USER' && d.fingerprint) {                                        // "remove this person from this device"
      await caches.delete(PAGE_PREFIX + d.fingerprint);
      if ((await activeUser()) === d.fingerprint) await setActiveUser('');
    } else if (d.type === 'SKIP_WAITING') {                                                     // the person agreed to the update ("Update now")
      await self.skipWaiting();
    } else if (d.type === 'SYNC_NOW') {                                                         // a page asks the worker to send the waiting changes
      const result = await drainQueue('page');
      if (event.ports && event.ports[0]) event.ports[0].postMessage({ ok: true, result });
      return;
    } else if (d.type === 'CACHE_STATS') {
      const stats = await cacheStats();
      if (event.ports && event.ports[0]) event.ports[0].postMessage({ ok: true, version: VERSION, stats });
      return;
    } else if (d.type === 'PREPARE' && Array.isArray(d.urls)) {
      if (event.ports && event.ports[0]) event.ports[0].postMessage({ ok: true });
      await prepare(d.urls, d.fingerprint || '');
      return;
    }
    if (event.ports && event.ports[0]) event.ports[0].postMessage({ ok: true });                // the page waits for this before it navigates
  })());
});

/* ---- PREPARE: the first time a person signs in on a device, download every page they need offline, silently.
   Starts from the menu pages and follows their links up to three levels (class lists -> score entry, roll calls, student pages ...),
   and stores the CSS/JS/fonts those pages use. Pages are rendered per user by the server, so each role gets exactly its own pages.
   Links that look like actions (delete, approve, export, logout ...) are never fetched. */
const SKIP_LINK = /(logout|delete|remove|approve|publish|activate|reset|export|download|print|backup|restore|impersonate|toggle|lock|send|clear|purge|\.(pdf|xlsx?|csv|zip|docx?)(\?|$))/i;
const BLOCK_PATH = /^\/(api\/|login|logout|platform|static\/|student\/|parent\/|school-logo|manifest|service-worker|offline)/;
const MAX_PAGES = 600, MAX_DEPTH = 3, CONCURRENCY = 6;
async function broadcast(msg) { for (const c of await self.clients.matchAll({ includeUncontrolled: true })) c.postMessage(msg); }

async function fetchAsset(a, stat) {
  if (await stat.match(a)) return;
  const ext = a.startsWith('http');
  try {
    const r = ext ? await fetchExternal(a, 10000) : await fetchT(a, 10000, { credentials: 'same-origin' });
    if (r && (r.ok || r.type === 'opaque')) {
      await stat.put(a, r.clone());
      if (/fonts\.googleapis\.com/.test(a) && r.ok) {                               // the font files named inside the stylesheet
        const css = await r.text();
        for (const m of css.matchAll(/url\((https:\/\/fonts\.gstatic\.com[^)]+)\)/g)) await fetchAsset(m[1], stat);
      }
    }
  } catch (e) { /* offline or blocked host: runtime caching fills it in later */ }
}

let prepCtl = null;                                                             // aborted when the person signs out mid-download
async function prepare(seed, fp) {
  const key = await unlockedKey(fp);
  if (!fp || !key) { await broadcast({ type: 'PREPARE_DONE', cached: 0, failed: 0, error: 'locked' }); return; }
  await setActiveUser(fp);
  prepCtl = new AbortController(); const sig = prepCtl.signal;
  const stat = await caches.open(STATIC_CACHE);
  const norm = (u) => { try { const x = new URL(u, self.location.origin); return x.origin === self.location.origin ? x.pathname + x.search : null; } catch (e) { return null; } };
  const todo = [], seen = new Set(), assets = new Set();
  const add = (u, depth) => { const n = norm(u); if (n && !seen.has(n) && seen.size < MAX_PAGES && !BLOCK_PATH.test(n)) { seen.add(n); todo.push({ u: n, depth }); } };
  seed.forEach((u) => add(u, 0));
  let done = 0, cached = 0, failed = 0, last = 0;
  async function worker() {
    for (let job; !sig.aborted && (job = todo.shift());) {
      try {
        /* X-SH-Prepare: this is the silent offline download, not the person using the app. The server never lets such a request change the browser's
           session cookie, so the crawl cannot queue "You don't have access to ..." messages for pages the person never opened, and cannot overwrite
           the cookie (and with it the security token of the form they are filling in) with an older copy. */
        const res = await fetchT(job.u, 20000, { credentials: 'same-origin', signal: sig, headers: { 'X-SH-Prepare': '1' } });
        if (res.ok && !res.redirected && res.headers.get('X-SH-User') === fp) {
          await putPage(fp, key, job.u, res.clone()); cached++;
          const html = await res.text();
          for (const m of html.matchAll(/(?:href|src)="([^"#]+)"/g)) {
            const h = m[1].replace(/&amp;/g, '&');
            if (/^\/static\//.test(h) || EXTERNAL_HOSTS.test(h)) assets.add(h);
            else if (job.depth < MAX_DEPTH && h.startsWith('/') && !h.startsWith('//') && !SKIP_LINK.test(h)) add(h, job.depth + 1);
          }
          for (const m of html.matchAll(/<link[^>]+href="(https:\/\/fonts\.googleapis\.com[^"]+)"/g)) assets.add(m[1].replace(/&amp;/g, '&'));
        } else failed++;
      } catch (e) { failed++; }
      done++;
      if (Date.now() - last > 250) { last = Date.now(); await broadcast({ type: 'PREPARE_PROGRESS', done, total: done + todo.length }); }
    }
  }
  await Promise.all(Array.from({ length: CONCURRENCY }, worker));
  const list = [...assets];
  for (let i = 0; i < list.length && !sig.aborted; i += 6) await Promise.all(list.slice(i, i + 6).map((a) => fetchAsset(a, stat)));
  await broadcast({ type: 'PREPARE_DONE', cached, failed, assets: list.length });
}

/* ---- Background Sync: send the waiting changes even when no page is open ----
   Uses the page engine itself (offline-core.js, imported above) against the same IndexedDB queue. The engine's lease guarantees one sender at a time
   (a page and this worker can never send the same change together) and the server's change-id idempotency covers a reply that gets lost. */
async function drainQueue(reason) {
  if (!self.SHOffline || !self.indexedDB) return { ok: false, reason: 'no-engine' };
  const store = self.SHOffline.idbStore(self.indexedDB);
  const cr = self.SHOffline.makeCrypto(self.crypto && self.crypto.subtle ? self.crypto.subtle : null, store);
  const core = self.SHOffline.createCore({ store, crypto: cr, fetch: (u, i) => self.fetch(u, i), FormData: self.FormData, Blob: self.Blob, AbortController: self.AbortController, navigator: self.navigator });
  await core.init();
  const st = await core.syncNow({ all: true });
  const info = { ok: true, reason, status: st.status, online: st.online, pending: st.pending, failed: st.failed, conflicts: st.conflicts, synced: st.synced, needsLogin: !!st.needsLogin, locked: !!st.locked, otherContext: !!st.otherContext };
  await broadcast(Object.assign({ type: 'SYNC_RESULT' }, info));
  return info;
}
self.addEventListener('sync', (event) => {
  if (event.tag !== SYNC_TAG) return;
  event.waitUntil((async () => {
    const r = await drainQueue('background-sync');
    // Anything the worker cannot do now but could do later (no connection, server busy) makes the browser retry with ITS back-off.
    // Needing a password, or waiting for an administrator, is not something a retry fixes: finish quietly - the page handles it when opened.
    if (r.ok && !r.needsLogin && !r.locked && !r.otherContext && (!r.online || (r.pending > 0 && r.failed === 0 && r.conflicts === 0 && r.status === 'failed'))) {
      if (!event.lastChance) throw new Error('retry later');
    }
  })());
});
self.addEventListener('periodicsync', (event) => {                                              // installed PWAs on Chrome: an occasional safety net
  if (event.tag === SYNC_TAG + '-periodic') event.waitUntil(drainQueue('periodic-sync').catch(() => {}));
});
async function cacheStats() {
  const out = { caches: {}, estimate: null };
  try { for (const k of await caches.keys()) { if (k.startsWith('sh-')) out.caches[k.startsWith(PAGE_PREFIX) ? 'pages:' + k.slice(PAGE_PREFIX.length, PAGE_PREFIX.length + 6) : k] = (await (await caches.open(k)).keys()).length; } } catch (e) { /* ignore */ }
  try { if (self.navigator && self.navigator.storage && self.navigator.storage.estimate) out.estimate = await self.navigator.storage.estimate(); } catch (e) { /* ignore */ }
  return out;
}

/* read-only JSON and tenant images: network first (short wait), then this person's own encrypted copy; same tenant tag check as pages */
async function sealedFetch(request, kind) {
  const url = new URL(request.url), path = url.pathname + url.search;
  try {
    const res = await fetchT(request, kind === 'image' ? 8000 : NAV_TIMEOUT_MS);
    if (res.ok && !res.redirected) {
      const tag = res.headers.get('X-SH-User'), user = await activeUser();
      if (tag && user && tag === user) { const key = await unlockedKey(user); if (key) { try { await putPage(user, key, path, res.clone()); } catch (e) { /* quota etc.: ignore */ } } }
    }
    return res;
  } catch (err) {
    const user = await activeUser(), key = await accessKey(user);
    if (user && key) { const hit = await getPage(user, key, path); if (hit) return hit; }
    return kind === 'api' ? new Response(JSON.stringify({ ok: false, offline: true }), { status: 503, headers: { 'Content-Type': 'application/json' } }) : new Response('', { status: 504 });
  }
}

async function savedCopy(path) {
  const user = await activeUser(), key = user ? await accessKey(user) : null;
  return user && key ? getPage(user, key, path) : null;
}
async function markStale(page) {
  const html = await page.text(), note = '<div class="no-print" role="status" style="padding:6px 12px;background:#fff3de;color:#8a4b00;font:14px sans-serif;text-align:center">Saved copy - it may be out of date. <a href="">Reload</a></div>';
  return new Response(html.replace(/<body[^>]*>/i, (m) => m + note), { status: 200, headers: page.headers });
}

async function handleNavigation(request, event) {
  const url = new URL(request.url), path = url.pathname + url.search;
  const cacheable = !NEVER_CACHE.test(url.pathname);
  const isLogin = url.pathname === LOGIN_PATH;
  const network = (async () => {
    const res = await fetch(request);
    if (isLogin && res.status < 500) refreshLoginShell(false);                 // the server answered: keep the anonymous copy fresh
    /* A protected page was redirected. For a browser navigation the worker only sees an "opaque" redirect (it cannot read where it points), so
       ask the server directly whether this person still has a session; if not, their offline access ends now. Throttled: at most every 30 s. */
    if (cacheable && !isLogin && (res.type === 'opaqueredirect' || (res.redirected && new URL(res.url).pathname === LOGIN_PATH))) await checkSessionAfterRedirect();
    if (cacheable && res.ok && !res.redirected) {
      const tag = res.headers.get('X-SH-User'), user = await activeUser();
      if (tag && user && tag === user) {
        const key = await unlockedKey(user);
        if (key) { try { await putPage(user, key, path, res.clone()); } catch (e) { /* quota etc.: ignore */ } }
      }
    }
    return res;
  })();
  try {
    network.catch(() => {});                                        // handled below; never an unhandled rejection
    // after a save (or on a page with nothing saved) wait for the server; otherwise show the saved copy and keep downloading
    const saved = cacheable && !isLogin && Date.now() - lastWriteAt > AFTER_WRITE_MS ? await savedCopy(path) : null;
    if (!saved) return await Promise.race([network, timeout(NAV_GIVE_UP_MS)]);
    event.waitUntil(network.catch(() => {}));
    const first = await Promise.race([network, new Promise((r) => setTimeout(() => r(null), weakNet() ? 800 : NAV_TIMEOUT_MS))]);
    return first || markStale(saved);
  } catch (err) {
    let user = await activeUser(), key = user ? await accessKey(user) : null;
    /* V152: a remembered person with valid offline access is never shown the sign-in page: it opens their dashboard instead */
    if (isLogin && user && key) return Response.redirect(new URL('/dashboard', self.location.origin).href, 302);
    if (cacheable) {
      if (user && key) {
        let page = await getPage(user, key, path);
        if (!page && url.pathname === '/') page = await getPage(user, key, '/dashboard');     // the installed app's start URL opens the dashboard offline
        if (page) return markStale(page);
      }
    }
    /* V155: a signed-in person who opens a page that was never saved is NOT shown a "not available offline" screen: they are taken to their
       saved dashboard (the page they can always use offline). Only if even that is missing does the sign-in page below appear. */
    if (user && key) {
      const dash = await getPage(user, key, '/dashboard');
      if (dash) return url.pathname === '/dashboard' ? dash : Response.redirect(new URL('/dashboard', self.location.origin).href, 302);
    }
    // Nobody is signed in on this device (or nothing at all is saved): show the ONE login page, which signs in offline when the connection is down.
    { const lg = await loginShell(); if (lg) return lg; }
    const shell = await (await caches.open(STATIC_CACHE)).match('/offline');
    return shell || new Response('You are offline.', { status: 503, headers: { 'Content-Type': 'text/plain' } });
  }
}

async function staleWhileRevalidate(request) {
  const cache = await caches.open(STATIC_CACHE);
  let hit = await cache.match(request, { ignoreVary: true });
  const same = new URL(request.url).origin === self.location.origin;
  if (!hit && same) hit = await cache.match(request, { ignoreVary: true, ignoreSearch: true });   // V117: same file, different ?v= cache-buster
  if (hit && (!same || Date.now() - (checkedAt.get(request.url) || 0) < (weakNet() ? 3600000 : 600000))) return hit;   // CDN URLs are version-pinned
  checkedAt.set(request.url, Date.now());
  const net = fetchT(request, same ? 15000 : 3000).then((res) => { if (res && (res.ok || res.type === 'opaque')) cache.put(request, res.clone()).catch((e) => { if (isQuota(e)) broadcast({ type: 'STORAGE_LOW' }); }); return res; }).catch(() => null);
  if (hit) return hit;
  const res = await Promise.race([net, new Promise((r) => setTimeout(() => r(null), same ? 15000 : 2500))]);   // never hang a page on a blocked host
  return res || new Response('', { status: 504 });
}

self.addEventListener('fetch', (event) => {
  const req = event.request;
  if (req.method !== 'GET') { if (!new URL(req.url).pathname.startsWith('/api/sync/')) lastWriteAt = Date.now(); return; }
  const url = new URL(req.url);
  if (req.mode === 'navigate') { event.respondWith(handleNavigation(req, event)); return; }
  if (url.origin === self.location.origin) {
    if (url.pathname === '/offline' || url.pathname === '/manifest.json' || url.pathname.startsWith('/static/')) event.respondWith(staleWhileRevalidate(req));
    else if (API_READ.test(url.pathname)) event.respondWith(sealedFetch(req, 'api'));
    else if (TENANT_IMAGE.test(url.pathname)) event.respondWith(sealedFetch(req, 'image'));
    return;                                               // everything else (JSON, downloads, uploads): normal network handling
  }
  if (EXTERNAL_HOSTS.test(req.url)) event.respondWith(staleWhileRevalidate(req));
});
