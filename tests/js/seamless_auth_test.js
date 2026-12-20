// Run: node tests/js/seamless_auth_test.js
// V152 seamless offline authentication: silent device key, no password stored or carried, access that ends on sign-out / revocation, offline sign-out.
const assert = require("assert");
const { createCore, memoryStore, makeCrypto } = require("../../static/js/offline/offline-core.js");
let pass = 0;
const t = async (name, fn) => { try { await fn(); pass++; } catch (e) { console.log("FAIL:", name, "\n ", e.stack.split("\n").slice(0, 3).join("\n  ")); process.exitCode = 1; } };
const SUB = globalThis.crypto.subtle, FAST = { iterations: 1000 };
const res = (status, body, hdr = {}) => ({ ok: status >= 200 && status < 300, status, headers: { get: (k) => hdr[k] || null }, json: async () => body, text: async () => "" });

function server() {
  const s = { online: true, authed: true, fp: "fp-a", user: "ada", applied: {}, calls: [], logouts: 0 };
  s.fetch = async (url, init = {}) => {
    if (!s.online) throw new TypeError("down");
    s.calls.push(url);
    if (url === "/api/health") return res(200, { ok: true });
    if (url === "/api/sync/session") return res(200, { authenticated: s.authed, fingerprint: s.fp, username: s.user, csrf: "tok", offline_window_days: 7, offline_idle_minutes: 0 });
    if (url === "/api/sync/report") return res(200, { ok: true });
    if (url === "/logout") { s.logouts++; return res(200, {}); }
    const id = init.headers["X-Change-Id"]; s.applied[id] = true; return res(200, { ok: true, updated_at: "v1" }, { "X-Sync-Ack": id });
  };
  return s;
}
/* a store that records EVERYTHING written to it, so tests can prove what never gets stored */
function spyStore() {
  const base = memoryStore(), written = [];
  const wrap = (fn) => async (...a) => { try { written.push(JSON.stringify(a, (k, v) => (v && typeof v === "object" && v.constructor && v.constructor.name === "CryptoKey" ? "[CryptoKey]" : v))); } catch (e) { written.push(String(a)); } return fn(...a); };
  ["put", "metaSet", "userPut", "keyPut"].forEach((n) => { base[n] = wrap(base[n]); });
  base.written = written; return base;
}
function mk(sv, store) {
  let clock = 1e12, n = 0; const crypto = makeCrypto(SUB, store, FAST);
  const core = createCore({ store, crypto, fetch: sv.fetch, now: () => clock, uuid: () => "id-" + (++n).toString().padStart(6, "0"), storageInfo: async () => null });
  core.tick = (ms) => { clock += ms; }; return { core, crypto };
}
const score = (n, v) => ({ method: "POST", url: "/api/scores/1/1/row", kind: "json", body: { student_id: n, ca1: String(v) }, entityKey: "score:" + n, baseVersion: "v0" });

