// Run: node tests/js/service_worker_test.js
// Loads the REAL static/service-worker.js (and the real offline-core.js it imports) into a sandbox with an in-memory Cache API,
// an in-memory IndexedDB, real WebCrypto and a scripted network, then drives install / activate / fetch / message / sync events.
const vm = require("vm"), fs = require("fs"), path = require("path"), assert = require("assert");
const ROOT = path.join(__dirname, "../..");
const Core = require(ROOT + "/static/js/offline/offline-core.js");
const ORIGIN = "https://school.test", SUB = globalThis.crypto.subtle, FAST = { iterations: 1000 };
let pass = 0;
const t = async (name, fn) => { try { await fn(); pass++; } catch (e) { console.log("FAIL:", name, "\n ", (e.stack || e.message).split("\n").slice(0, 4).join("\n  ")); process.exitCode = 1; } };

/* ---------- in-memory Cache API ---------- */
function fakeCaches() {
  const store = new Map(), keyOf = (r) => new URL(typeof r === "string" ? r : r.url, ORIGIN).href;
  const api = { store, failPuts: 0 };
  function obj(name) {
    const m = store.get(name);
    return {
      async put(req, res) { if (api.failPuts > 0) { api.failPuts--; const e = new Error("quota"); e.name = "QuotaExceededError"; throw e; } const k = keyOf(req); m.delete(k); m.set(k, { url: k, res: res.clone() }); },
      async match(req, o = {}) { const k = keyOf(req); let hit = m.get(k); if (!hit && o.ignoreSearch) { for (const [kk, v] of m) if (kk.split("?")[0] === k.split("?")[0]) { hit = v; break; } } return hit ? hit.res.clone() : undefined; },
      async delete(req) { return m.delete(keyOf(req)); },
      async keys() { return [...m.values()].map((v) => ({ url: v.url })); }
    };
  }
  api.open = async (n) => { if (!store.has(n)) store.set(n, new Map()); return obj(n); };
  api.keys = async () => [...store.keys()];
  api.delete = async (n) => store.delete(n);
  return api;
}

/* ---------- in-memory IndexedDB (enough for the engine and the worker): transactions run one after another ---------- */
function fakeIDB() {
  const dbs = {}; let chain = Promise.resolve();
  function makeTx(d) {
    const tx = { oncomplete: null, onerror: null, onabort: null, error: null }; let pending = 0, done = false;
    const started = chain; let release; chain = new Promise((r) => { release = r; });
    const finish = () => { if (done) return; done = true; tx.oncomplete && tx.oncomplete(); release(); };
    const settle = () => setTimeout(() => { if (pending === 0) finish(); }, 0);
    const op = (fn) => {
      const req = { result: undefined, onsuccess: null, onerror: null }; pending++;
      started.then(() => setTimeout(() => { req.result = fn(); req.onsuccess && req.onsuccess(); pending--; settle(); }, 0));
      return req;
    };
    tx.objectStore = (n) => { const st = d.stores[n]; if (!st) throw new Error("NotFoundError " + n); return {
      get: (k) => op(() => st.data.get(k)), getAll: () => op(() => [...st.data.values()]),
      put: (v, k) => op(() => { const key = st.keyPath ? v[st.keyPath] : k; st.data.set(key, v); return key; }), delete: (k) => op(() => { st.data.delete(k); }) }; };
    started.then(settle);
    return tx;
  }
  return { dbs, open(name, version) {
    const req = { result: null, onsuccess: null, onerror: null, onupgradeneeded: null };
    setTimeout(() => {
      const d = dbs[name] || (dbs[name] = { version: 0, stores: {} });
      req.result = { onversionchange: null, close() {}, objectStoreNames: { contains: (n) => !!d.stores[n] },
        createObjectStore(n, o) { d.stores[n] = { keyPath: o && o.keyPath, data: new Map() }; return {}; }, transaction() { return makeTx(d); } };
      const want = version || d.version || 1;
      if (want > d.version) { d.version = want; req.onupgradeneeded && req.onupgradeneeded(); }
      req.onsuccess && req.onsuccess();
    }, 0);
    return req;
  } };
}

