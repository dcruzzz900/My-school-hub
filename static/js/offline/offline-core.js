/* My School Hub - offline core (V113).
   Environment-independent engine: a queue of pending changes, optional AES-GCM encryption, server reachability detection,
   and a sync engine that replays the queue against the real Flask routes. The browser wiring is at the bottom (SHOffline.boot);
   tests inject an in-memory store and a fake fetch (tests/js/offline_core_test.js).

   Safety rules the engine enforces:
   - a replay only counts as done when the server acknowledges THAT change id (X-Sync-Ack); a redirect to a login or error page is not success;
   - changes belong to the user who made them and are only replayed while that same user is signed in;
   - network errors / 5xx / 429 are retried with back-off; 4xx rule failures are shown as Failed (with the server's message) and never silently dropped;
   - an edit of a record that is still queued replaces the earlier queued edit but keeps the ORIGINAL base version, so conflict detection stays correct.
   V151 additions:
   - a queued entry carries a revision (rev); a send never deletes or rewrites an entry that was changed while it was in flight, and an edit made after an
     attempt (the server may already have applied it) gets a NEW change id, so it can never be mistaken for the old one;
   - one sync at a time across every tab and the service worker (a lease kept in IndexedDB), so the same change is never sent twice at once;
   - retry delays get jitter and honour the server's Retry-After; the connection check needs the server's own answer (a captive portal is not "online");
   - identical waiting submissions are stored once; storage space is checked before saving; versions are kept per person. */