(async () => {
  await t("a session the server confirmed gets an access key made on the device - silently, non-extractable, no password anywhere", async () => {
    const sv = server(), store = spyStore(), { core, crypto } = mk(sv, store); await core.init(); await core.setUser("fp-a");
    const r = await core.ensureDeviceAccess("fp-a", ["ada|"]); assert.deepStrictEqual(r, { ok: true, mode: "device" });
    const key = await store.keyGet("unlocked:fp-a"); assert.ok(key && key.extractable === false, "JavaScript can use the key but can never export it");
    const rec = await store.userGet("user:fp-a"); assert.strictEqual(rec.mode, "device"); assert.ok(!rec.wrapped && !rec.salt, "nothing password-derived exists for a device key");
    assert.strictEqual((await crypto.listUsers()).length, 0, "no password-protected profile is created");
    await core.setUser("fp-a"); await core.enqueue(score(1, 7));
    const q = (await core.queueAll())[0]; assert.ok(!Buffer.from(q.payload, "base64").toString("latin1").includes("student_id"), "the waiting change is stored encrypted");
    sv.fp = "fp-a"; await core.syncNow({ manual: true }); assert.strictEqual((await core.queueAll()).length, 0);
  });

  await t("an already-open key is left alone (no churn, nothing orphaned)", async () => {
    const sv = server(), store = memoryStore(), { core, crypto } = mk(sv, store); await core.init();
    await crypto.enroll("fp-a", ["ada|"], "pw"); const before = await store.keyGet("unlocked:fp-a");
    assert.deepStrictEqual(await core.ensureDeviceAccess("fp-a", ["ada|"]), { ok: true, mode: "existing" }); assert.strictEqual(await store.keyGet("unlocked:fp-a"), before);
  });

  await t("an older password-protected key that is LOCKED with nothing waiting is replaced silently; with changes waiting it is never replaced", async () => {
    const sv = server(), store = memoryStore(), { core, crypto } = mk(sv, store); await core.init();
    await crypto.enroll("fp-a", ["ada|"], "pw"); await core.setUser("fp-a"); await core.enqueue(score(1, 9)); await crypto.lock("fp-a");
    assert.deepStrictEqual(await core.ensureDeviceAccess("fp-a", ["ada|"]), { ok: false, reason: "locked-pending" });
    assert.ok(await crypto.hasWrapped("fp-a"), "the old key record is untouched, so the password can still open the waiting change");
    assert.strictEqual(await crypto.unlock("fp-a", "pw"), true); sv.fp = "fp-a"; await core.syncNow({ manual: true }); assert.strictEqual((await core.queueAll()).length, 0);
    await crypto.lock("fp-a");
    assert.deepStrictEqual(await core.ensureDeviceAccess("fp-a", ["ada|"]), { ok: true, mode: "device" });
  });

  await t("without WebCrypto (plain http) nothing is pretended: the caller is told, and carries on as before", async () => {
    const sv = server(), store = memoryStore(), core = createCore({ store, crypto: makeCrypto(null, store), fetch: sv.fetch }); await core.init();
    assert.deepStrictEqual(await core.ensureDeviceAccess("fp-a", []), { ok: false, reason: "no-crypto" });
  });

  await t("sign-in hand-off: the typed password is NEVER stored; the server-confirmed person adopts the prepared key; a later offline password check still works", async () => {
    const PW = "S3cret-Passw0rd!", sv = server(), store = spyStore(), { core, crypto } = mk(sv, store); await core.init();
    assert.strictEqual(await core.prepareEnrollment("Ada", "", PW), true);
    assert.ok(await store.userGet("handoff") && await store.keyGet("handoff"));
    assert.strictEqual(await core.adoptEnrollment("fp-a", ["ada|"]), true);
    assert.ok(!(await store.userGet("handoff")) && !(await store.keyGet("handoff")), "single use");
    assert.ok(await crypto.isUnlocked("fp-a"));
    assert.ok(!store.written.some((w) => w.includes(PW)), "the password never reached any storage call");
    assert.strictEqual(await crypto.listUsers().then((u) => u.length), 1, "password-protected profile exists (shared-device switching keeps working)");
    await crypto.lock("fp-a"); await core.sessionInfo();                                  // verifiedAt stamped by the server's answer
    assert.strictEqual((await core.offlineLogin("ada", "", PW)).ok, true); assert.strictEqual((await core.offlineLogin("ada", "", "wrong")).ok, false);
  });

  await t("hand-off safety: expired bundle is ignored; a person who is already open keeps their key; waiting changes are never replaced", async () => {
    const sv = server(), store = memoryStore(), { core, crypto } = mk(sv, store); await core.init();
    await core.prepareEnrollment("ada", "", "pw"); const h = await store.userGet("handoff"); h.t = Date.now() - 3 * 60000; await store.userPut("handoff", h);
    assert.strictEqual(await core.adoptEnrollment("fp-a", ["ada|"]), false); assert.ok(!(await crypto.isUnlocked("fp-a")));
    await crypto.enroll("fp-b", ["ben|"], "pw-b"); const k = await store.keyGet("unlocked:fp-b");
    await core.prepareEnrollment("ben", "", "other-typed"); assert.strictEqual(await core.adoptEnrollment("fp-b", ["ben|"]), true); assert.strictEqual(await store.keyGet("unlocked:fp-b"), k);
    await core.setUser("fp-b"); await core.enqueue(score(1, 1)); await crypto.lock("fp-b");
    await core.prepareEnrollment("ben", "", "changed-pw"); assert.strictEqual(await core.adoptEnrollment("fp-b", ["ben|"]), false, "locked key + waiting change: no replacement");
    assert.strictEqual(await crypto.unlock("fp-b", "pw-b"), true);
  });

  await t("a person who signs in again with the SAME password just has their key re-opened (nothing parked)", async () => {
    const sv = server(), store = memoryStore(), { core, crypto } = mk(sv, store); await core.init();
    await crypto.enroll("fp-a", ["ada|"], "pw"); await crypto.lock("fp-a");
    assert.strictEqual(await core.prepareEnrollment("Ada", "", "pw"), true); assert.ok(await crypto.isUnlocked("fp-a")); assert.ok(!(await store.userGet("handoff")));
  });

  await t("offline access window: valid while the server confirmation is recent, expires after the window, returns when the server confirms again", async () => {
    const sv = server(), store = memoryStore(), { core } = mk(sv, store); await core.init(); await core.sessionInfo();
    assert.strictEqual(await core.offlineAllowed("fp-a"), true); core.tick(6 * 86400000); assert.strictEqual(await core.offlineAllowed("fp-a"), true);
    core.tick(2 * 86400000); assert.strictEqual(await core.offlineAllowed("fp-a"), false);
    await core.sessionInfo(); assert.strictEqual(await core.offlineAllowed("fp-a"), true);
    sv.authed = false; sv.fp = "fp-x"; await core.sessionInfo(); assert.strictEqual(await core.offlineAllowed("fp-x"), false, "an unauthenticated answer never grants access");
  });

  await t("ending access (sign-out / revoked): device key + record + access removed when nothing is waiting", async () => {
    const sv = server(), store = memoryStore(), { core, crypto } = mk(sv, store); await core.init(); await core.sessionInfo(); await core.setUser("fp-a"); await core.ensureDeviceAccess("fp-a", ["ada|"]);
    assert.deepStrictEqual(await core.forgetAccess("fp-a"), { kept: false, purged: true });
    assert.strictEqual(await crypto.isUnlocked("fp-a"), false); assert.ok(!(await store.userGet("user:fp-a"))); assert.strictEqual(await core.offlineAllowed("fp-a"), false);
  });

  await t("ending access with changes waiting: access is gone, the changes are NOT thrown away, and they are delivered after the person signs in again", async () => {
    const sv = server(), store = memoryStore(), { core, crypto } = mk(sv, store); await core.init(); await core.sessionInfo(); await core.setUser("fp-a"); await core.ensureDeviceAccess("fp-a", ["ada|"]);
    await core.enqueue(score(1, 5)); await core.enqueue(score(2, 6));
    assert.deepStrictEqual(await core.forgetAccess("fp-a"), { kept: true, purged: false });
    assert.strictEqual(await core.offlineAllowed("fp-a"), false, "no offline access");
    assert.strictEqual((await core.queueAll()).length, 2, "nothing lost");
    sv.authed = false; await core.syncNow({ manual: true }); assert.strictEqual(core.state().needsLogin, true); assert.ok(/sign in again/i.test(core.state().error));
    sv.authed = true; await core.sessionInfo(); await core.syncNow({ manual: true });                       // the person signed in again (same fingerprint -> same key)
    assert.strictEqual((await core.queueAll()).length, 0); assert.strictEqual(Object.keys(sv.applied).length, 2);
  });

  await t("ending access of a password-protected profile locks it as before (the password is needed to reopen it offline)", async () => {
    const sv = server(), store = memoryStore(), { core, crypto } = mk(sv, store); await core.init(); await core.sessionInfo(); await crypto.enroll("fp-a", ["ada|"], "pw");
    assert.deepStrictEqual(await core.forgetAccess("fp-a"), { kept: true, purged: false }); assert.strictEqual(await crypto.isUnlocked("fp-a"), false); assert.ok(await crypto.hasWrapped("fp-a"));
    assert.strictEqual(await core.offlineAllowed("fp-a"), true, "sign-out only locks it: the password still reopens it on a shared device");
    assert.strictEqual((await core.offlineLogin("ada", "", "pw")).ok, true);
  });
  await t("a REVOKED person loses even the password route: the server said they are no longer allowed", async () => {
    const sv = server(), store = memoryStore(), { core, crypto } = mk(sv, store); await core.init(); await core.sessionInfo(); await crypto.enroll("fp-a", ["ada|"], "pw"); await crypto.lock("fp-a");
    await core.forgetAccess("fp-a", { revoked: true });
    const r = await core.offlineLogin("ada", "", "pw"); assert.strictEqual(r.ok, false); assert.ok(/expired/i.test(r.error));
  });
  await t("a redirect to the sign-in page (instead of JSON) is read as 'session ended', never as an error to ignore", async () => {
    const sv = server(), store = memoryStore(), { core } = mk(sv, store); await core.init();
    const real = sv.fetch; sv.fetch = async (url, init) => url === "/api/sync/session" ? { ok: true, status: 200, redirected: true, url: "http://x/login", headers: { get: () => null }, json: async () => { throw new SyntaxError("html"); } } : real(url, init);
    const c2 = createCore({ store, crypto: makeCrypto(SUB, store, FAST), fetch: sv.fetch }); await c2.init();
    const j = await c2.sessionInfo(); assert.strictEqual(j.authenticated, false); assert.strictEqual(j.ended, true);
  });

  await t("another person's access is untouched when one person's ends (tenant isolation on a shared device)", async () => {
    const sv = server(), store = memoryStore(), { core, crypto } = mk(sv, store); await core.init(); await core.sessionInfo();
    sv.fp = "fp-b"; await core.sessionInfo(); await core.ensureDeviceAccess("fp-a", []); await core.ensureDeviceAccess("fp-b", []);
    await core.forgetAccess("fp-a"); assert.strictEqual(await core.offlineAllowed("fp-b"), true); assert.strictEqual(await crypto.isUnlocked("fp-b"), true); assert.strictEqual(await crypto.isUnlocked("fp-a"), false);
  });

  await t("a sign-out made OFFLINE is remembered and finished on the server as soon as it is reachable - exactly once", async () => {
    const sv = server(), store = memoryStore(), { core } = mk(sv, store); await core.init();
    await core.metaSet("signoutPending", 1); sv.online = false;
    assert.strictEqual(await core.flushSignout(), false); assert.strictEqual(sv.logouts, 0); assert.strictEqual(await core.metaGet("signoutPending"), 1, "still pending");
    sv.online = true; assert.strictEqual(await core.flushSignout(), true); assert.strictEqual(sv.logouts, 1);
    assert.strictEqual(await core.flushSignout(), false); assert.strictEqual(sv.logouts, 1, "not repeated");
  });

  await t("the optional idle policy is carried from the server (default off)", async () => {
    const sv = server(), store = memoryStore(), { core } = mk(sv, store); await core.init(); await core.sessionInfo(); assert.strictEqual(await core.metaGet("idleMinutes"), 0);
  });

  console.log(process.exitCode ? "SEAMLESS AUTH TESTS FAILED" : "SEAMLESS AUTH TESTS PASSED " + pass);
})();
