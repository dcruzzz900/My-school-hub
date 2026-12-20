"""V152 server scenarios: the remembered session (cookie), and the server as judge of revocation when a device comes back online.
Run: python tests/v152_seamless_auth_scenarios.py"""
import datetime, email.utils, logging, os, re, sys, tempfile
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="v152_")
sys.path.insert(0, ROOT); os.chdir(ROOT)
import app as A
from db import get_db
from werkzeug.security import generate_password_hash
A.app.config["TESTING"] = False; logging.disable(logging.CRITICAL)
PASS, FAIL = 0, []
def check(n, c, d=""):
    global PASS
    if c: PASS += 1
    else: FAIL.append(n); print("FAIL:", n, d)
def html(r): return r.get_data(as_text=True)
def run(sql, *a):
    c = get_db(); c.execute(sql, a); c.commit(); c.close()
def one(sql, *a):
    c = get_db(); r = c.execute(sql, a).fetchone(); c.close(); return r[0] if r else None
def tok(c):
    m = re.search(r'name="csrf_token" value="([^"]+)"', html(c.get("/login"))); return m.group(1)
def login(u, keep_resp=False):
    A._rate_limit_store.clear(); c = A.app.test_client()
    r = c.post("/login", data={"username": u, "password": "Pass1234", "csrf_token": tok(c)})
    return (c, r) if keep_resp else c
def sess(c): return c.get("/api/sync/session").json

c0 = get_db(); c0.execute("UPDATE users SET password_hash=?", (generate_password_hash("Pass1234"),))
c0.execute("INSERT INTO schools(name,activation_status,tenant_id,school_code) VALUES('Other College','active','2','SCH-OTHER-0001')")
sid2 = c0.execute("SELECT id FROM schools WHERE name='Other College'").fetchone()[0]
c0.execute("INSERT INTO users(school_id,tenant_id,name,username,password_hash,role) VALUES(?,?,?,?,?,'admin')", (sid2, "2", "Other Admin", "otheradmin", generate_password_hash("Pass1234")))
c0.commit(); c0.close()

print("=== 1) the remembered session: signed, HttpOnly, persistent cookie (survives closing the browser) ===")
c, r = login("aokafor", keep_resp=True)
cookie = next((h for h in r.headers.getlist("Set-Cookie") if h.startswith("session=")), "")
check("login sets the session cookie", bool(cookie), r.headers)
check("it is HttpOnly (page scripts can never read the session)", "HttpOnly" in cookie)
check("it is SameSite=Lax", "SameSite=Lax" in cookie)
exp = re.search(r"Expires=([^;]+)", cookie)
days = (email.utils.parsedate_to_datetime(exp.group(1)) - datetime.datetime.now(datetime.timezone.utc)).days if exp else -1
check("it is PERSISTENT (about 30 days), not a browser-session cookie", 28 <= days <= 30, days)
check("the secure flag follows the deployment setting", ("Secure" in cookie) == bool(A.app.config.get("SESSION_COOKIE_SECURE")))
check("the cookie value is signed, not readable user data", "aokafor" not in cookie and cookie.count(".") >= 2)
s = sess(c)
check("the server confirms the person: authenticated, a 16-char fingerprint, not ended", s["authenticated"] and not s["ended"] and len(s["fingerprint"]) == 16 and s["username"] == "aokafor", s)
check("the idle-lock policy is OFF by default and the offline window is advertised", s["offline_idle_minutes"] == 0 and s["offline_window_days"] == 7)
check("the fingerprint is stable across requests and sign-ins (same person -> same device key)", sess(c)["fingerprint"] == s["fingerprint"] == sess(login("aokafor"))["fingerprint"])
check("the session endpoint carries no password or hash", "password" not in html(c.get("/api/sync/session")).lower())

print("=== 2) the server is the judge of revocation once a device is back online ===")
c = login("aokafor"); fp = sess(c)["fingerprint"]
run("UPDATE users SET is_active=0 WHERE username='aokafor'")
s = sess(c)
check("a deactivated account: not authenticated, 'ended' is reported", not s["authenticated"] and s["ended"] is True, s)
check("the server session was closed (protected pages now send you to sign in)", c.get("/dashboard").status_code == 302 and "/login" in c.get("/dashboard").headers["Location"])
check("and it stays ended on the next call", not sess(c)["authenticated"] and not sess(c)["ended"])
run("UPDATE users SET is_active=1 WHERE username='aokafor'")
c = login("aokafor"); check("reactivated: signing in again works and gives the SAME fingerprint (device data is found again)", sess(c)["authenticated"] and sess(c)["fingerprint"] == fp)