(function (root) {
  "use strict";

  var MAX_AUTO_ATTEMPTS = 8, MAX_FILE_BYTES = 5 * 1024 * 1024, PING_TIMEOUT = 5000, SEND_TIMEOUT = 90000, MAX_TIMEOUTS = 4;
  var BATCH = { weak: 3, moderate: 10, good: 40, unknown: 10 };
  var LEASE_TTL = 90000, MIN_FREE_BYTES = 5 * 1024 * 1024, MAX_RETRY_AFTER = 15 * 60 * 1000;   // V151
  var BACKOFF = [2000, 5000, 15000, 30000, 60000, 120000, 300000, 600000];
  var NEVER_QUEUE = /^\/(login|logout|account\/|platform|billing|ai\/|register|recover|activate|api\/(?!scores\/)|student\/logout|parent\/logout)/;
  var JSON_WRITE = /^\/api\/scores\//;

  function uuid(env) {
    if (env.uuid) return env.uuid();
    var c = root.crypto; if (c && c.randomUUID) return c.randomUUID();
    var b = new Uint8Array(16); (c || {}).getRandomValues ? c.getRandomValues(b) : b.forEach(function (_, i) { b[i] = Math.random() * 256; });
    return Array.prototype.map.call(b, function (x) { return ("0" + x.toString(16)).slice(-2); }).join("");
  }
  function b64(buf) { var s = "", u = new Uint8Array(buf); for (var i = 0; i < u.length; i++) s += String.fromCharCode(u[i]); return btoa(s); }
  function unb64(str) { var s = atob(str), u = new Uint8Array(s.length); for (var i = 0; i < s.length; i++) u[i] = s.charCodeAt(i); return u; }

  /* ---------- per-user encryption ----------
     Every person who signs in on a device gets their OWN random data key (AES-GCM). That key is stored only "wrapped" by a key
     derived from the person's password (PBKDF2). Nothing of theirs can be read until they sign in with their password:
       - sign in (online or offline)  -> the wrapped key is opened and kept as a NON-extractable key while they are signed in
       - sign out / idle lock         -> that key is deleted again; the wrapped copy and the encrypted data stay
     The same mechanism checks the password for offline sign-in (a wrong password cannot open the wrapped key).
     Where WebCrypto is missing (plain http on a LAN) nothing can be encrypted, so offline sign-in is refused. */
  function makeCrypto(subtle, store, opts) {
    opts = opts || {};
    var ITER = opts.iterations || 250000;
    if (!subtle) return { enabled: false, enc: async function (t) { return t; }, dec: async function (t) { return t; }, encBuf: async function (b) { return b; }, decBuf: async function (b) { return b; },
      enroll: async function () { return false; }, unlock: async function () { return false; }, lock: async function () {}, isUnlocked: async function () { return false; },
      findUser: async function () { return null; }, addAliases: async function () {}, removeUser: async function () {}, listUsers: async function () { return []; },
      deviceEnroll: async function () { return false; }, hasWrapped: async function () { return false; },
      prepareHandoff: async function () { return false; }, adoptHandoff: async function () { return false; }, discardHandoff: async function () {} };
    var rnd = function (n) { return (root.crypto || globalThis.crypto).getRandomValues(new Uint8Array(n)); };
    async function keyFor(fp, legacy) {
      var k = await store.keyGet(legacy ? "device" : "unlocked:" + fp);
      if (!k) throw new Error(legacy ? "Older offline data cannot be opened on this device." : "This device is locked. Enter your password to continue.");
      return k;
    }
    async function encBuf(buf, fp) {
      var iv = rnd(12), ct = new Uint8Array(await subtle.encrypt({ name: "AES-GCM", iv: iv }, await keyFor(fp), buf));
      var out = new Uint8Array(12 + ct.length); out.set(iv, 0); out.set(ct, 12); return out.buffer;
    }
    async function decBuf(buf, fp, legacy) {
      var u = new Uint8Array(buf);
      return subtle.decrypt({ name: "AES-GCM", iv: u.slice(0, 12) }, await keyFor(fp, legacy), u.slice(12));
    }
    async function kek(password, salt, iter) {
      var base = await subtle.importKey("raw", new TextEncoder().encode(password), "PBKDF2", false, ["deriveKey"]);
      return subtle.deriveKey({ name: "PBKDF2", salt: salt, iterations: iter, hash: "SHA-256" }, base, { name: "AES-GCM", length: 256 }, false, ["wrapKey", "unwrapKey"]);
    }
    async function unlock(fp, password) {
      var rec = await store.userGet("user:" + fp); if (!rec) return false;
      try {
        var key = await subtle.unwrapKey("raw", unb64(rec.wrapped), await kek(password, unb64(rec.salt), rec.iter), { name: "AES-GCM", iv: unb64(rec.iv) },
          { name: "AES-GCM" }, false, ["encrypt", "decrypt"]);
        await store.keyPut("unlocked:" + fp, key); return true;
      } catch (e) { return false; }
    }
    async function enroll(fp, aliases, password) {
      var salt = rnd(16), iv = rnd(12), dek = await subtle.generateKey({ name: "AES-GCM", length: 256 }, true, ["encrypt", "decrypt"]);
      var wrapped = await subtle.wrapKey("raw", dek, await kek(password, salt, ITER), { name: "AES-GCM", iv: iv });
      await store.userPut("user:" + fp, { fp: fp, salt: b64(salt), iter: ITER, iv: b64(iv), wrapped: b64(wrapped), aliases: aliases.slice(), created: Date.now() });
      for (var i = 0; i < aliases.length; i++) await store.userPut("alias:" + aliases[i], fp);
      return unlock(fp, password);
    }
    /* V152: a person whose session is already verified by the server (signed in online) gets a key made on this device itself: non-extractable
       (JavaScript can use it but never read or export it), stored only in this browser's IndexedDB, nothing derived from or stored of a password.
       Used when no password is at hand (session restored from the remembered session cookie), so nobody is ever asked for one. */
    async function deviceEnroll(fp, aliases) {
      var key = await subtle.generateKey({ name: "AES-GCM", length: 256 }, false, ["encrypt", "decrypt"]);
      await store.userPut("user:" + fp, { fp: fp, aliases: (aliases || []).slice(), created: Date.now(), mode: "device" });
      await store.keyPut("unlocked:" + fp, key); return true;
    }
    async function hasWrapped(fp) { var r = await store.userGet("user:" + fp); return !!(r && r.wrapped); }
    /* V152: NO PASSWORD is carried from the sign-in page to the next page. At the moment of sign-in the page derives everything it will need
       (a fresh key wrapped with the password, and a non-extractable copy of that key) and parks that bundle in IndexedDB; the password itself is
       never written anywhere. After the SERVER confirms the session the bundle is adopted for the confirmed person (single use, expires in 2 min). */
    async function prepareHandoff(password, alias) {
      var salt = rnd(16), iv = rnd(12), dek = await subtle.generateKey({ name: "AES-GCM", length: 256 }, true, ["encrypt", "decrypt"]);
      var raw = await subtle.exportKey("raw", dek), wrapped = await subtle.wrapKey("raw", dek, await kek(password, salt, ITER), { name: "AES-GCM", iv: iv });
      var key = await subtle.importKey("raw", raw, { name: "AES-GCM" }, false, ["encrypt", "decrypt"]);
      await store.userPut("handoff", { alias: alias, salt: b64(salt), iter: ITER, iv: b64(iv), wrapped: b64(wrapped), t: Date.now() });
      await store.keyPut("handoff", key); return true;
    }
    async function discardHandoff() { await store.userDel("handoff"); await store.keyDel("handoff"); }
    async function adoptHandoff(fp, aliases) {
      var rec = await store.userGet("handoff"), key = await store.keyGet("handoff");
      await discardHandoff();
      if (!rec || !key || Date.now() - rec.t > 120000) return false;
      await store.userPut("user:" + fp, { fp: fp, salt: rec.salt, iter: rec.iter, iv: rec.iv, wrapped: rec.wrapped, aliases: (aliases || []).slice(), created: Date.now() });
      for (var i = 0; i < (aliases || []).length; i++) await store.userPut("alias:" + aliases[i], fp);
      await store.keyPut("unlocked:" + fp, key); return true;
    }
    return {
      enabled: true, encBuf: encBuf, decBuf: decBuf, enroll: enroll, unlock: unlock, deviceEnroll: deviceEnroll, hasWrapped: hasWrapped, prepareHandoff: prepareHandoff, adoptHandoff: adoptHandoff, discardHandoff: discardHandoff,
      enc: async function (t, fp) { return b64(await encBuf(new TextEncoder().encode(t), fp)); },
      dec: async function (t, fp, legacy) { return new TextDecoder().decode(await decBuf(unb64(t), fp, legacy)); },
      lock: async function (fp) { await store.keyDel("unlocked:" + fp); },
      isUnlocked: async function (fp) { return !!(fp && await store.keyGet("unlocked:" + fp)); },
      findUser: async function (alias) { var f = await store.userGet("alias:" + alias); return f || null; },
      addAliases: async function (fp, aliases) {
        var rec = await store.userGet("user:" + fp); if (!rec) return;
        for (var i = 0; i < aliases.length; i++) { if (rec.aliases.indexOf(aliases[i]) < 0) rec.aliases.push(aliases[i]); await store.userPut("alias:" + aliases[i], fp); }
        await store.userPut("user:" + fp, rec);
      },
      removeUser: async function (fp) {
        var rec = await store.userGet("user:" + fp);
        if (rec) for (var i = 0; i < rec.aliases.length; i++) await store.userDel("alias:" + rec.aliases[i]);
        await store.userDel("user:" + fp); await store.keyDel("unlocked:" + fp);
      },
      listUsers: async function () { return (await store.userAll()).filter(function (r) { return r && r.fp && r.wrapped; }).map(function (r) { return { fp: r.fp, aliases: r.aliases, created: r.created }; }); }
    };
  }

  /* ---------- in-memory store (tests, and the fallback when IndexedDB is unavailable) ---------- */
  function memoryStore() {
    var q = {}, meta = {}, keys = {}, users = {}, leases = {};
    return {
      lease: async function (name, owner, ttl, nowMs) { var l = leases[name]; if (l && l.owner !== owner && l.until > nowMs) return false; leases[name] = { owner: owner, until: nowMs + ttl }; return true; },
      release: async function (name, owner) { if (leases[name] && leases[name].owner === owner) delete leases[name]; },
      all: async function () { return Object.keys(q).map(function (k) { return q[k]; }).sort(function (a, b) { return a.seq - b.seq; }); },
      put: async function (e) { q[e.id] = JSON.parse(JSON.stringify(e, function (k, v) { return v instanceof ArrayBuffer ? { __ab: b64(v) } : v; }), function (k, v) { return v && v.__ab ? unb64(v.__ab).buffer : v; }); },
      del: async function (id) { delete q[id]; },
      metaGet: async function (k) { return meta[k]; }, metaSet: async function (k, v) { meta[k] = v; },
      keyGet: async function (id) { return keys[id]; }, keyPut: async function (id, k) { keys[id] = k; }, keyDel: async function (id) { delete keys[id]; },
      userGet: async function (id) { return users[id] ? JSON.parse(JSON.stringify(users[id])) : (id.indexOf("alias:") === 0 ? undefined : undefined); },
      userPut: async function (id, v) { users[id] = JSON.parse(JSON.stringify(v)); }, userDel: async function (id) { delete users[id]; },
      userAll: async function () { return Object.keys(users).filter(function (k) { return k.indexOf("user:") === 0; }).map(function (k) { return JSON.parse(JSON.stringify(users[k])); }); }
    };
  }

  /* ---------- IndexedDB store (v2 adds the per-user records; v1 data is kept) ---------- */
  function idbStore(idb) {
    var dbP = new Promise(function (res, rej) {
      var r = idb.open("sh-offline-v1", 2);
      r.onupgradeneeded = function () {
        var d = r.result;
        if (!d.objectStoreNames.contains("queue")) d.createObjectStore("queue", { keyPath: "id" });
        ["meta", "keys", "users"].forEach(function (n) { if (!d.objectStoreNames.contains(n)) d.createObjectStore(n); });
      };
      r.onsuccess = function () { r.result.onversionchange = function () { r.result.close(); }; res(r.result); }; r.onerror = function () { rej(r.error); };
    });
    function tx(store, mode, fn) {
      return dbP.then(function (db) { return new Promise(function (res, rej) {
        var t = db.transaction(store, mode), s = t.objectStore(store), out = fn(s);
        t.oncomplete = function () { res(out && out.result !== undefined ? out.result : undefined); }; t.onerror = t.onabort = function () { rej(t.error); };
      }); });
    }
    return {
      /* V151: a lease is read-compared-written in ONE readwrite transaction, which IndexedDB serialises across every tab and the
         service worker, so two contexts can never both believe they own the sync. */
      lease: function (name, owner, ttl, nowMs) {
        return dbP.then(function (db) { return new Promise(function (res, rej) {
          var t = db.transaction("meta", "readwrite"), s = t.objectStore("meta"), got = false, g = s.get("lease:" + name);
          g.onsuccess = function () {
            var l = g.result;
            if (l && l.owner !== owner && l.until > nowMs) { got = false; return; }
            s.put({ owner: owner, until: nowMs + ttl }, "lease:" + name); got = true;
          };
          t.oncomplete = function () { res(got); }; t.onerror = t.onabort = function () { rej(t.error); };
        }); });
      },
      release: function (name, owner) {
        return dbP.then(function (db) { return new Promise(function (res, rej) {
          var t = db.transaction("meta", "readwrite"), s = t.objectStore("meta"), g = s.get("lease:" + name);
          g.onsuccess = function () { if (g.result && g.result.owner === owner) s.delete("lease:" + name); };
          t.oncomplete = function () { res(); }; t.onerror = t.onabort = function () { rej(t.error); };
        }); });
      },
      all: function () { return tx("queue", "readonly", function (s) { return s.getAll(); }).then(function (a) { return (a || []).sort(function (x, y) { return x.seq - y.seq; }); }); },
      put: function (e) { return tx("queue", "readwrite", function (s) { s.put(e); }); },
      del: function (id) { return tx("queue", "readwrite", function (s) { s.delete(id); }); },
      metaGet: function (k) { return tx("meta", "readonly", function (s) { return s.get(k); }); },
      metaSet: function (k, v) { return tx("meta", "readwrite", function (s) { s.put(v, k); }); },
      keyGet: function (id) { return tx("keys", "readonly", function (s) { return s.get(id); }); },
      keyPut: function (id, k) { return tx("keys", "readwrite", function (s) { s.put(k, id); }); },
      keyDel: function (id) { return tx("keys", "readwrite", function (s) { s.delete(id); }); },
      userGet: function (id) { return tx("users", "readonly", function (s) { return s.get(id); }); },
      userPut: function (id, v) { return tx("users", "readwrite", function (s) { s.put(v, id); }); },
      userDel: function (id) { return tx("users", "readwrite", function (s) { s.delete(id); }); },
      userAll: function () { return tx("users", "readonly", function (s) { return s.getAll(); }); }
    };
  }

  /* ---------- the engine ---------- */
  function createCore(env) {
    var store = env.store, crypto = env.crypto, fetchFn = env.fetch, now = env.now || function () { return Date.now(); };
    var listeners = {}, running = false, seqCounter = 0, timer = null;
    var owner = "ctx-" + uuid(env).slice(0, 12), random = env.random || Math.random, navi = env.navigator || (root && root.navigator) || null;
    var S = { status: "online", online: true, pending: 0, failed: 0, conflicts: 0, synced: 0, lastSync: null, progress: { done: 0, total: 0 }, error: "", fingerprint: "", deviceId: "", encrypted: !!crypto.enabled };

    function on(ev, fn) { (listeners[ev] = listeners[ev] || []).push(fn); }
    function emit(ev, data) { (listeners[ev] || []).forEach(function (f) { try { f(data); } catch (e) {} }); }
    function setStatus(st, extra) { S.status = st; if (extra) Object.keys(extra).forEach(function (k) { S[k] = extra[k]; }); emit("status", snapshot()); }
    function snapshot() { return JSON.parse(JSON.stringify(S)); }

    async function refreshCounts() {
      var all = await store.all(), mine = all.filter(function (e) { return !S.fingerprint || e.userFp === S.fingerprint; });
      S.pending = mine.filter(function (e) { return e.state === "pending"; }).length;
      S.failed = mine.filter(function (e) { return e.state === "failed"; }).length;
      S.conflicts = mine.filter(function (e) { return e.state === "conflict"; }).length;
      S.otherUsers = all.length - mine.length;
      return all;
    }

    async function init() {
      S.deviceId = (await store.metaGet("deviceId")) || (function () { var d = "dev-" + uuid(env).slice(0, 12); store.metaSet("deviceId", d); return d; })();
      S.lastSync = (await store.metaGet("lastSync")) || null;
      S.fingerprint = (await store.metaGet("fingerprint")) || "";
      await refreshCounts();
      return snapshot();
    }

    /* the person using this page right now (the page tells us; each user has their own queue, cache and key) */
    async function setUser(fp) {
      S.fingerprint = fp || ""; await store.metaSet("fingerprint", S.fingerprint); await refreshCounts();
      return snapshot();
    }

    /* connection class: the browser's own hint where it exists, else the measured health-check time; conservative when unknown */
    var rtt = 0, timeouts = 0, inflight = null;
    function netProfile() {
      var c = (env.navigator && env.navigator.connection) || {}, t = c.effectiveType || "";
      if (c.saveData || /2g/.test(t) || rtt > 2000) return "weak";
      if (t === "3g" || rtt > 700) return "moderate";
      return t === "4g" ? "good" : "unknown";
    }
    /* reachability of OUR server. Returns "ok", "db" (server up, database not), "slow" (no answer in time), "server" (5xx) or "down". */
    async function probe() {
      var ctl = env.AbortController ? new env.AbortController() : null, late = false, began = now();
      var t = ctl ? setTimeout(function () { late = true; ctl.abort(); }, PING_TIMEOUT) : null;
      try {
        var r = await fetchFn("/api/health", { cache: "no-store", credentials: "omit", signal: ctl ? ctl.signal : undefined });
        if (!(r && r.ok)) return r && r.status >= 500 ? "server" : "down";
        var j = await r.json(); rtt = now() - began;
        if (!j || j.ok !== true) return "down";                  // a captive portal answering 200 is not "online"
        return j.database === "error" ? "db" : "ok";
      } catch (e) { if (late) { rtt = PING_TIMEOUT; return "slow"; } return "down"; } finally { if (t) clearTimeout(t); }
    }
    async function ping() { var k = await probe(); return k === "ok" || k === "db"; }

    function checkConnection() {
      if (inflight) return inflight;                              // never two checks at once
      inflight = (async function () {
        var k = await probe(), deviceOff = env.navigator && env.navigator.onLine === false;
        timeouts = k === "slow" ? timeouts + 1 : 0;
        /* slow is not disconnected: stay online until several checks in a row get no answer at all */
        S.online = !deviceOff && (k === "ok" || k === "db" || (k === "slow" && timeouts < MAX_TIMEOUTS));
        S.dbOk = k !== "db";
        S.quality = !deviceOff && (k === "db" || k === "server" || (k === "slow" && S.online)) ? "limited" : (S.online ? "online" : "offline");
        S.network = netProfile();
        if (!S.online) setStatus("offline", { error: "" });
        else setStatus(S.status === "offline" ? "online" : S.status);
        return S.online;
      })().finally(function () { inflight = null; });
      return inflight;
    }

    async function sessionInfo() {
      var r = await fetchFn("/api/sync/session", { cache: "no-store", credentials: "same-origin" });
      if (!r.ok) throw new Error("session " + r.status);
      var j;
      try { j = await r.json(); }
      catch (e) {
        /* the server answered with its sign-in page instead of JSON: the session is gone (never "unknown") */
        if (r.redirected || /\/login/.test(r.url || "")) j = { authenticated: false, ended: true, fingerprint: "", username: "", csrf: "" };
        else throw e;
      }
      if (j.authenticated) {
        S.fingerprint = j.fingerprint; await store.metaSet("fingerprint", j.fingerprint);
        await store.metaSet("verifiedAt:" + j.fingerprint, now()); await store.metaSet("windowDays", j.offline_window_days || 7);
        await store.metaSet("idleMinutes", j.offline_idle_minutes || 0);
      }
      return j;
    }

    /* offline access is only allowed for a limited time after that person's last online verification */
    async function offlineAllowed(fp) {
      fp = fp || S.fingerprint;
      var v = await store.metaGet("verifiedAt:" + fp), d = (await store.metaGet("windowDays")) || 7;
      if (!v) return false;
      return now() - v <= d * 86400000;
    }

    /* ---------- offline sign-in (password checked locally against the key wrapped on first online sign-in) ---------- */
    function aliasOf(identifier, school) { return String(identifier || "").trim().toLowerCase() + "|" + String(school || "").trim().toLowerCase(); }
    function waitText(ms) { var m = Math.ceil(ms / 60000); return m <= 1 ? "a minute" : m + " minutes"; }
    async function offlineLogin(identifier, school, password) {
      if (!crypto.enabled) return { ok: false, error: "Offline sign-in needs HTTPS or localhost on this device." };
      var alias = aliasOf(identifier, school), fail = (await store.metaGet("fail:" + alias)) || { n: 0, until: 0 };
      if (fail.until > now()) return { ok: false, error: "Too many attempts. Try again in " + waitText(fail.until - now()) + "." };
      var generic = { ok: false, error: "Wrong username or password, or this person has not signed in on this device while online yet." };
      var fp = await crypto.findUser(alias), ok = false;
      if (fp) ok = await crypto.unlock(fp, password);
      if (!ok) {
        fail.n += 1; if (fail.n >= 5) fail.until = now() + Math.min(900000, 30000 * Math.pow(2, fail.n - 5));
        await store.metaSet("fail:" + alias, fail); return generic;
      }
      if (!(await offlineAllowed(fp))) { await crypto.lock(fp); return { ok: false, error: "Offline access has expired for this account. Connect to the internet and sign in." }; }
      await store.metaSet("fail:" + alias, { n: 0, until: 0 });
      await setUser(fp); await store.metaSet("lastActive", now());
      return { ok: true, fingerprint: fp };
    }

    /* A person who signed in OFFLINE has no server session yet. With their password we sign them in to the server in the background
       (the normal /login form), so their waiting changes can be sent. */
    async function serverLogin(identifier, school, password) {
      var j0 = await (await fetchFn("/api/sync/session", { cache: "no-store", credentials: "same-origin" })).json();
      var fd = new env.FormData(); fd.append("csrf_token", j0.csrf); fd.append("username", identifier); fd.append("password", password); if (school) fd.append("school_code", school);
      try { await fetchFn("/login", { method: "POST", body: fd, credentials: "same-origin" }); } catch (e) { return false; }
      var j = await (await fetchFn("/api/sync/session", { cache: "no-store", credentials: "same-origin" })).json();
      return !!(j.authenticated && j.fingerprint === S.fingerprint);
    }

    /* enroll (first online sign-in on this device) or re-open (later online sign-ins) the person's encrypted storage */
    /* Seamless access (V152): called once the SERVER has confirmed this person's session. Makes sure their offline key is open without
       asking for anything. The only case that cannot be done silently: an older password-protected key is locked AND changes made with it are
       still waiting (they can only be opened with that password) - the caller then falls back to the old one-time password prompt. */
    async function ensureDeviceAccess(fp, aliases) {
      if (!crypto.enabled) return { ok: false, reason: "no-crypto" };
      if (await crypto.isUnlocked(fp)) return { ok: true, mode: "existing" };
      if (await crypto.hasWrapped(fp)) {
        var waiting = (await store.all()).filter(function (e) { return e.userFp === fp; }).length;
        if (waiting) return { ok: false, reason: "locked-pending" };
        await crypto.removeUser(fp);                              // nothing is encrypted with the old key that matters: replace it
      }
      await crypto.deviceEnroll(fp, aliases || []);
      return { ok: true, mode: "device" };
    }
    /* End this person's offline access on this device (sign-out, ended or revoked session). Their access timestamp is cleared, so the worker and
       the page stop serving their data. Waiting changes are never thrown away: their key stays (or stays locked, for a password-protected key). */
    async function forgetAccess(fp, opts) {
      fp = fp || S.fingerprint; if (!fp) return { kept: false, purged: false };
      var revoked = !!(opts && opts.revoked);
      if (await crypto.hasWrapped(fp)) {
        /* password-protected profile: signing out locks it (the password is the gate, so the shared-device offline password sign-in keeps working);
           only a REVOKED person also loses the right to reopen it offline */
        await crypto.lock(fp); if (revoked) await store.metaSet("verifiedAt:" + fp, 0);
        return { kept: true, purged: false };
      }
      await store.metaSet("verifiedAt:" + fp, 0);                // passwordless device key: there is no other gate, so the access stamp is the gate
      var waiting = (await store.all()).filter(function (e) { return e.userFp === fp; }).length;
      if (waiting) return { kept: true, purged: false };
      await crypto.removeUser(fp); return { kept: false, purged: true };
    }
    /* Called by the sign-in page at the moment of sign-in (online path). A person already enrolled here with this password just has their key
       re-opened; a new person gets a parked key bundle that adoptEnrollment() claims once the server has confirmed who signed in. */
    async function prepareEnrollment(identifier, school, password) {
      if (!crypto.enabled || !password) return false;
      var alias = aliasOf(identifier, school), fp = await crypto.findUser(alias);
      if (fp && (await crypto.unlock(fp, password))) { await crypto.discardHandoff(); return true; }
      return crypto.prepareHandoff(password, alias);
    }
    async function adoptEnrollment(fp, aliases) {
      if (!crypto.enabled) return false;
      if (await crypto.isUnlocked(fp)) { await crypto.discardHandoff(); if (await store.userGet("user:" + fp)) await crypto.addAliases(fp, aliases || []); return true; }
      var rec = await store.userGet("user:" + fp);
      if (rec && rec.wrapped && (await store.all()).some(function (e) { return e.userFp === fp; })) { await crypto.discardHandoff(); return false; }   // never replace a key that waiting changes depend on
      return crypto.adoptHandoff(fp, aliases);
    }
    /* A sign-out made while offline cannot reach the server; remember it and finish it as soon as the server is reachable */
    var flushing = null;
    async function flushSignout() {
      /* single flight: every caller (the sign-in page's connection check, its submit, the app page) awaits the SAME request, so a late duplicate
         can never close the session that a new sign-in has just created */
      if (flushing) return flushing;
      flushing = (async function () {
        if (!(await store.metaGet("signoutPending"))) return false;
        try { await fetchFn("/logout", { credentials: "same-origin", cache: "no-store", redirect: "manual" }); } catch (e) { return false; }
        await store.metaSet("signoutPending", 0); return true;
      })();
      try { return await flushing; } finally { flushing = null; }
    }
    async function enrollOrUnlock(fp, aliases, password) {
      if (!crypto.enabled) return false;
      var rec = await store.userGet("user:" + fp);
      /* V152: if this person's key is already open on this device it is KEPT. A new key (for example after a password change) would leave the
         waiting changes and saved pages encrypted with the old one unreadable. */
      if (await crypto.isUnlocked(fp)) { if (rec) await crypto.addAliases(fp, aliases); return true; }
      if (rec && await crypto.unlock(fp, password)) { await crypto.addAliases(fp, aliases); return true; }
      return crypto.enroll(fp, aliases, password);          // new person, or the password was changed since: start a fresh key
    }

    /* ---------- storage space (V151) ---------- */
    async function storageInfo() {
      if (env.storageInfo) return env.storageInfo();
      try {
        if (!navi || !navi.storage || !navi.storage.estimate) return null;
        var e = await navi.storage.estimate(), p = navi.storage.persisted ? await navi.storage.persisted() : null;
        return { quota: e.quota, usage: e.usage, free: (e.quota || 0) - (e.usage || 0), persisted: p };
      } catch (x) { return null; }
    }
    /* Ask the browser not to evict this site's data (IndexedDB, caches) under storage pressure: waiting records must survive. */
    async function requestPersist() {
      try { if (env.requestPersist) return await env.requestPersist(); if (navi && navi.storage && navi.storage.persist) return !!(await navi.storage.persist()); } catch (x) {}
      return false;
    }
    function fnv(str) { var h = 2166136261; for (var i = 0; i < str.length; i++) { h ^= str.charCodeAt(i); h = Math.imul(h, 16777619); } return (h >>> 0).toString(36); }
    function dedupeKeyOf(spec) {
      var f = (spec.files || []).map(function (x) { return x.field + ":" + x.name + ":" + (x.buffer ? x.buffer.byteLength : 0); }).join(",");
      return fnv((spec.method || "POST") + " " + spec.url + " " + JSON.stringify(spec.body === undefined ? null : spec.body) + " " + f);
    }
    function nsKey(fp, key) { return "ver:" + fp + ":" + key; }

    /* ---------- queue ---------- */
    function nextSeq() { seqCounter += 1; return now() * 1000 + (seqCounter % 1000); }

    async function enqueue(spec) {
      /* spec: {id?, method, url, kind:'json'|'form', body (object | array of [k,v]), files:[{field,name,type,buffer}], entityKey?, baseVersion?} */
      if (!S.fingerprint) S.fingerprint = (await store.metaGet("fingerprint")) || "";
      if (!S.fingerprint) throw new Error("Not signed in: nothing can be saved offline.");
      var totalFile = (spec.files || []).reduce(function (n, f) { return n + (f.buffer ? f.buffer.byteLength : 0); }, 0);
      if (totalFile > MAX_FILE_BYTES) throw new Error("Files saved offline are limited to 5 MB per change.");
      var all = await store.all(), prior = null, dk = dedupeKeyOf(spec), mineAll = all.filter(function (e) { return e.userFp === S.fingerprint; });
      if (spec.entityKey) prior = mineAll.filter(function (e) { return e.entityKey === spec.entityKey && e.state === "pending" && !e.superseded; })[0] || null;
      /* duplicate-submission guard: the very same submission is already waiting on this device, so a second tap stores nothing new */
      var dup = mineAll.filter(function (e) { return e.dedupe === dk && (e.state === "pending" || e.state === "conflict") && !e.superseded && (!spec.entityKey || e.entityKey === spec.entityKey); })[0];
      if (dup && (!spec.id || spec.id === dup.id)) { emit("duplicate", { id: dup.id }); return dup; }
      var si = await storageInfo();
      if (si && si.free !== undefined && si.free !== null && si.free < MIN_FREE_BYTES + totalFile) throw new Error("This device is almost out of storage space. Free some space (or remove old downloads) - nothing more can be saved offline until then.");
      /* An edit of a waiting entry reuses its id only if that entry was never sent. Once an attempt was made the server may already have applied it
         (the reply could have been lost), and the same id would make the server answer with the OLD result and silently drop this newer edit. */
      var reuse = prior && !(prior.attempts > 0 || prior.inflight);
      var entry = {
        id: spec.id || (reuse ? prior.id : uuid(env)), seq: prior ? prior.seq : nextSeq(), userFp: S.fingerprint, rev: prior ? (prior.rev || 0) + 1 : 1, dedupe: dk,
        method: spec.method || "POST", url: spec.url, kind: spec.kind || "json", entityKey: spec.entityKey || "",
        baseVersion: prior ? prior.baseVersion : (spec.baseVersion === undefined ? null : spec.baseVersion),
        capturedAt: prior ? prior.capturedAt : new Date(now()).toISOString(), state: "pending", attempts: 0, error: "", nextAt: 0, inflight: false,
        enc: !!crypto.enabled, label: spec.label || ""
      };
      entry.kid = "u";
      entry.payload = await crypto.enc(JSON.stringify(spec.body === undefined ? null : spec.body), S.fingerprint);
      entry.files = [];
      for (var i = 0; i < (spec.files || []).length; i++) {
        var f = spec.files[i]; entry.files.push({ field: f.field, name: f.name, type: f.type, buf: await crypto.encBuf(f.buffer, S.fingerprint) });
      }
      try { await store.put(entry); }
      catch (err) {
        if (err && (err.name === "QuotaExceededError" || /quota/i.test(String(err.message || err)))) throw new Error("This device has no space left to save this change. Free some space and try again.");
        throw err;
      }
      if (prior && prior.id !== entry.id) {
        if (prior.inflight) { prior.superseded = true; prior.rev = (prior.rev || 0) + 1; await store.put(prior); }   // being sent right now: it finishes on its own, the sync loop then drops it
        else await store.del(prior.id);
      }
      await refreshCounts();
      setStatus(S.online ? S.status : "offline");
      emit("queued", { id: entry.id });
      return entry;
    }

    async function listQueue() { return (await store.all()).map(function (e) { return { id: e.id, url: e.url, method: e.method, state: e.state, attempts: e.attempts, error: e.error, capturedAt: e.capturedAt, label: e.label, entityKey: e.entityKey, mine: e.userFp === S.fingerprint, files: e.files.length, nextAt: e.nextAt || 0 }; }); }

    async function remove(id) { await store.del(id); await refreshCounts(); emit("status", snapshot()); }
    async function retry(id) {
      var all = await store.all(), e = all.filter(function (x) { return x.id === id; })[0];
      if (e && e.state === "failed") { e.state = "pending"; e.attempts = 0; e.error = ""; e.nextAt = 0; await store.put(e); await refreshCounts(); }
      return syncNow({ manual: true });
    }

    async function buildRequest(e, csrf) {
      var body = JSON.parse(await crypto.dec(e.payload, e.userFp, !e.kid)), headers = {
        "X-CSRF-Token": csrf, "X-Change-Id": e.id, "X-Offline-Replay": "1", "X-Captured-At": e.capturedAt, "X-Device-Id": S.deviceId, "Accept": "application/json"
      };
      if (e.baseVersion !== null && e.baseVersion !== undefined) headers["X-Base-Version"] = e.baseVersion;
      var init = { method: e.method, headers: headers, credentials: "same-origin" };
      if (e.kind === "json") { headers["Content-Type"] = "application/json"; init.body = JSON.stringify(body); }
      else {
        var fd = new env.FormData(), seen = false;
        (body || []).forEach(function (kv) { if (kv[0] === "csrf_token") { fd.append("csrf_token", csrf); seen = true; } else fd.append(kv[0], kv[1]); });
        if (!seen) fd.append("csrf_token", csrf);
        for (var i = 0; i < e.files.length; i++) {
          var f = e.files[i], data = await crypto.decBuf(f.buf, e.userFp, !e.kid);
          fd.append(f.field, new env.Blob([data], { type: f.type }), f.name);
        }
        init.body = fd;
      }
      return init;
    }

    function permanent(status) { return status >= 400 && status < 500 && status !== 408 && status !== 429; }

    async function sendOne(e, csrf) {
      var r, init;
      try { init = await buildRequest(e, csrf); }
      catch (err) { return { kind: "failed", error: "This waiting change can no longer be opened on this device (the password was changed or the data is damaged). Discard it and enter it again." }; }
      var ctl = env.AbortController ? new env.AbortController() : null, t = ctl ? setTimeout(function () { ctl.abort(); }, SEND_TIMEOUT) : null;
      if (ctl) init.signal = ctl.signal;
      try { r = await fetchFn(e.url, init); if (t) clearTimeout(t); }
      catch (err) { return { kind: "retry", error: "Network error" }; }
      if (r.redirected && /\/login/.test(r.url || "")) return { kind: "retry", error: "Your session expired - sign in again to finish syncing" };
      var ack = r.headers && r.headers.get ? r.headers.get("X-Sync-Ack") : null;
      var j = {}; try { j = await r.clone().json(); } catch (x) {}
      if (r.status === 409 && ack === e.id && j.conflict) return { kind: "conflict", error: j.error || "Conflict: an administrator must review this change.", json: j };
      if (ack === e.id && r.ok) return { kind: "done", json: j };
      if (ack === e.id && permanent(r.status)) return { kind: "failed", error: j.error || ("The server rejected this change (" + r.status + ").") };
      if (!ack && r.ok) return { kind: "retry", error: "The server did not confirm this change (are you signed in?)" };
      if (permanent(r.status)) return { kind: "failed", error: j.error || ("The server rejected this change (" + r.status + ").") };
      var out = { kind: "retry", error: "Server busy or unavailable (" + r.status + ")" };
      var ra = r.headers && r.headers.get ? r.headers.get("Retry-After") : null;
      if (ra) { var sec = /^\d+$/.test(String(ra).trim()) ? parseInt(ra, 10) * 1000 : (Date.parse(ra) - now()); if (sec > 0) out.retryAfter = Math.min(sec, MAX_RETRY_AFTER); }
      return out;
    }
    function backoffFor(attempts, retryAfter) {
      var base = BACKOFF[Math.min(attempts - 1, BACKOFF.length - 1)];
      return Math.max(Math.round(base * (0.75 + 0.25 * random())), retryAfter || 0);       // jitter only ever shortens the wait, so devices do not all return together
    }

    /* replay every pending change of the signed-in user, oldest first.
       V151: only ONE context (tab or service worker) syncs at a time (lease in IndexedDB); each entry is marked in flight before it is sent, and
       afterwards only the SAME revision is deleted or updated, so an edit made while it was travelling is never lost or resurrected. */
    async function syncNow(opts) {
      opts = opts || {};
      if (running) return snapshot();
      running = true;
      var haveLease = false;
      try {
        if (!(await checkConnection())) return snapshot();
        if (!S.dbOk) { setStatus("failed", { error: "The server database is temporarily unavailable. Waiting changes are safe on this device." }); schedule(30000); return snapshot(); }
        if (store.lease) {
          haveLease = await store.lease("sync", owner, LEASE_TTL, now());
          if (!haveLease) { S.otherContext = true; return snapshot(); }          // another tab / the background worker is sending right now
        }
        S.otherContext = false;
        var info;
        try { info = await sessionInfo(); } catch (e) { setStatus("failed", { error: "Could not reach the server session." }); return snapshot(); }
        if (!info.authenticated) { setStatus("failed", { needsLogin: true, error: "Sign in again to send your waiting changes. They are safe on this device." }); return snapshot(); }
        S.needsLogin = false; S.locked = false;
        if (crypto.enabled && !(await crypto.isUnlocked(S.fingerprint))) { setStatus("failed", { locked: true, error: "Enter your password to unlock this device so waiting changes can be sent." }); return snapshot(); }
        var all = await refreshCounts();
        var due = all.filter(function (e) { return e.userFp === S.fingerprint && e.state === "pending" && !e.superseded && (opts.manual || e.nextAt <= now()); });
        if (!due.length) { setStatus(S.failed || S.conflicts ? "failed" : "online", { error: S.failed ? "Some changes failed - see the Sync Center." : (S.conflicts ? "Some changes need administrator review." : "") }); return snapshot(); }
        var more = 0, size = BATCH[S.network] || BATCH.unknown;
        if (!opts.all && due.length > size) { more = due.length - size; due = due.slice(0, size); }   // the rest follows after a short pause
        var done = 0, okN = 0, failN = 0, confN = 0, retryN = 0;
        setStatus("syncing", { progress: { done: 0, total: due.length }, error: "" });
        for (var i = 0; i < due.length; i++) {
          var fresh = (await store.all()).filter(function (x) { return x.id === due[i].id; })[0];
          if (!fresh || fresh.state !== "pending" || fresh.superseded) { done += 1; continue; }     // removed or replaced since the list was taken
          if (haveLease) await store.lease("sync", owner, LEASE_TTL, now());                         // keep the lease alive while we are working
          fresh.inflight = true; await store.put(fresh);
          var sentRev = fresh.rev || 0, e = fresh, res = await sendOne(e, info.csrf);
          var cur = (await store.all()).filter(function (x) { return x.id === e.id; })[0];            // what is stored NOW (may have been changed while we were sending)
          if (res.kind === "done") {
            if (res.json && res.json.updated_at !== undefined && e.entityKey) {
              await setVersion(e.entityKey, res.json.updated_at, e.userFp);
              /* the next waiting change for the SAME score was made on top of the one just delivered, so it starts from the version that delivery created
                 (otherwise a person's own two changes to one score looked like "changed by someone else") */
              var same = (await store.all()).filter(function (x) { return x.id !== e.id && x.entityKey === e.entityKey && x.userFp === e.userFp && x.state === "pending" && x.baseVersion === e.baseVersion; });
              for (var k = 0; k < same.length; k++) { same[k].baseVersion = res.json.updated_at; await store.put(same[k]); }
              for (var m = i + 1; m < due.length; m++) if (due[m].entityKey === e.entityKey && due[m].baseVersion === e.baseVersion) due[m].baseVersion = res.json.updated_at;
            }
            if (cur && (cur.superseded || (cur.rev || 0) === sentRev)) await store.del(e.id);          // delete ONLY what was actually delivered (a superseded entry's newer edit has its own id)
            else if (cur) { cur.inflight = false; await store.put(cur); }                              // same id but the payload changed while sending: keep the NEW payload
            okN += 1; S.synced += 1;
          } else if (!cur) {
            done += 1; continue;                                                                      // the entry was discarded while in flight: do not bring it back
          } else if (cur.superseded && res.kind === "retry") {
            await store.del(cur.id);                                                                  // a newer edit (own id) carries the value now
          } else {
            var live = (cur.rev || 0) === sentRev;                                                    // false: the payload changed while sending; keep the NEW payload, only record the attempt
            cur.inflight = false; cur.attempts = (cur.attempts || 0) + 1;
            if (res.kind === "conflict") { if (live) { cur.state = "conflict"; cur.error = res.error; confN += 1; } }
            else if (res.kind === "failed") { if (live) { cur.state = "failed"; cur.error = res.error; failN += 1; } }
            else {
              cur.error = res.error;
              if (cur.attempts >= MAX_AUTO_ATTEMPTS) { cur.state = "failed"; cur.error += " - gave up after " + cur.attempts + " tries. Use Retry."; failN += 1; }
              else { cur.nextAt = now() + backoffFor(cur.attempts, res.retryAfter); retryN += 1; }
            }
            await store.put(cur);
            if (res.kind === "retry" && res.error === "Network error") { break; }                      // the link dropped again: stop, keep order, try later
          }
          done += 1; S.progress = { done: done, total: due.length }; emit("status", snapshot());
        }
        await refreshCounts();
        var finished = !retryN && !failN && !confN && !more;
        if (okN) { S.lastSync = new Date(now()).toISOString(); await store.metaSet("lastSync", S.lastSync); }
        setStatus(finished ? "completed" : "failed", { error: finished ? "" : (failN ? "Some changes failed - see the Sync Center." : (confN ? "Some changes need administrator review." : (more && !retryN ? "" : "Will retry automatically."))) });
        try { await fetchFn("/api/sync/report", { method: "POST", credentials: "same-origin", headers: { "Content-Type": "application/json", "X-CSRF-Token": info.csrf },
          body: JSON.stringify({ device_id: S.deviceId, synced: okN, failed: failN, conflicts: confN }) }); } catch (x) {}
        if (retryN) schedule(); else if (more) schedule(S.network === "weak" ? 5000 : 1000);
        if (finished) { var t = setTimeout(function () { if (S.status === "completed") setStatus("online"); }, 5000); if (t && t.unref) t.unref(); }
        return snapshot();
      } finally {
        if (haveLease) { try { await store.release("sync", owner); } catch (x) {} }
        running = false;
      }
    }

    function schedule(ms) { if (timer) clearTimeout(timer); timer = setTimeout(function () { syncNow(); }, ms || 5000); if (timer && timer.unref) timer.unref(); }

    /* version bookkeeping for conflict detection (V151: kept per person; the old shared key is still read as a fallback) */
    async function getVersion(key, fp) { fp = fp || S.fingerprint; var v = await store.metaGet(nsKey(fp, key)); if (v === undefined) v = await store.metaGet("ver:" + key); return v === undefined ? null : v; }
    async function setVersion(key, v, fp) { await store.metaSet(nsKey(fp || S.fingerprint, key), v); }
    async function hasPending(key) { return (await store.all()).some(function (e) { return e.entityKey === key && e.state === "pending" && e.userFp === S.fingerprint; }); }

    return { init: init, metaGet: function (k) { return store.metaGet(k); }, metaSet: function (k, v) { return store.metaSet(k, v); }, queueAll: function () { return store.all(); }, queueDelete: function (id) { return store.del(id); }, setUser: setUser, serverLogin: serverLogin, offlineLogin: offlineLogin, enrollOrUnlock: enrollOrUnlock, crypto: crypto, aliasOf: aliasOf, on: on, state: snapshot, ping: ping, checkConnection: checkConnection, sessionInfo: sessionInfo, offlineAllowed: offlineAllowed,
             enqueue: enqueue, listQueue: listQueue, remove: remove, retry: retry, syncNow: syncNow, schedule: schedule, refreshCounts: refreshCounts,
             getVersion: getVersion, setVersion: setVersion, hasPending: hasPending, storageInfo: storageInfo, requestPersist: requestPersist, ensureDeviceAccess: ensureDeviceAccess, prepareEnrollment: prepareEnrollment, adoptEnrollment: adoptEnrollment, forgetAccess: forgetAccess, flushSignout: flushSignout, backoffFor: backoffFor, owner: owner, _store: store };
  }

  /* ---------- browser wiring ---------- */
  function boot() {
    var win = root, store;
    try { store = idbStore(win.indexedDB); } catch (e) { store = memoryStore(); }
    var crypto = makeCrypto(win.crypto && win.crypto.subtle && win.isSecureContext ? win.crypto.subtle : null, store);
    var realFetch = win.fetch.bind(win);
    var core = createCore({ store: store, crypto: crypto, fetch: realFetch, FormData: win.FormData, Blob: win.Blob, AbortController: win.AbortController });
    core.ready = core.init();

    function sameOriginPath(u) { try { var x = new URL(u, win.location.href); return x.origin === win.location.origin ? x.pathname : null; } catch (e) { return null; } }

    /* JSON score saves: attach a change id; if the link is down (or drops), queue the very same change instead of losing it */
    function scoreEstimate(url, body) {
      try {
        var host = document.getElementById("scoreApp"); if (!host) return {};
        var boot = JSON.parse(host.getAttribute("data-config")), t = 0;
        boot.fields.forEach(function (f) { t += parseFloat(body[f.key]) || 0; }); t = Math.round(t * 100) / 100;
        var g = { grade: "-", remark: "-" };
        boot.bands.forEach(function (b) { if (t >= b.min_score && t <= b.max_score) g = { grade: b.grade, remark: b.remark }; });
        return { total: t, grade: g.grade, remark: g.remark };
      } catch (e) { return {}; }
    }
    function entityKeyFor(path, body) { return "score:" + path + ":" + (body && body.student_id); }

    win.fetch = function (input, init) {
      init = init || {};
      var method = String(init.method || (input && input.method) || "GET").toUpperCase();
      var path = typeof input === "string" ? sameOriginPath(input) : (input && input.url ? sameOriginPath(input.url) : null);
      if (method === "GET" || !path || !JSON_WRITE.test(path) || typeof init.body !== "string") return realFetch(input, init);
      var body; try { body = JSON.parse(init.body); } catch (e) { return realFetch(input, init); }
      var id = uuid({}), headers = Object.assign({}, init.headers || {}); headers["X-Change-Id"] = id;
      var key = entityKeyFor(path, body);
      function queueIt() {
        return core.getVersion(key).then(function (base) {
          return core.enqueue({ id: id, method: method, url: path, kind: "json", body: body, entityKey: key, baseVersion: base === null ? "" : base, label: "Score entry" });
        }).then(function () {
          var est = scoreEstimate(path, body);
          return new Response(JSON.stringify(Object.assign({ ok: true, queued: true, offline: true, student_id: body.student_id, saved_at: "saved offline - waiting to sync" }, est)),
            { status: 202, headers: { "Content-Type": "application/json" } });
        });
      }
      if (win.navigator.onLine === false || !core.state().online) return queueIt();
      return realFetch(input, Object.assign({}, init, { headers: headers })).then(function (r) {
        return r.clone().json().then(function (j) { if (r.ok && j && j.updated_at !== undefined) core.setVersion(key, j.updated_at); return r; }, function () { return r; });
      }, function (err) { if (err && err.name === "AbortError") throw err; return queueIt(); });
    };

    /* remember the version of each score row the grid shows (unless a change for that row is still waiting to sync) */
    /* Remember the version of each score row the grid shows, so a later offline edit can say "I changed version X".
       Online: the page is fresh, so it always wins (unless that row still has a change waiting to sync).
       Offline (page came from the prepared cache): only fill in rows we have no version for - a missing base version is what
       used to make every offline edit of an existing score look like a conflict. */
    core.seedScoreVersions = function (onlyIfAbsent) {
      var host = document.getElementById("scoreApp"); if (!host) return;
      try {
        var cfg = JSON.parse(host.getAttribute("data-config")), path = sameOriginPath(cfg.save_url);
        cfg.students.forEach(function (s) {
          var key = entityKeyFor(path, { student_id: s.id });
          core.hasPending(key).then(function (p) {
            if (p) return;
            return core.getVersion(key).then(function (cur) { if (!onlyIfAbsent || cur === null) return core.setVersion(key, s.v || ""); });
          });
        });
      } catch (e) {}
    };
    core.canQueuePath = function (path) { return !NEVER_QUEUE.test(path); };
    return core;
  }

  var api = { createCore: createCore, memoryStore: memoryStore, idbStore: idbStore, makeCrypto: makeCrypto, boot: boot, NEVER_QUEUE: NEVER_QUEUE };
  if (typeof module !== "undefined" && module.exports) module.exports = api; else root.SHOffline = api;
})(typeof window !== "undefined" ? window : globalThis);
