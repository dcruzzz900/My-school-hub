"""V155 theme audit (Playwright). Visits every page per role in a given theme and reports (1) low-contrast text, (2) light panels / form controls
left light in dark mode, (3) sample components (modal, tabs, alerts, tables, forms, buttons...) injected into a real page.
Usage: python tools/theme_audit.py [dark|light] [role ...]     Exit code 1 when anything is found."""
import os, sys, tempfile, threading, logging, re, json
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="ta_"); sys.path.insert(0, ROOT); os.chdir(ROOT)
import app as A
from db import get_db
from werkzeug.security import generate_password_hash
from werkzeug.serving import make_server
logging.disable(logging.CRITICAL)
THEME = sys.argv[1] if len(sys.argv) > 1 and sys.argv[1] in ("dark", "light") else "dark"
ROLES = [a for a in sys.argv[1:] if a in ("admin", "teacher", "student", "platform", "parent")] or ["admin", "teacher", "student", "platform"]
PW = generate_password_hash("Pass1234"); c = get_db()
c.execute("UPDATE users SET password_hash=?", (PW,)); c.execute("INSERT INTO platform_admins(name,username,password_hash) VALUES('Root','root',?)", (PW,))
adm = c.execute("SELECT username FROM users WHERE role='admin' LIMIT 1").fetchone()[0]
tch = c.execute("SELECT username FROM users WHERE role='teacher' ORDER BY id LIMIT 1").fetchone()[0]
term = c.execute("SELECT id FROM terms ORDER BY id DESC LIMIT 1").fetchone()[0]
studs = [r[0] for r in c.execute("SELECT id FROM students")]
subs = [r[0] for r in c.execute("SELECT subject_id FROM class_subjects LIMIT 4")]
for i, sid in enumerate(studs[:3]):
    for sub in subs: c.execute("INSERT OR IGNORE INTO scores (student_id,subject_id,term_id,ca1,ca2,exam) VALUES (?,?,?,?,?,?)", (sid, sub, term, 15 - i * 4, 14 - i * 3, 50 - i * 12))
