// Run: node tests/js/offline_core_v151_test.js
// V151 engine hardening: in-flight edits, change-id reuse, cross-context lease, jitter/Retry-After, captive portal, dedupe, storage, per-person versions.
const assert = require("assert");
const { createCore, memoryStore, makeCrypto } = require("../../static/js/offline/offline-core.js");
let pass = 0;
const t = async (name, fn) => { try { await fn(); pass++; } catch (e) { console.log("FAIL:", name, "\n ", e.stack.split("\n").slice(0, 3).join("\n  ")); process.exitCode = 1; } };

const SUB = globalThis.crypto.subtle, FAST = { iterations: 1000 };
const res = (status, body, hdr = {}) => ({ ok: status >= 200 && status < 300, status, redirected: false, url: "",
  headers: { get: (k) => hdr[k] || hdr[k.toLowerCase()] || null }, clone() { return this; }, json: async () => body, text: async () => JSON.stringify(body) });

/* a scripted school server: applies each change id once, remembers the answer (like sync_changes), can be slowed, dropped or made to lose its reply */
function server() {
  const s = { online: true, authed: true, applied: {}, sent: [], gate: null, loseReplyFor: null, status: null, retryAfter: null, ver: 0, ping: null };
  s.fetch = async (url, init = {}) => {
    if (s.hook && url.startsWith("/api/scores")) s.hook();
    if (!s.online) throw new TypeError("network down");
    if (url === "/api/health") return s.ping ? s.ping() : res(200, { ok: true });
    if (url === "/api/sync/session") return res(200, { authenticated: s.authed, fingerprint: s.fp || "fp-a", username: "aokafor", csrf: "tok", offline_window_days: 7 });
    if (url === "/api/sync/report") return res(200, { ok: true });
    const id = init.headers["X-Change-Id"];
    s.sent.push({ id, body: init.body, base: init.headers["X-Base-Version"] });
    if (s.gate) await s.gate;
    if (s.status) return res(s.status, { ok: false }, s.retryAfter ? { "Retry-After": s.retryAfter } : {});
    if (s.applied[id]) return res(200, s.applied[id], { "X-Sync-Ack": id, "X-Sync-Duplicate": "1" });
    const out = { ok: true, updated_at: "v" + (++s.ver), body: init.body }; s.applied[id] = out;
    if (s.loseReplyFor === id) { s.loseReplyFor = null; throw new TypeError("reply lost"); }
    return res(200, out, { "X-Sync-Ack": id });
  };
  return s;
}
const mk = (sv, store, o = {}) => {
  let clock = o.clock || 1e12, n = 0;
  const crypto = makeCrypto(SUB, store, FAST);
  const core = createCore({ store, crypto, fetch: sv.fetch, now: () => clock, random: o.random, uuid: () => "id-" + (o.tag || "x") + (++n).toString().padStart(6, "0"),
    storageInfo: o.storageInfo, FormData: class { constructor() { this.p = []; } append(k, v) { this.p.push([k, v]); } }, Blob: class { constructor(p, op) { this.parts = p; this.type = op.type; } } });
  core.tick = (ms) => { clock += ms; };
  core.clock = () => clock;
  return { core, crypto };
};
async function device(sv, o = {}) {
  const store = o.store || memoryStore(), { core, crypto } = mk(sv, store, o);
  await core.init();
  if (!o.noEnroll) await crypto.enroll("fp-a", ["aokafor|"], "pw");
  await core.setUser("fp-a");
  return { core, store, crypto };
}
const score = (n, ca1, extra = {}) => Object.assign({ method: "POST", url: "/api/scores/1/1/row", kind: "json", body: { student_id: n, ca1: String(ca1) }, entityKey: "score:" + n, baseVersion: "v0" }, extra);
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