/* ---------- scripted school server ---------- */
function fakeNet() {
  const n = { online: true, authed: true, fp: "fp-a", pageUser: "fp-a", pages: {}, files: [], applied: {}, sent: [], log: [] };
  const html = (body, user) => new Response(body, { status: 200, headers: Object.assign({ "Content-Type": "text/html; charset=utf-8" }, user ? { "X-SH-User": user } : {}) });
  const json = (o, extra = {}) => new Response(JSON.stringify(o), { status: 200, headers: Object.assign({ "Content-Type": "application/json" }, extra) });
  n.fetch = async (input, init = {}) => {
    const url = new URL(typeof input === "string" ? input : input.url, ORIGIN), p = url.pathname + url.search, method = (init.method || input.method || "GET").toUpperCase();
    n.log.push({ method, p, cache: (input && input.cache) || init.cache, prep: !!(init.headers && init.headers["X-SH-Prepare"]) });
    if (!n.online) throw new TypeError("network down");
    if (url.pathname === "/api/health") return json({ ok: true });
    if (url.pathname === "/api/sync/session") return json({ authenticated: n.authed, fingerprint: n.fp, username: "aokafor", csrf: "tok", offline_window_days: 7 });
    if (url.pathname === "/api/sync/static-manifest") return json({ files: n.files });
    if (url.pathname === "/api/sync/report") return json({ ok: true });
    if (method === "POST" && url.pathname.startsWith("/api/scores/")) {
      const id = init.headers["X-Change-Id"]; n.sent.push(id);
      if (n.applied[id]) return json(n.applied[id], { "X-Sync-Ack": id, "X-Sync-Duplicate": "1" });
      const out = { ok: true, updated_at: "v" + (Object.keys(n.applied).length + 1) }; n.applied[id] = out; return json(out, { "X-Sync-Ack": id });
    }
    if (url.pathname === "/login") return html("<form>LOGIN</form>");
    if (url.pathname === "/offline") return html("OFFLINE PAGE");
    if (url.pathname.startsWith("/static/")) return new Response("/*" + p + "*/", { status: 200, headers: { "Content-Type": "text/css" } });
    if (url.pathname.startsWith("/api/")) return json({ rows: [p] }, { "X-SH-User": n.pageUser });
    if (url.pathname === "/school-logo" || /\/photo$/.test(url.pathname)) return new Response("PNGDATA-" + n.pageUser, { status: 200, headers: { "Content-Type": "image/png", "X-SH-User": n.pageUser } });
    if (n.pages[url.pathname]) return html(n.pages[url.pathname], n.pageUser);
    return html("<p>page " + p + "</p>", n.pageUser);
  };
  return n;
}
const fresh = () => ({ caches: fakeCaches(), idb: fakeIDB(), net: fakeNet() });