st_adm = c.execute("SELECT admission_no FROM students WHERE id=?", (studs[0],)).fetchone()[0]
c.execute("UPDATE students SET password_hash=? WHERE id=?", (PW, studs[0])); c.commit(); c.close()
srv = make_server("127.0.0.1", 0, A.app, threaded=True); threading.Thread(target=srv.serve_forever, daemon=True).start()
BASE = f"http://127.0.0.1:{srv.server_port}"
from playwright.sync_api import sync_playwright
JS = r"""(theme)=>{
const P=c=>{let m=c.match(/rgba?\(([^)]+)\)/);if(m){const p=m[1].split(/[ ,\/]+/).filter(Boolean).map(parseFloat);return {r:p[0],g:p[1],b:p[2],a:p.length>3?p[3]:1}}m=c.match(/color\(srgb ([^)]+)\)/);if(m){const p=m[1].split(/[ \/]+/).filter(Boolean).map(parseFloat);return {r:p[0]*255,g:p[1]*255,b:p[2]*255,a:p.length>3?p[3]:1}}return null};
const L=c=>{const f=v=>{v/=255;return v<=0.03928?v/12.92:Math.pow((v+0.055)/1.055,2.4)};return 0.2126*f(c.r)+0.7152*f(c.g)+0.0722*f(c.b)};
const mix=(t,b)=>({r:t.r*t.a+b.r*(1-t.a),g:t.g*t.a+b.g*(1-t.a),b:t.b*t.a+b.b*(1-t.a),a:1});
const page=theme==='dark'?{r:15,g:23,b:42,a:1}:{r:255,g:255,b:255,a:1};
function bgOf(el){const layers=[];let n=el;while(n&&n.nodeType===1){const cs=getComputedStyle(n);if(cs.backgroundImage&&cs.backgroundImage!=='none'&&/gradient|url/.test(cs.backgroundImage))return null;const c=P(cs.backgroundColor);if(c&&c.a>0){layers.push(c);if(c.a>=1)break}n=n.parentElement}let base=page;for(let i=layers.length-1;i>=0;i--)base=mix(layers[i],base);return base}
const EXEMPT='.brand-mark,.rds-prev,.rs-screen-wrap,.rs-sheet,.sty-card,[class*="result-sheet"],.paper,.sheet-preview,.ad-banner,.ad-kpi,[class^="k-"],canvas,svg,img,.avatar,.oc-dot';
const text=[],islands=[],seen=new Set();
for(const el of document.querySelectorAll('body *')){
  if(el.closest(EXEMPT))continue;const cs=getComputedStyle(el);if(cs.display==='none'||cs.visibility==='hidden'||parseFloat(cs.opacity)<0.2)continue;
  const r=el.getBoundingClientRect();if(r.width<2||r.height<2)continue;
  const own=[...el.childNodes].some(n=>n.nodeType===3&&n.textContent.trim());
  if(own){let fg=P(cs.color);const bg=bgOf(el);if(fg&&bg){if(fg.a<1)fg=mix(fg,bg);const a=L(fg),b=L(bg),ratio=(Math.max(a,b)+0.05)/(Math.min(a,b)+0.05);const size=parseFloat(cs.fontSize),large=size>=24||(size>=18.66&&parseInt(cs.fontWeight)>=700);
    if(ratio<(large?3:4.5)){const key=el.tagName+'|'+el.className+'|'+cs.color+'|'+ratio.toFixed(1);if(!seen.has(key)){seen.add(key);text.push({tag:el.tagName.toLowerCase(),cls:String(el.className.baseVal??el.className).slice(0,40),txt:el.textContent.trim().slice(0,24),ratio:+ratio.toFixed(1),fg:cs.color})}}}}
  if(theme==='dark'){const bgc=P(cs.backgroundColor);const isCtl=/^(INPUT|SELECT|TEXTAREA|BUTTON)$/.test(el.tagName)&&!(el.type==='checkbox'||el.type==='radio'||el.type==='hidden'||el.type==='range'||el.type==='color');
    if(bgc&&bgc.a>=0.95&&L(bgc)>0.6&&(isCtl||r.width*r.height>4000)){const k=el.tagName+'|'+el.className+'|'+cs.backgroundColor;if(!seen.has(k)){seen.add(k);islands.push({tag:el.tagName.toLowerCase(),cls:String(el.className.baseVal??el.className).slice(0,40),bg:cs.backgroundColor,w:Math.round(r.width),h:Math.round(r.height)})}}}
}
return {text:text.slice(0,10),islands:islands.slice(0,10),overflow:document.documentElement.scrollWidth>window.innerWidth+2}}"""
SAMPLE = r"""()=>{const d=document.createElement('div');d.id='__sample';d.style.cssText='position:relative;padding:12px';d.innerHTML=`
<div class="alert alert-success">Success</div><div class="alert alert-danger">Danger</div><div class="alert alert-warning">Warning</div><div class="alert alert-info">Info</div>
<div class="flash flash-success">Flash ok</div><div class="flash flash-error">Flash err</div>
<ul class="nav nav-tabs"><li class="nav-item"><a class="nav-link active" href="#">Active</a></li><li class="nav-item"><a class="nav-link" href="#">Tab</a></li></ul>
<div class="modal-content" style="position:static;display:block"><div class="modal-header"><h5 class="modal-title">Modal</h5></div><div class="modal-body">Body text <a href="#">link</a></div><div class="modal-footer"><button class="btn btn-secondary">Cancel</button><button class="btn btn-primary">OK</button></div></div>
<div class="card"><div class="card-header">Card header</div><div class="card-body">Card body <span class="badge bg-secondary">badge</span> <span class="badge badge-green">green</span> <span class="badge badge-red">red</span> <span class="badge badge-blue">blue</span></div></div>
<table class="table table-striped table-hover"><thead><tr><th>H</th><th>H2</th></tr></thead><tbody><tr><td>A</td><td>B</td></tr><tr><td>C</td><td>D</td></tr></tbody></table>
<form><input class="form-control" value="Text input"><input class="form-control" placeholder="Placeholder"><select class="form-select"><option>Select</option></select><textarea class="form-control">Area</textarea><input class="form-control" disabled value="Disabled"><label class="form-label">Label</label><small class="form-text text-muted">Help</small></form>
<button class="btn btn-primary">Primary</button> <button class="btn btn-secondary">Secondary</button> <button class="btn btn-danger">Danger</button> <button class="btn btn-gold">Gold</button> <button class="btn btn-outline-primary">Outline</button> <button class="btn btn-link">Link</button>
<ul class="list-group"><li class="list-group-item">Item</li><li class="list-group-item active">Active item</li></ul>
<div class="dropdown-menu show" style="position:static"><a class="dropdown-item" href="#">Item</a></div>
<ul class="pagination"><li class="page-item"><a class="page-link" href="#">1</a></li><li class="page-item active"><a class="page-link" href="#">2</a></li></ul>
<div class="toast show"><div class="toast-body">Toast</div></div><p class="muted">muted</p><p class="text-muted">text-muted</p><pre>code</pre>`;
const m=document.querySelector('main')||document.body;m.appendChild(d)}"""
ROUTES_EXTRA = {"admin": ["/result/{s}", "/broadsheet/1", "/scores/1/1", "/class/1/results", "/my-class/1", "/admin/result-permissions", "/student/{s}"],
                "teacher": ["/result/{s}", "/broadsheet/1", "/scores/1/1", "/my-class/1"], "student": [], "platform": []}