(async () => {
  await t("an edit made WHILE its earlier version is being sent is neither lost nor resurrected", async () => {
    const sv = server(), { core, store } = await device(sv);
    await core.enqueue(score(1, 10));
    let release; sv.gate = new Promise((r) => { release = r; });
    const syncing = core.syncNow({ manual: true });
    await sleep(30);                                                     // the first edit is now in flight
    await core.enqueue(score(1, 14));                                    // the person edits the same score again
    release(); sv.gate = null; await syncing;
    let q = await store.all();
    assert.strictEqual(q.length, 1, "the newer edit must still be waiting");
    assert.strictEqual(JSON.parse(await core.crypto.dec(q[0].payload, "fp-a")).ca1, "14");
    assert.notStrictEqual(q[0].id, "id-x000001", "the newer edit has its own change id");
    assert.strictEqual(q[0].baseVersion, "v1", "it starts from the version the first delivery created");
    await core.syncNow({ manual: true });
    assert.strictEqual((await store.all()).length, 0);
    assert.deepStrictEqual(sv.sent.map((x) => JSON.parse(x.body).ca1), ["10", "14"]);
  });

  await t("an edit after a send whose reply was lost gets a NEW change id (the server may already have applied the old one)", async () => {
    const sv = server(), { core, store } = await device(sv);
    const first = await core.enqueue(score(2, 5));
    sv.loseReplyFor = first.id;
    await core.syncNow({ manual: true });                                // applied on the server, reply lost -> retry later
    let q = await store.all(); assert.strictEqual(q.length, 1); assert.strictEqual(q[0].attempts, 1);
    const second = await core.enqueue(score(2, 9));
    assert.notStrictEqual(second.id, first.id, "must not reuse an id the server may have answered already");
    assert.strictEqual((await store.all()).length, 1, "the old entry was replaced, not duplicated");
    await core.syncNow({ manual: true });
    assert.strictEqual((await store.all()).length, 0);
    const bodies = Object.values(sv.applied).map((a) => JSON.parse(a.body).ca1);
    assert.deepStrictEqual(bodies.sort(), ["5", "9"], "the newer value reached the server too");
  });

  await t("an entry that was never sent is simply replaced and keeps its id and original base version", async () => {
    const sv = server(), { core, store } = await device(sv);
    const a = await core.enqueue(score(3, 1)), b = await core.enqueue(score(3, 2, { baseVersion: "v-other" }));
    assert.strictEqual(b.id, a.id); assert.strictEqual(b.baseVersion, "v0");
    assert.strictEqual((await store.all()).length, 1);
  });

  await t("two contexts (tab + service worker) never send the same change twice at once", async () => {
    const sv = server(), store = memoryStore();
    const A = await device(sv, { store, tag: "a" }), B = await device(sv, { store, tag: "b", noEnroll: true });
    for (let i = 1; i <= 5; i++) await A.core.enqueue(score(i, i));
    let release; sv.gate = new Promise((r) => { release = r; });
    const p1 = A.core.syncNow({ manual: true });
    await sleep(30);
    const rB = await B.core.syncNow({ manual: true });                   // second context while the first is mid-send
    assert.strictEqual(rB.otherContext, true);
    release(); sv.gate = null; await p1;
    assert.strictEqual(sv.sent.length, 5, "each change was sent exactly once");
    assert.strictEqual((await store.all()).length, 0);
  });

  await t("a crashed sender's lease expires, so the queue is never stuck", async () => {
    const sv = server(), store = memoryStore();
    const A = await device(sv, { store, tag: "a" }), B = await device(sv, { store, tag: "b", noEnroll: true });
    await A.core.enqueue(score(1, 1));
    assert.strictEqual(await store.lease("sync", "dead-tab", 90000, A.core.clock()), true);   // a context that then died holding the lease
    assert.strictEqual((await B.core.syncNow({ manual: true })).otherContext, true);
    B.core.tick(91000); A.core.tick(91000);
    await B.core.syncNow({ manual: true });
    assert.strictEqual((await store.all()).length, 0);
  });

  await t("retry delays: jitter only ever shortens the documented back-off, and Retry-After is honoured", async () => {
    for (const [rnd, want] of [[() => 0, 1500], [() => 1, 2000]]) {
      const sv = server(), { core, store } = await device(sv, { random: rnd });
      await core.enqueue(score(1, 1)); sv.status = 503;
      await core.syncNow({ manual: true });
      const e = (await store.all())[0]; assert.strictEqual(e.nextAt - core.clock(), want);
    }
    const sv = server(), { core, store } = await device(sv, { random: () => 1 });
    await core.enqueue(score(1, 1)); sv.status = 429; sv.retryAfter = "120";
    await core.syncNow({ manual: true });
    assert.strictEqual((await store.all())[0].nextAt - core.clock(), 120000);
    sv.retryAfter = "999999"; (await store.all()); await core.retry((await store.all())[0].id);
    assert.ok((await store.all())[0].nextAt - core.clock() <= 15 * 60 * 1000, "Retry-After is capped");
  });

  await t("a captive portal (200 but not our server) is not 'online'", async () => {
    const sv = server(); const { core } = await device(sv);
    sv.ping = () => res(200, { html: "<form>Wi-Fi login</form>" }); assert.strictEqual(await core.checkConnection(), false); assert.strictEqual(core.state().status, "offline");
    sv.ping = () => ({ ok: true, status: 200, headers: { get: () => null }, json: async () => { throw new SyntaxError("not json"); } }); assert.strictEqual(await core.checkConnection(), false);
    sv.ping = null; assert.strictEqual(await core.checkConnection(), true); assert.strictEqual(core.state().status, "online");
  });

  await t("the same submission tapped twice is stored once; a different one is stored too", async () => {
    const sv = server(), { core, store } = await device(sv); let dupes = 0; core.on("duplicate", () => dupes++);
    const form = (n) => ({ method: "POST", url: "/students/add", kind: "form", body: [["first_name", "Ada"], ["n", n]], label: "Add student" });
    const a = await core.enqueue(form("1")), b = await core.enqueue(form("1")), c = await core.enqueue(form("2"));
    assert.strictEqual(a.id, b.id); assert.notStrictEqual(a.id, c.id); assert.strictEqual((await store.all()).length, 2); assert.strictEqual(dupes, 1);
    await core.syncNow({ manual: true }); assert.strictEqual(sv.sent.length, 2);
    await core.enqueue(form("1"));                                      // after it synced, entering it again is a new, legitimate submission
    assert.strictEqual((await store.all()).length, 1);
  });

  await t("storage: refuses politely when the device is almost full; quota errors do not leave a half-saved entry", async () => {
    const sv = server();
    let d = await device(sv, { storageInfo: async () => ({ quota: 100e6, usage: 98e6, free: 2e6, persisted: false }) });
    await assert.rejects(() => d.core.enqueue(score(1, 1)), /almost out of storage/);
    assert.strictEqual((await d.store.all()).length, 0);
    d = await device(sv, { storageInfo: async () => ({ quota: 100e6, usage: 1e6, free: 99e6, persisted: true }) });
    await d.core.enqueue(score(1, 1)); assert.strictEqual((await d.store.all()).length, 1);
    const full = memoryStore(), put = full.put; full.put = async () => { const e = new Error("full"); e.name = "QuotaExceededError"; throw e; };
    d = await device(sv, { store: full });
    await assert.rejects(() => d.core.enqueue(score(1, 1)), /no space left/);
    full.put = put; assert.strictEqual((await full.all()).length, 0);
  });

  await t("requestPersist asks the browser for durable storage", async () => {
    let asked = 0; const sv = server(), store = memoryStore(), { core } = (() => { const x = mk(sv, store); return x; })();
    const c2 = createCore({ store, crypto: makeCrypto(SUB, store, FAST), fetch: sv.fetch, requestPersist: async () => { asked++; return true; } });
    assert.strictEqual(await c2.requestPersist(), true); assert.strictEqual(asked, 1);
  });

  await t("versions are kept per person; the old shared key is still read as a fallback", async () => {
    const sv = server(), { core, store } = await device(sv);
    await core.setVersion("score:1", "va");
    assert.strictEqual(await core.getVersion("score:1"), "va");
    assert.strictEqual(await core.getVersion("score:1", "fp-someone-else"), null, "another person on this device does not inherit it");
    await store.metaSet("ver:score:9", "legacy"); assert.strictEqual(await core.getVersion("score:9"), "legacy");
  });

  await t("entries written by an older version (no rev / dedupe / inflight fields) still sync and are removed", async () => {
    const sv = server(), { core, store, crypto } = await device(sv);
    const payload = await crypto.enc(JSON.stringify({ student_id: 7, ca1: "3" }), "fp-a");
    await store.put({ id: "legacy-00000001", seq: 1, userFp: "fp-a", method: "POST", url: "/api/scores/1/1/row", kind: "json", entityKey: "score:7", baseVersion: "v0",
      capturedAt: new Date().toISOString(), state: "pending", attempts: 0, error: "", nextAt: 0, enc: true, label: "Score entry", kid: "u", payload, files: [] });
    await core.syncNow({ manual: true });
    assert.strictEqual(sv.sent.length, 1); assert.strictEqual((await store.all()).length, 0);
  });

  await t("restart: pending entries (even one left 'in flight' by a crash) are picked up by a brand-new engine on the same store", async () => {
    const sv = server(), store = memoryStore();
    const d1 = await device(sv, { store }); await d1.core.enqueue(score(1, 4)); await d1.core.enqueue(score(2, 6));
    const e = (await store.all())[0]; e.inflight = true; await store.put(e);                      // the browser was killed mid-send
    const d2 = await device(sv, { store, noEnroll: true, tag: "r" });                                // "phone restarted": new engine, same IndexedDB
    assert.strictEqual(d2.core.state().pending, 2);
    await d2.core.syncNow({ manual: true });
    assert.strictEqual((await store.all()).length, 0); assert.strictEqual(sv.sent.length, 2);
  });

  await t("an entry discarded while it is in flight is not brought back when the send fails", async () => {
    const sv = server(), { core, store } = await device(sv);
    const e = await core.enqueue(score(5, 5));
    let release; sv.gate = new Promise((r) => { release = r; }); sv.status = 503;
    const p = core.syncNow({ manual: true }); await sleep(30);
    await core.remove(e.id); release(); sv.gate = null; await p;
    assert.strictEqual((await store.all()).length, 0);
  });

  await t("a network drop mid-sync keeps order and the rest of the queue; the next sync finishes without duplicates", async () => {
    const sv = server(), { core, store } = await device(sv, { random: () => 1 });
    for (let i = 1; i <= 4; i++) await core.enqueue(score(i, i));
    let n = 0; sv.hook = () => { if (++n === 3) sv.online = false; };                     // the link drops as the 3rd change is about to go out
    await core.syncNow({ manual: true });
    assert.strictEqual((await store.all()).length, 2, "changes 3 and 4 are still waiting, in order");
    assert.deepStrictEqual((await store.all()).map((e) => e.entityKey), ["score:3", "score:4"]);
    sv.hook = null; sv.online = true; core.tick(10000);
    await core.syncNow({ manual: true });
    assert.strictEqual((await store.all()).length, 0);
    assert.strictEqual(Object.keys(sv.applied).length, 4, "each change applied exactly once on the server");
  });

  console.log(process.exitCode ? "JS V151 FAILED" : "JS V151 PASSED " + pass);
})();