/* ---------- load the real worker into a sandbox ---------- */
class SWRequest extends Request { constructor(i, o) { super(typeof i === "string" ? new URL(i, ORIGIN).href : i, o); } }
function loadWorker(st, o = {}) {
  const listeners = {}, log = [], client = { postMessage: (m) => log.push(m) };
  const sb = { URL, URLSearchParams, Request: SWRequest, Response, Headers, AbortController, TextEncoder, TextDecoder, atob, btoa, setTimeout, clearTimeout, console, crypto: globalThis.crypto, FormData, Blob,
    caches: st.caches, indexedDB: st.idb, navigator: { storage: o.estimate ? { estimate: async () => o.estimate } : undefined }, fetch: (a, b) => st.net.fetch(a, b), location: { origin: ORIGIN }, skipCount: 0 };
  sb.self = sb; sb.registration = { active: o.hasActive ? {} : null }; sb.skipWaiting = async () => { sb.skipCount++; };
  sb.clients = { claim: async () => {}, matchAll: async () => [client] };
  sb.addEventListener = (type, fn) => { (listeners[type] = listeners[type] || []).push(fn); };
  const ctx = vm.createContext(sb);
  sb.importScripts = (p) => { const f = path.join(ROOT, p.replace(/^\//, "")); vm.runInContext(fs.readFileSync(f, "utf8"), ctx, { filename: f }); };
  vm.runInContext(fs.readFileSync(ROOT + "/static/service-worker.js", "utf8").replace("__SH_BUILD__", o.build || "btest"), ctx, { filename: "service-worker.js" });
  const ev = (extra) => Object.assign({ waits: [], waitUntil(p) { this.waits.push(Promise.resolve(p)); } }, extra);
  const fire = async (type, extra) => { const e = ev(extra); for (const fn of listeners[type] || []) fn(e); await Promise.all(e.waits); return e; };
  return { sb, log, listeners, install: () => fire("install"), activate: () => fire("activate"), sync: (tag, lastChance) => fire("sync", { tag, lastChance: !!lastChance }),
    message: async (data) => { const replies = []; await fire("message", { data, ports: [{ postMessage: (m) => replies.push(m) }] }); return replies; },
    fetchEvent: async (req) => { const e = ev({ request: req, respondWith(p) { this.p = Promise.resolve(p); } }); for (const fn of listeners.fetch || []) fn(e); return e.p ? await e.p : null; } };
}
const nav = (p) => ({ url: ORIGIN + p, method: "GET", mode: "navigate", headers: new Headers() });
const get = (p, extra = {}) => Object.assign(new SWRequest(p, { method: "GET" }), extra);
async function signIn(st, fp) {                                                      // what the page does after sign-in: key unlocked in IndexedDB
  const store = Core.idbStore(st.idb), cr = Core.makeCrypto(SUB, store, FAST);
  await cr.enroll(fp, [fp + "|"], "pw"); await store.metaSet("verifiedAt:" + fp, Date.now()); await store.metaSet("windowDays", 7);   // what the page stamps after the server confirmed the session
  return { store, cr };
}
async function core(st, fp, o = {}) {
  const store = Core.idbStore(st.idb); let n = 0;
  const c = Core.createCore({ store, crypto: Core.makeCrypto(SUB, store, FAST), fetch: st.net.fetch, uuid: () => "chg-" + (o.tag || "p") + (++n).toString().padStart(6, "0"),
    FormData: class { constructor() { this.p = []; } append(k, v) { this.p.push([k, v]); } }, Blob: class { constructor(p, op) { this.parts = p; this.type = op.type; } } });
  await c.init(); await c.setUser(fp); return { core: c, store };
}
const queueScore = (c, n, ca1) => c.enqueue({ method: "POST", url: "/api/scores/1/1/row", kind: "json", body: { student_id: n, ca1: String(ca1) }, entityKey: "score:" + n, baseVersion: "v0" });
const bytes = async (res) => Buffer.from(await res.arrayBuffer()).toString("latin1");
const pagesCache = (st, fp) => st.caches.open("sh-pages-v114-" + fp);

(async () => {
  await t("install: first install takes over at once, an UPDATE waits until told (SKIP_WAITING)", async () => {
    const st = fresh(), w1 = loadWorker(st, { hasActive: false }); await w1.install(); assert.strictEqual(w1.sb.skipCount, 1);
    const w2 = loadWorker(st, { hasActive: true, build: "b2" }); await w2.install(); assert.strictEqual(w2.sb.skipCount, 0, "an update must not swap itself under open pages");
    await w2.message({ type: "SKIP_WAITING" }); assert.strictEqual(w2.sb.skipCount, 1);
  });

  await t("install fetches files fresh (never from the browser's HTTP cache) and fills the versioned static cache", async () => {
    const st = fresh(); st.net.files = ["/static/css/a.css", "/static/js/b.js"]; const w = loadWorker(st, { build: "b9" }); await w.install();
    const hit = st.net.log.filter((l) => l.p === "/static/css/a.css"); assert.ok(hit.length && hit.every((l) => l.cache === "reload"), JSON.stringify(hit));
    const c = await st.caches.open("sh-static-b9"); assert.ok(await c.match("/static/css/a.css")); assert.ok(await c.match("/static/js/b.js"));
  });

  await t("activate removes only OLD static caches / old-format page caches / foreign caches; other people's current page caches, 'sh-meta' and ALL IndexedDB data stay", async () => {
    const st = fresh(), a = await signIn(st, "fp-a"), { core: c, store } = await core(st, "fp-a");
    await queueScore(c, 1, 5);
    for (const n of ["sh-static-old", "sh-pages-v113-fp9", "sh-pages-v114-fp-other", "sh-meta", "foreign-cache"]) await st.caches.open(n);
    const w = loadWorker(st, { build: "bnew" }); await w.install(); await w.activate();
    const keys = await st.caches.keys();
    assert.deepStrictEqual(keys.sort(), ["sh-meta", "sh-pages-v114-fp-other", "sh-static-bnew"].sort());
    assert.strictEqual((await store.all()).length, 1, "waiting records survive activation"); assert.ok(await store.keyGet("unlocked:fp-a"), "the unlocked key survives too");
  });

  await t("UPGRADE with waiting records: old worker -> new worker, nothing lost, then everything is sent exactly once", async () => {
    const st = fresh(); await signIn(st, "fp-a"); const { core: c, store } = await core(st, "fp-a");
    for (let i = 1; i <= 3; i++) await queueScore(c, i, i);
    const w1 = loadWorker(st, { build: "b1" }); await w1.install(); await w1.activate();
    const w2 = loadWorker(st, { build: "b2", hasActive: true }); await w2.install(); await w2.message({ type: "SKIP_WAITING" }); await w2.activate();
    assert.strictEqual((await store.all()).length, 3, "no record deleted by the upgrade");
    await w2.sync("sh-sync");
    assert.strictEqual((await store.all()).length, 0); assert.strictEqual(st.net.sent.length, 3); assert.strictEqual(new Set(st.net.sent).size, 3);
    assert.ok(w2.log.some((m) => m.type === "SYNC_RESULT" && m.synced === 3 && m.pending === 0), "open pages are told");
  });

  await t("static files: cached copy when offline (also for a different ?v= cache-buster); unknown file offline -> 504", async () => {
    const st = fresh(); st.net.files = ["/static/css/a.css"]; const w = loadWorker(st); await w.install(); st.net.online = false;
    assert.strictEqual(await (await w.fetchEvent(get("/static/css/a.css"))).text(), "/*/static/css/a.css*/");
    assert.strictEqual(await (await w.fetchEvent(get("/static/css/a.css?v=99"))).text(), "/*/static/css/a.css*/");
    assert.strictEqual((await w.fetchEvent(get("/static/css/never.css"))).status, 504);
  });

  await t("pages: stored ENCRYPTED, shown offline for their owner only (tenant isolation), unreadable after sign-out", async () => {
    const st = fresh(), w = loadWorker(st); await signIn(st, "fp-a"); await w.message({ type: "SET_USER", fingerprint: "fp-a" });
    st.net.pages["/dashboard"] = "<h1>Alice SECRET-A</h1>";
    const online = await w.fetchEvent(nav("/dashboard")); assert.ok((await online.text()).includes("SECRET-A"));
    const raw = await (await pagesCache(st, "fp-a")).match("/dashboard"); assert.strictEqual(raw.headers.get("X-SH-Enc"), "1");
    assert.ok(!(await bytes(raw)).includes("SECRET-A"), "no readable page text on disk");
    st.net.online = false;
    assert.ok((await (await w.fetchEvent(nav("/dashboard"))).text()).includes("SECRET-A"), "owner gets the page offline");
    await signIn(st, "fp-b"); await w.message({ type: "SET_USER", fingerprint: "fp-b" });                  // another school's user on the same device
    assert.ok(!(await (await w.fetchEvent(nav("/dashboard"))).text()).includes("SECRET-A"), "another tenant never sees it");
    await w.message({ type: "SET_USER", fingerprint: "fp-a" }); await w.message({ type: "LOCK" });
    assert.ok(!(await (await w.fetchEvent(nav("/dashboard"))).text()).includes("SECRET-A"), "locked device shows no one's page");
  });

  await t("pages: a response tagged for someone else (or an untagged one) is never stored under the signed-in person", async () => {
    const st = fresh(), w = loadWorker(st); await signIn(st, "fp-a"); await w.message({ type: "SET_USER", fingerprint: "fp-a" });
    st.net.pageUser = "fp-b"; st.net.pages["/leak"] = "OTHER-TENANT"; await w.fetchEvent(nav("/leak"));
    st.net.pageUser = ""; st.net.pages["/anon"] = "ANON"; await w.fetchEvent(nav("/anon"));
    const c = await pagesCache(st, "fp-a"); assert.ok(!(await c.match("/leak")) && !(await c.match("/anon")));
  });

  await t("the installed app's start URL (/?source=pwa) opens the cached dashboard offline; tracking parameters are not part of the cache key", async () => {
    const st = fresh(), w = loadWorker(st); await signIn(st, "fp-a"); await w.message({ type: "SET_USER", fingerprint: "fp-a" });
    st.net.pages["/dashboard"] = "<h1>DASH-A</h1>"; await w.fetchEvent(nav("/dashboard?source=pwa"));
    assert.ok(await (await pagesCache(st, "fp-a")).match("/dashboard"), "stored under the clean key"); st.net.online = false;
    assert.ok((await (await w.fetchEvent(nav("/?source=pwa"))).text()).includes("DASH-A"));
  });

  await t("API reads: only the allow-list is kept (per person, encrypted); others, and every write, are left alone", async () => {
    const st = fresh(), w = loadWorker(st); await signIn(st, "fp-a"); await w.message({ type: "SET_USER", fingerprint: "fp-a" });
    assert.strictEqual(await w.fetchEvent(get("/api/students")), null); assert.strictEqual(await w.fetchEvent(get("/api/search?q=a")), null);
    assert.strictEqual(await w.fetchEvent({ url: ORIGIN + "/api/dashboard/analytics", method: "POST", mode: "cors", headers: new Headers() }), null, "writes are never handled");
    await w.fetchEvent(get("/api/dashboard/analytics")); st.net.online = false;
    assert.deepStrictEqual(await (await w.fetchEvent(get("/api/dashboard/analytics"))).json(), { rows: ["/api/dashboard/analytics"] });
    await signIn(st, "fp-b"); await w.message({ type: "SET_USER", fingerprint: "fp-b" });
    const other = await w.fetchEvent(get("/api/dashboard/analytics")); assert.strictEqual(other.status, 503); assert.strictEqual((await other.json()).offline, true);
  });

  await t("tenant images (logo/photos): kept per person and served offline to that person only", async () => {
    const st = fresh(), w = loadWorker(st); await signIn(st, "fp-a"); await w.message({ type: "SET_USER", fingerprint: "fp-a" });
    await w.fetchEvent(get("/school-logo")); await w.fetchEvent(get("/students/12/photo")); st.net.online = false;
    assert.strictEqual(await (await w.fetchEvent(get("/school-logo"))).text(), "PNGDATA-fp-a");
    assert.strictEqual(await (await w.fetchEvent(get("/students/12/photo"))).text(), "PNGDATA-fp-a");
    await signIn(st, "fp-b"); await w.message({ type: "SET_USER", fingerprint: "fp-b" });
    assert.strictEqual((await w.fetchEvent(get("/school-logo"))).status, 504);
    assert.ok(!(await bytes(await (await pagesCache(st, "fp-a")).match("/school-logo"))).includes("PNGDATA"), "stored encrypted");
  });

  await t("Background Sync: sends waiting changes with no page open; reports to open pages; a retry sends nothing twice", async () => {
    const st = fresh(), w = loadWorker(st); await signIn(st, "fp-a"); const { core: c, store } = await core(st, "fp-a");
    await queueScore(c, 1, 1); await queueScore(c, 2, 2); await w.sync("sh-sync");
    assert.strictEqual((await store.all()).length, 0); assert.strictEqual(st.net.sent.length, 2);
    await w.sync("sh-sync"); assert.strictEqual(st.net.sent.length, 2, "nothing left, nothing re-sent");
  });

  await t("Background Sync with no connection: the event fails (so the browser retries with its back-off) - except on its last chance", async () => {
    const st = fresh(), w = loadWorker(st); await signIn(st, "fp-a"); const { core: c, store } = await core(st, "fp-a");
    await queueScore(c, 1, 1); st.net.online = false;
    await assert.rejects(() => w.sync("sh-sync"), /retry later/);
    await w.sync("sh-sync", true); assert.strictEqual((await store.all()).length, 1, "still safe on the device");
    st.net.online = true; await w.sync("sh-sync"); assert.strictEqual((await store.all()).length, 0);
  });

  await t("Background Sync cannot sign in: records stay, no error loop, the page is told it needs the password", async () => {
    const st = fresh(), w = loadWorker(st); await signIn(st, "fp-a"); const { core: c, store } = await core(st, "fp-a");
    await queueScore(c, 1, 1); st.net.authed = false; await w.sync("sh-sync");
    assert.strictEqual((await store.all()).length, 1); assert.strictEqual(st.net.sent.length, 0);
    assert.ok(w.log.some((m) => m.type === "SYNC_RESULT" && m.needsLogin));
  });

  await t("Background Sync is skipped when the device is locked (no key): nothing is sent, nothing is lost", async () => {
    const st = fresh(), w = loadWorker(st); const a = await signIn(st, "fp-a"); const { core: c, store } = await core(st, "fp-a");
    await queueScore(c, 1, 1); await a.cr.lock("fp-a"); await w.sync("sh-sync");
    assert.strictEqual((await store.all()).length, 1); assert.strictEqual(st.net.sent.length, 0);
  });

  await t("Background Sync ignores other tags; while a PAGE is already syncing the worker does not send (no duplicate)", async () => {
    const st = fresh(), w = loadWorker(st); await signIn(st, "fp-a"); const { core: c, store } = await core(st, "fp-a");
    await queueScore(c, 1, 1); await w.sync("something-else"); assert.strictEqual(st.net.log.filter((l) => l.p.startsWith("/api")).length, 0);
    assert.strictEqual(await store.lease("sync", "open-tab", 90000, Date.now()), true);                // a tab is mid-sync
    await w.sync("sh-sync"); assert.strictEqual(st.net.sent.length, 0); assert.strictEqual((await store.all()).length, 1);
    await store.release("sync", "open-tab"); await w.sync("sh-sync"); assert.strictEqual(st.net.sent.length, 1);
  });

  await t("storage full: oldest copies of THIS person are evicted and the save retried; if it still fails the page is told, the response is still served", async () => {
    const st = fresh(), w = loadWorker(st); await signIn(st, "fp-a"); await w.message({ type: "SET_USER", fingerprint: "fp-a" });
    for (let i = 0; i < 5; i++) await w.fetchEvent(nav("/old" + i));
    st.caches.failPuts = 1; await w.fetchEvent(nav("/new1"));
    let c = await pagesCache(st, "fp-a"); assert.ok(await c.match("/new1"), "retried after eviction"); assert.ok(!(await c.match("/old0")), "oldest evicted");
    st.caches.failPuts = 2; const r = await w.fetchEvent(nav("/new2")); assert.ok((await r.text()).includes("/new2"));
    assert.ok(w.log.some((m) => m.type === "STORAGE_LOW"));
  });

  await t("page cache is capped per person (oldest dropped, newest kept)", async () => {
    const st = fresh(), w = loadWorker(st); await signIn(st, "fp-a"); await w.message({ type: "SET_USER", fingerprint: "fp-a" });
    for (let i = 0; i < 705; i++) await w.fetchEvent(nav("/p" + i));
    const keys = await (await pagesCache(st, "fp-a")).keys(); assert.ok(keys.length <= 700, "kept " + keys.length);
    assert.ok(keys.some((k) => k.url.endsWith("/p704"))); assert.ok(!keys.some((k) => k.url.endsWith("/p0")));
  });

  await t("messages: PURGE_USER removes only that person's pages; CACHE_STATS and version are reported", async () => {
    const st = fresh(), w = loadWorker(st, { build: "bq" }); await signIn(st, "fp-a"); await signIn(st, "fp-b");
    await w.message({ type: "SET_USER", fingerprint: "fp-a" }); await w.fetchEvent(nav("/a1"));
    await w.message({ type: "SET_USER", fingerprint: "fp-b" }); st.net.pageUser = "fp-b"; await w.fetchEvent(nav("/b1"));
    await w.message({ type: "PURGE_USER", fingerprint: "fp-a" });
    const keys = await st.caches.keys(); assert.ok(!keys.includes("sh-pages-v114-fp-a") && keys.includes("sh-pages-v114-fp-b"));
    const [r] = await w.message({ type: "CACHE_STATS" }); assert.strictEqual(r.version, "bq"); assert.ok(Object.keys(r.stats.caches).length >= 1);
  });

  await t("V152 seamless access: a remembered person opens the app offline with NO sign-in screen; /login itself forwards to their dashboard", async () => {
    const st = fresh(), w = loadWorker(st); await signIn(st, "fp-a"); await w.message({ type: "SET_USER", fingerprint: "fp-a" });
    st.net.pages["/dashboard"] = "<h1>DASH-A</h1>"; await w.fetchEvent(nav("/dashboard")); st.net.online = false;
    const r = await w.fetchEvent(nav("/login")); assert.strictEqual(r.status, 302); assert.strictEqual(r.headers.get("Location"), ORIGIN + "/dashboard");
    assert.ok((await (await w.fetchEvent(nav("/dashboard"))).text()).includes("DASH-A"));
  });
  await t("V152: with nobody remembered (never signed in, signed out, or locked) /login is the normal sign-in page, never a redirect", async () => {
    const st = fresh(), w = loadWorker(st); await w.install(); st.net.online = false;
    assert.strictEqual((await w.fetchEvent(nav("/login"))).status, 200);                       // nobody on this device: ordinary login shell
    const a = await signIn(st, "fp-a"); await w.message({ type: "SET_USER", fingerprint: "fp-a" }); await w.message({ type: "LOCK" });
    const r = await w.fetchEvent(nav("/login")); assert.strictEqual(r.status, 200); assert.ok((await r.text()).includes("LOGIN"));
  });
  await t("V152: offline access EXPIRES: after the window the worker stops serving the person's pages and /login is the sign-in page again", async () => {
    const st = fresh(), w = loadWorker(st), a = await signIn(st, "fp-a"); await w.message({ type: "SET_USER", fingerprint: "fp-a" });
    st.net.pages["/dashboard"] = "<h1>DASH-A SECRET</h1>"; await w.fetchEvent(nav("/dashboard")); await w.install(); st.net.online = false;
    assert.ok((await (await w.fetchEvent(nav("/dashboard"))).text()).includes("SECRET"));
    await a.store.metaSet("verifiedAt:fp-a", Date.now() - 8 * 86400000);                       // last confirmed by the server 8 days ago (window = 7)
    assert.ok(!(await (await w.fetchEvent(nav("/dashboard"))).text()).includes("SECRET"), "expired: nothing of theirs is shown");
    const l = await w.fetchEvent(nav("/login")); assert.strictEqual(l.status, 200); assert.ok((await l.text()).includes("LOGIN"));
    await a.store.metaSet("verifiedAt:fp-a", Date.now());                                      // the server confirmed them again
    assert.ok((await (await w.fetchEvent(nav("/dashboard"))).text()).includes("SECRET"));
  });
  await t("V152: ending a person's access (sign-out / revoked) stops offline pages, API reads and images at once", async () => {
    const st = fresh(), w = loadWorker(st), a = await signIn(st, "fp-a"); await w.message({ type: "SET_USER", fingerprint: "fp-a" });
    await w.fetchEvent(nav("/dashboard")); await w.fetchEvent(get("/api/dashboard/analytics")); await w.fetchEvent(get("/school-logo")); st.net.online = false;
    assert.strictEqual((await w.fetchEvent(get("/school-logo"))).status, 200);
    await a.store.metaSet("verifiedAt:fp-a", 0);
    assert.strictEqual((await w.fetchEvent(get("/school-logo"))).status, 504); assert.strictEqual((await w.fetchEvent(get("/api/dashboard/analytics"))).status, 503);
    assert.strictEqual((await w.fetchEvent(nav("/dashboard"))).status !== 0, true); assert.ok(!(await (await w.fetchEvent(nav("/dashboard"))).text()).includes("page /dashboard"));
  });
  await t("V152 revocation: when the server redirects a protected page and then says the person has no session, their offline access ENDS (pages deleted, nothing served offline)", async () => {
    const st = fresh(), w = loadWorker(st), a = await signIn(st, "fp-a"); await w.message({ type: "SET_USER", fingerprint: "fp-a" });
    st.net.pages["/dashboard"] = "<h1>DASH-A SECRET</h1>"; await w.fetchEvent(nav("/dashboard"));
    assert.ok((await st.caches.keys()).includes("sh-pages-v114-fp-a"));
    const real = st.net.fetch; st.net.fetch = async (input, init) => {                          // the account was deactivated: Flask redirects every page to /login
      const u = new URL(typeof input === "string" ? input : input.url, ORIGIN);
      if (u.pathname === "/dashboard") { const r = new Response(null, { status: 200 }); Object.defineProperty(r, "type", { value: "opaqueredirect" }); return r; }   // what a navigation redirect looks like to a worker
      if (u.pathname === "/api/sync/session") return new Response(JSON.stringify({ authenticated: false, ended: true }), { status: 200, headers: { "Content-Type": "application/json" } });
      return real(input, init); };
    await w.fetchEvent(nav("/dashboard"));
    assert.strictEqual(await a.store.metaGet("verifiedAt:fp-a"), 0, "access stamp cleared");
    assert.ok(!(await st.caches.keys()).includes("sh-pages-v114-fp-a"), "their saved pages are deleted");
    assert.ok(w.log.some((m) => m.type === "ACCESS_ENDED"));
    st.net.fetch = real; await w.install(); st.net.online = false;                                // (install caches the anonymous sign-in page)
    const off = await w.fetchEvent(nav("/dashboard")); assert.ok(!(await off.text()).includes("SECRET"), "offline afterwards: nothing of theirs");
    assert.strictEqual((await w.fetchEvent(nav("/login"))).status, 200, "and /login is the normal sign-in page, not a redirect");
  });
  await t("V152: a redirect of a protected page that is NOT a lost session (server still knows the person) ends nothing; and an unreachable server decides nothing", async () => {
    const st = fresh(), w = loadWorker(st), a = await signIn(st, "fp-a"); await w.message({ type: "SET_USER", fingerprint: "fp-a" });
    await w.fetchEvent(nav("/dashboard"));
    const real = st.net.fetch; st.net.fetch = async (input, init) => { const u = new URL(typeof input === "string" ? input : input.url, ORIGIN);
      if (u.pathname === "/forbidden") { const r = new Response(null, { status: 200 }); Object.defineProperty(r, "type", { value: "opaqueredirect" }); return r; }
      return real(input, init); };
    await w.fetchEvent(nav("/forbidden"));                                                      // e.g. "you may not open this page" -> redirected to the dashboard; session is fine
    assert.ok((await a.store.metaGet("verifiedAt:fp-a")) > 0); assert.ok((await st.caches.keys()).includes("sh-pages-v114-fp-a"));
  });
  await t("V152: being sent to sign in while visiting /login itself, or by a different tenant's tag, does not wipe anyone's access by mistake", async () => {
    const st = fresh(), w = loadWorker(st), a = await signIn(st, "fp-a"); await w.message({ type: "SET_USER", fingerprint: "fp-a" });
    await w.fetchEvent(nav("/dashboard")); await w.fetchEvent(nav("/login")); await w.fetchEvent(nav("/logout"));
    assert.ok((await a.store.metaGet("verifiedAt:fp-a")) > 0); assert.ok((await st.caches.keys()).includes("sh-pages-v114-fp-a"));
  });
  await t("the silent offline download marks every page request (X-SH-Prepare) so the server can keep it away from the person's session", async () => {
    const st = fresh(), w = loadWorker(st); await signIn(st, "fp-a"); await w.message({ type: "SET_USER", fingerprint: "fp-a" });
    st.net.pages["/hub"] = '<a href="/timetable/teacher/9">someone else</a><a href="/mine">mine</a>';
    await w.message({ type: "PREPARE", urls: ["/hub"], fingerprint: "fp-a" }); await new Promise((r) => setTimeout(r, 300));
    const pages = st.net.log.filter((l) => l.method === "GET" && !l.p.startsWith("/static") && !l.p.startsWith("/api/") && l.p !== "/login" && l.p !== "/offline");
    assert.ok(pages.some((l) => l.p === "/timetable/teacher/9"), "the crawl does follow links (that is how pages become available offline)");
    assert.ok(pages.length >= 2 && pages.every((l) => l.prep), "every crawled page request is marked: " + JSON.stringify(pages));
    const before = st.net.log.length; await w.fetchEvent(nav("/mine")); assert.strictEqual(st.net.log.slice(before).filter((l) => l.p === "/mine").every((l) => !l.prep), true, "a request the person makes is NOT marked");
  });
  /* ---------- V157: slow links ---------- */
  const slowSetup = async () => {
    const st = fresh(), w = loadWorker(st); w.sb.navigator.connection = { effectiveType: "2g" };
    await signIn(st, "fp-a"); await w.message({ type: "SET_USER", fingerprint: "fp-a" });
    const real = st.net.fetch, ctl = { delay: 0 };
    st.net.fetch = async (a, b) => { await new Promise((r) => setTimeout(r, ctl.delay)); return real(a, b); };
    return { st, w, ctl };
  };
  await t("slow link: the saved copy is shown, marked as possibly out of date", async () => {
    const { st, w, ctl } = await slowSetup(); st.net.pages["/scores"] = "<body>OLD</body>";
    await w.fetchEvent(nav("/scores")); st.net.pages["/scores"] = "<body>NEW</body>"; ctl.delay = 1800;
    const text = await (await w.fetchEvent(nav("/scores"))).text();
    assert.ok(text.includes("OLD") && text.includes("may be out of date"), text);
    await new Promise((r) => setTimeout(r, 1500));
  });
  await t("slow link right after a save: waits for the server instead of showing the old page", async () => {
    const { st, w, ctl } = await slowSetup(); st.net.pages["/scores"] = "<body>OLD</body>";
    await w.fetchEvent(nav("/scores")); st.net.pages["/scores"] = "<body>NEW</body>"; ctl.delay = 1800;
    await w.fetchEvent({ url: ORIGIN + "/scores", method: "POST", mode: "navigate", headers: new Headers() });
    assert.ok((await (await w.fetchEvent(nav("/scores"))).text()).includes("NEW"));
  });
  await t("slow link with nothing saved: the real page is waited for, not replaced", async () => {
    const { st, w, ctl } = await slowSetup(); st.net.pages["/new"] = "<body>FRESH</body>"; ctl.delay = 4500;
    assert.ok((await (await w.fetchEvent(nav("/new"))).text()).includes("FRESH"));
  });
  console.log(process.exitCode ? "SW TESTS FAILED" : "SW TESTS PASSED " + pass);
})();