run("UPDATE schools SET is_suspended=1 WHERE id=1"); s = sess(c)
check("a suspended school ends every remembered session of that school", not s["authenticated"] and s["ended"], s); run("UPDATE schools SET is_suspended=0 WHERE id=1")
c = login("aokafor"); run("UPDATE schools SET is_archived=1 WHERE id=1"); check("an archived school ends it", sess(c)["ended"]); run("UPDATE schools SET is_archived=0 WHERE id=1")
c = login("aokafor"); run("UPDATE schools SET activation_status='pending' WHERE id=1"); check("a school that is not active ends it", sess(c)["ended"]); run("UPDATE schools SET activation_status='active' WHERE id=1")
c = login("aokafor"); old = one("SELECT tenant_id FROM users WHERE username='aokafor'"); run("UPDATE users SET tenant_id='999' WHERE username='aokafor'")
check("a tenant that no longer matches ends it (tenant isolation)", sess(c)["ended"]); run("UPDATE users SET tenant_id=? WHERE username='aokafor'", old)

print("=== 3) isolation and normal behaviour ===")
a, o = login("aokafor"), login("otheradmin"); run("UPDATE users SET is_active=0 WHERE username='aokafor'")
check("revoking one school's person does not touch another school's person", sess(a)["ended"] and sess(o)["authenticated"] and not sess(o)["ended"])
check("the two schools have different fingerprints", sess(o)["fingerprint"] != fp); run("UPDATE users SET is_active=1 WHERE username='aokafor'")
anon = A.app.test_client().get("/api/sync/session").json
check("nobody signed in: not authenticated, not 'ended', no identity leaked", not anon["authenticated"] and not anon["ended"] and not anon["username"])
c = login("aokafor"); c.get("/logout")
check("sign-out closes the server session", not sess(c)["authenticated"])
c = login("aokafor"); check("signing in again after sign-out works exactly as before", sess(c)["authenticated"] and c.get("/dashboard").status_code == 200)
A.app.config["OFFLINE_IDLE_LOCK_MINUTES"] = 15; check("the optional idle policy is carried to devices when the school sets it", sess(login("aokafor"))["offline_idle_minutes"] == 15); A.app.config["OFFLINE_IDLE_LOCK_MINUTES"] = 0

print("=== 4) the silent offline download can never change the person's session ===")
t = login("aokafor"); other = one("SELECT id FROM users WHERE username='admin'")
def set_cookies(r): return [h for h in r.headers.getlist("Set-Cookie") if h.startswith("session=")]
ctrl = t.get(f"/timetable/teacher/{other}")
check("control: a normal request for someone else's timetable is refused with a message (and updates the session cookie)", ctrl.status_code == 302 and bool(set_cookies(ctrl)))
t = login("aokafor")
r = t.get(f"/timetable/teacher/{other}", headers={"X-SH-Prepare": "1"})
check("the same request made by the offline download is still refused (302) ...", r.status_code == 302)
check("... but it does NOT set the session cookie", not set_cookies(r), r.headers.getlist("Set-Cookie"))
page = html(t.get("/dashboard"))
check("so the person's next page shows NO 'You don't have access' message they never earned", "access to that teacher timetable" not in page)
t2 = login("aokafor"); t2.get(f"/timetable/teacher/{other}")
check("(control) without the marker that message DOES reach the next page", "access to that teacher timetable" in html(t2.get("/dashboard")))
t3 = login("aokafor"); t3.get("/dashboard")
with t3.session_transaction() as s: token_before = s.get("_csrf_token")
for _ in range(6): t3.get("/dashboard", headers={"X-SH-Prepare": "1"}); t3.get(f"/timetable/teacher/{other}", headers={"X-SH-Prepare": "1"})
with t3.session_transaction() as s: token_after = s.get("_csrf_token")
check("a burst of offline-download requests leaves the form security token exactly as it was", token_before and token_before == token_after)
add_ok = t3.post("/login", data={"username": "x", "password": "y", "csrf_token": token_before}, follow_redirects=False)
check("and the person's real session keeps working (cookie still accepted)", sess(t3)["authenticated"])
fresh_cookie = A.app.test_client().get("/login", headers={"X-SH-Prepare": "1"})
check("a request that carries the marker never receives a session cookie at all", not set_cookies(fresh_cookie))

print(f"\nPASSED {PASS}   FAILED {len(FAIL)}")
if FAIL: print("FAILED:", FAIL); sys.exit(1)