def routes_for(role):
    skip = ("auth/branding", "healthz", "readyz", "livez", ".json", "manifest", "logout", "download", "csv", "export", "pdf", "print", "/api/", "static", "backup", "sync/", "/__")
    rs = sorted(r.rule for r in A.app.url_map.iter_rules() if "GET" in r.methods and "<" not in r.rule and not any(k in r.rule for k in skip))
    if role == "platform": base = [r for r in rs if r.startswith("/platform") and "login" not in r]
    elif role == "student": base = [r for r in rs if r.startswith("/student") and "login" not in r]
    elif role == "parent": base = [r for r in rs if r.startswith("/parent") and "login" not in r]
    else: base = [r for r in rs if not r.startswith(("/platform", "/student", "/parent")) and "login" not in r and "register" not in r]
    return base + [e.format(s=studs[0]) for e in ROUTES_EXTRA.get(role, [])]
def login(pg, role):
    if role == "platform": pg.goto(BASE + "/platform/login"); u = "root"
    else: pg.goto(BASE + "/login"); u = {"admin": adm, "teacher": tch, "student": st_adm}[role]
    pg.fill("input[name=username]", u); pg.fill("input[name=password]", "Pass1234"); pg.click("form button[type=submit]")
    try: pg.wait_for_url(lambda x: "login" not in x, timeout=15000)
    except Exception: print("  !! login failed for", role); return False
    return True
problems = 0
with sync_playwright() as p:
    b = p.chromium.launch()
    for role in ROLES:
        ctx = b.new_context(viewport={"width": 1280, "height": 900}); pg = ctx.new_page()
        pg.add_init_script(f"try{{localStorage.setItem('sh-theme','{THEME}')}}catch(e){{}}")
        if not login(pg, role): continue
        agg_t, agg_i, n, ov = {}, {}, 0, []
        for u in routes_for(role):
            try:
                r = pg.goto(BASE + u, timeout=9000, wait_until="load")
                if not r or r.status != 200: continue
                pg.evaluate(f"document.documentElement.setAttribute('data-bs-theme','{THEME}')"); pg.wait_for_timeout(250)
                if pg.get_attribute("html", "data-bs-theme") != THEME: print("  theme attr lost on", u)
                res = pg.evaluate(JS, THEME); n += 1
                for x in res["text"]: agg_t.setdefault((x["tag"], x["cls"], x["fg"]), []).append((u, x["ratio"], x["txt"]))
                for x in res["islands"]: agg_i.setdefault((x["tag"], x["cls"], x["bg"]), []).append((u, x["w"], x["h"]))
            except Exception as e: print("  skip", u, str(e).split("\n")[0][:80])
        # sample components on the first page that works
        pg.goto(BASE + ("/platform/dashboard" if role == "platform" else "/dashboard")); pg.evaluate(f"document.documentElement.setAttribute('data-bs-theme','{THEME}')")
        pg.evaluate(SAMPLE); pg.wait_for_timeout(200); sm = pg.evaluate(JS.replace("document.querySelectorAll('body *')", "document.querySelectorAll('#__sample, #__sample *')").replace("el.closest(EXEMPT)", "false"), THEME)
        print(f"== {role} [{THEME}]: {n} pages audited; text issues {len(agg_t)}; light panels/controls {len(agg_i)}; sample-component issues {len(sm['text'])+len(sm['islands'])}")
        for k, v in sorted(agg_t.items(), key=lambda kv: -len(kv[1]))[:14]: print("   TEXT ", k, "x%d" % len(v), v[0])
        for k, v in sorted(agg_i.items(), key=lambda kv: -len(kv[1]))[:14]: print("   LIGHT", k, "x%d" % len(v), v[0])
        for x in sm["text"]: print("   SAMPLE-TEXT", x)
        for x in sm["islands"]: print("   SAMPLE-LIGHT", x)
        problems += len(agg_t) + len(agg_i) + len(sm["text"]) + len(sm["islands"]); ctx.close()
    b.close()
print("TOTAL ISSUES:", problems); sys.exit(1 if problems else 0)
