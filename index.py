# =====================================================================
#  RDX KING — VAHAN API CONTROL PANEL  v4.0 COMPLETE
#  Telegram @itzrdxking | Join RDXBIO2
#  Features: API keys, upgrades, expiry, rotation, cron, CSV export,
#            Telegram webhooks, audit log, analytics, theme toggle,
#            status page, Swagger docs
# =====================================================================
from flask import (Flask, request, jsonify, render_template_string,
                   session, redirect, url_for, Response)
from flask_caching import Cache
import requests, re, time, logging, os, random, secrets, hashlib, json, csv, io
from datetime import datetime, timedelta
from functools import wraps
from collections import defaultdict

app = Flask(__name__)
app.config['JSON_AS_ASCII'] = False
app.secret_key = os.environ.get("ADMIN_SECRET", secrets.token_hex(32))
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# =====================================================================
#  REDIS
# =====================================================================
REDIS_URL = os.environ.get("UPSTASH_REDIS_URL")
if REDIS_URL:
    import redis as _redis
    r = _redis.from_url(REDIS_URL, decode_responses=True)
    logger.info("Redis connected")
else:
    r = None
    _mem = defaultdict(dict)
    class _MemRedis:
        def get(self, k): return _mem[k].get("v")
        def set(self, k, v, ex=None): _mem[k] = {"v": v}
        def setex(self, k, t, v): _mem[k] = {"v": v}
        def delete(self, k): _mem.pop(k, None)
        def incr(self, k):
            c = int(_mem[k].get("v", 0)) + 1; _mem[k]["v"] = c; return c
        def expire(self, k, t): pass
        def keys(self, pat="*"):
            import fnmatch; return [k for k in _mem if fnmatch.fnmatch(k, pat)]
        def hset(self, n, k=None, v=None, mapping=None):
            _mem.setdefault(n, {}).setdefault("v", {})
            if mapping: _mem[n]["v"].update(mapping)
            elif k is not None: _mem[n]["v"][k] = v
        def hgetall(self, n): return dict(_mem.get(n, {}).get("v", {}))
        def hget(self, n, k): return _mem.get(n, {}).get("v", {}).get(k)
        def hdel(self, n, k): _mem.get(n, {}).get("v", {}).pop(k, None)
        def lpush(self, n, v):
            _mem.setdefault(n, {}).setdefault("v", [])
            _mem[n]["v"].insert(0, v)
        def ltrim(self, n, s, e):
            if n in _mem and isinstance(_mem[n]["v"], list):
                _mem[n]["v"] = _mem[n]["v"][s:e+1]
        def lrange(self, n, s, e):
            lst = _mem.get(n, {}).get("v", [])
            return lst[s:] if e == -1 else lst[s:e+1]
        def llen(self, n):
            return len(_mem.get(n, {}).get("v", []))
    r = _MemRedis()
    logger.warning("Using in-memory Redis (NOT for Vercel prod)")

cache = Cache(app, config={'CACHE_TYPE': 'SimpleCache', 'CACHE_DEFAULT_TIMEOUT': 3600})

# =====================================================================
#  SETTINGS
# =====================================================================
DEFAULT_SETTINGS = {
    "api_url":    "https://chass-id-info.princewebz.workers.dev/info?vehicle=",
    "timeout":    "8",
    "retries":    "2",
    "rate_min":   "20",
    "rate_5min":  "30",
    "block_hours": "24",
    "cookie_jsessionid":  "",
    "cookie_serverid_175": "",
    "cookie_serverid_135": "",
    "site_title": "RDX KING API",
    "brand_name": "RDX KING",
    "telegram":   "@itzrdxking",
    "join_link":  "RDXBIO2",
    "maintenance": "0",
    "default_key_days": "30",
}

def settings():
    s = dict(DEFAULT_SETTINGS)
    for k in DEFAULT_SETTINGS:
        v = r.hget("config", k)
        if v is not None: s[k] = v
    return s

def save_settings(patch: dict):
    for k, v in patch.items():
        if k in DEFAULT_SETTINGS:
            r.hset("config", k, str(v))

# =====================================================================
#  AUDIT LOG
# =====================================================================
def audit(action, detail=""):
    entry = json.dumps({
        "ts": datetime.utcnow().isoformat(),
        "action": action,
        "detail": detail,
        "by": session.get("admin", False) and "admin" or "system",
        "ip": request.remote_addr if request else ""
    })
    r.lpush("audit_log", entry)
    r.ltrim("audit_log", 0, 499)

# =====================================================================
#  TELEGRAM NOTIFY
# =====================================================================
def tg_notify(text: str):
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat = os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat: return
    try:
        requests.post(f"https://api.telegram.org/bot{token}/sendMessage",
                      json={"chat_id": chat, "text": text,
                            "parse_mode": "HTML", "disable_web_page_preview": True},
                      timeout=4)
    except Exception as e:
        logger.warning(f"tg: {e}")

# =====================================================================
#  API KEY HELPERS
# =====================================================================
def _hash(key): return hashlib.sha256(key.encode()).hexdigest()

PLAN_LIMITS = {"free": 100, "basic": 1000, "pro": 10000, "unlimited": 999999}

def create_key(label, plan="free", limit=100, notes="", days=None):
    raw = "rdx_" + secrets.token_urlsafe(24)
    kid = secrets.token_hex(8)
    if days is None:
        days = int(settings().get("default_key_days", 30))
    expires = ""
    if days and days > 0:
        expires = (datetime.utcnow() + timedelta(days=days)).isoformat()
    r.hset(f"apikey:{kid}", mapping={
        "hash": _hash(raw), "label": label, "plan": plan,
        "daily_limit": str(limit), "active": "1", "notes": notes,
        "created": datetime.utcnow().isoformat(),
        "expires_at": expires,
        "last_used": "", "total_requests": "0",
    })
    r.hset("apikey_index", kid, label)
    audit("key.create", f"{label} plan={plan} days={days}")
    tg_notify(f"🔑 <b>New API Key</b>\nLabel: <code>{label}</code>\nPlan: {plan}\nLimit: {limit}/day\nExpires: {expires[:10] if expires else 'never'}")
    return raw, kid

def lookup_key(raw):
    if not raw: return None
    h = _hash(raw)
    for kid in r.hgetall("apikey_index").keys():
        d = r.hgetall(f"apikey:{kid}")
        if d and d.get("hash") == h: return kid, d
    return None

def is_expired(d):
    exp = d.get("expires_at", "")
    if not exp: return False
    try:
        return datetime.fromisoformat(exp) < datetime.utcnow()
    except: return False

def today(kid): return f"usage:{kid}:{datetime.utcnow().strftime('%Y-%m-%d')}"

# =====================================================================
#  AUTH DECORATORS
# =====================================================================
def require_api_key(f):
    @wraps(f)
    def w(*a, **k):
        s = settings()
        if s["maintenance"] == "1":
            return jsonify({"error": "Maintenance mode", "brand": s["brand_name"],
                            "telegram": s["telegram"]}), 503
        raw = request.headers.get("X-API-Key") or request.args.get("api_key")
        found = lookup_key(raw)
        if not found:
            return jsonify({"error": "Invalid or missing API key",
                            "hint": "Pass X-API-Key header",
                            "brand": s["brand_name"], "telegram": s["telegram"]}), 401
        kid, d = found
        if is_expired(d):
            r.hset(f"apikey:{kid}", "active", "0")
            return jsonify({"error": "API key expired", "telegram": s["telegram"]}), 403
        if d.get("active") != "1":
            return jsonify({"error": "API key disabled", "telegram": s["telegram"]}), 403
        uk = today(kid)
        used = int(r.get(uk) or 0)
        lim = int(d.get("daily_limit", 100))
        if used >= lim:
            return jsonify({"error": "Daily quota exceeded",
                            "limit": lim, "used": used}), 429
        mk = f"rl:{kid}:{int(time.time()//60)}"
        if int(r.incr(mk)) == 1: r.expire(mk, 120)
        if int(r.get(mk)) > int(s["rate_min"]):
            return jsonify({"error": "Rate limit (per-minute)"}), 429
        r.incr(uk); r.expire(uk, 90000)
        r.hset(f"apikey:{kid}", "last_used", datetime.utcnow().isoformat())
        r.hset(f"apikey:{kid}", "total_requests",
               str(int(d.get("total_requests", 0)) + 1))
        an_key = f"analytics:{datetime.utcnow().strftime('%Y-%m-%d')}"
        r.incr(an_key); r.expire(an_key, 86400 * 8)
        request.api_key_id = kid
        return f(*a, **k)
    return w

def admin_required(f):
    @wraps(f)
    def w(*a, **k):
        if not session.get("admin"):
            if request.path.startswith("/admin/api"):
                return jsonify({"error": "Unauthorized"}), 401
            return redirect(url_for("admin_login"))
        return f(*a, **k)
    return w

# =====================================================================
#  SCRAPING
# =====================================================================
def extract_vs(t):
    for p in [r'name="javax\.faces\.ViewState"[^>]*value="([^"]+)"',
              r'ViewState:0">(.*?)</update>']:
        m = re.search(p, t, re.DOTALL)
        if m: return m.group(1).strip()
    return None

def extract_mobile(t):
    for m in re.findall(r'\b([6-9]\d{9})\b', t):
        if not m.startswith(('60', '70')): return m
    return None

def fetch_chassis(rc):
    s = settings()
    for _ in range(int(s["retries"])):
        try:
            resp = requests.get(s["api_url"] + rc, timeout=int(s["timeout"]),
                                headers={"User-Agent": "Mozilla/5.0"})
            d = resp.json()
            if d.get("statusCode") != 200: continue
            ch = d.get("response", {}).get("chassis", "")
            if not ch or ch == "N/A": continue
            return ch[-5:], d.get("response", {})
        except Exception as e:
            logger.error(f"chassis: {e}"); time.sleep(0.5)
    return None, None

def fetch_mobile(rc, last5):
    s = settings()
    try:
        ses = requests.Session()
        for name, val in [("JSESSIONID", s["cookie_jsessionid"]),
                          ("SERVERID_175", s["cookie_serverid_175"]),
                          ("SERVERID_135", s["cookie_serverid_135"])]:
            if val: ses.cookies.set(name, val)
        ses.headers.update({"User-Agent": "Mozilla/5.0"})
        r0 = ses.get("https://vahan.parivahan.gov.in/vahanservice/vahan/ui/statevalidation/homepage.xhtml",
                     timeout=int(s["timeout"]))
        vs = extract_vs(r0.text)
        if not vs: return None
        resp = ses.post("https://vahan.parivahan.gov.in/vahanservice/vahan/ui/balanceservice/form_reschedule_fitness.xhtml",
            headers={"Accept": "application/xml, text/xml, */*; q=0.01",
                     "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
                     "Faces-Request": "partial/ajax",
                     "X-Requested-With": "XMLHttpRequest",
                     "Origin": "https://vahan.parivahan.gov.in"},
            data={"javax.faces.partial.ajax": "true",
                  "javax.faces.source": "balanceFeesFine:validate_dtls",
                  "javax.faces.partial.execute": "@all",
                  "javax.faces.partial.render": "balanceFeesFine:auth_panel",
                  "balanceFeesFine:validate_dtls": "balanceFeesFine:validate_dtls",
                  "balanceFeesFine": "balanceFeesFine",
                  "balanceFeesFine:tf_reg_no": rc,
                  "balanceFeesFine:tf_chasis_no": last5,
                  "javax.faces.ViewState": vs},
            timeout=int(s["timeout"]))
        return extract_mobile(resp.text)
    except Exception as e:
        logger.error(f"mobile: {e}"); return None

# =====================================================================
#  PUBLIC API
# =====================================================================
@app.route("/info", methods=["GET"])
@require_api_key
def info():
    s = settings(); start = time.time()
    v = re.sub(r'[^A-Z0-9]', '', request.args.get("vehicle", "").strip().upper())
    if not v or len(v) < 4:
        return jsonify({"error": "Valid vehicle required"}), 400
    ck = f"veh_{v}"
    cached = cache.get(ck)
    if cached:
        cached["cached"] = True
        cached["response_time"] = round(time.time()-start, 2)
        cached["brand"] = s["brand_name"]; cached["telegram"] = s["telegram"]
        return jsonify(cached)
    last5, det = fetch_chassis(v)
    if not last5:
        return jsonify({"error": "Vehicle not found", "reg_no": v,
                        "brand": s["brand_name"], "telegram": s["telegram"],
                        "response_time": round(time.time()-start, 2)}), 404
    mob = fetch_mobile(v, last5)
    out = {
        "reg_no": v, "chassis": det.get("chassis"),
        "chassis_last5": last5, "engine": det.get("engine"),
        "mobile": mob or "Not Available", "mobile_found": bool(mob),
        "manufacturer": det.get("manufacturer"),
        "vehicle_model": det.get("vehicle"),
        "reg_date": det.get("regDate"), "fuel_type": det.get("fuelType"),
        "cubic_capacity": det.get("cubicCapacity"),
        "owner_name": det.get("owner"),
        "vehicle_class": det.get("vehicleClass"),
        "status": det.get("status"),
        "response_time": round(time.time()-start, 2),
        "cached": False, "brand": s["brand_name"],
        "telegram": s["telegram"], "join": s["join_link"],
    }
    cache.set(ck, out, timeout=3600 if mob else 300)
    return jsonify(out)

# =====================================================================
#  STATUS MIDDLEWARE
# =====================================================================
@app.before_request
def _status_middleware():
    if request.path == "/info" and request.method == "GET":
        r.incr(f"live:{int(time.time() // 60)}")
        request._status_start = time.time()

@app.after_request
def _status_after(resp):
    if request.path == "/info" and hasattr(request, "_status_start"):
        ms = (time.time() - request._status_start) * 1000
        r.lpush("latency_samples", str(int(ms)))
        r.ltrim("latency_samples", 0, 999)
    return resp

# =====================================================================
#  STATUS HELPERS
# =====================================================================
def record_uptime_beat(ok: bool):
    day = datetime.utcnow().strftime('%Y-%m-%d')
    hour = datetime.utcnow().strftime('%Y-%m-%dT%H')
    r.incr(f"uptime_total:{day}"); r.expire(f"uptime_total:{day}", 86400 * 31)
    if ok: r.incr(f"uptime:{day}"); r.expire(f"uptime:{day}", 86400 * 31)
    r.incr(f"hourly:{hour}")
    r.expire(f"hourly:{hour}", 86400 * 2)

def latency_percentiles():
    raw = r.lrange("latency_samples", 0, 999)
    if not raw: return {"p50": 0, "p95": 0, "p99": 0, "count": 0}
    vals = sorted(int(x) for x in raw)
    def pct(p):
        idx = int(len(vals) * p)
        return vals[min(idx, len(vals) - 1)]
    return {"p50": pct(0.50), "p95": pct(0.95), "p99": pct(0.99),
            "count": len(vals)}

def get_uptime_stats():
    out = {}
    for label, days in [("24h", 1), ("7d", 7), ("30d", 30)]:
        total = 0; ok = 0
        for i in range(days):
            d = (datetime.utcnow() - timedelta(days=i)).strftime('%Y-%m-%d')
            total += int(r.get(f"uptime_total:{d}") or 0)
            ok += int(r.get(f"uptime:{d}") or 0)
        out[label] = round((ok / total * 100) if total else 100.0, 2)
    return out

def get_live_requests():
    now = time.time()
    live_1min = int(r.get(f"live:{int(now // 60)}") or 0)
    live_5min = 0
    for i in range(5):
        live_5min += int(r.get(f"live:{int(now // 60) - i}") or 0)
    today_total = int(r.get(f"analytics:{datetime.utcnow().strftime('%Y-%m-%d')}") or 0)
    return {"1min": live_1min, "5min": live_5min, "today": today_total}

def check_api_health():
    ck = "health_ping_cache"
    cached = cache.get(ck)
    if cached is not None: return cached
    try:
        s = settings()
        start = time.time()
        resp = requests.get(s["api_url"] + "DL9C0001", timeout=4,
                            headers={"User-Agent": "RDX-HealthCheck"})
        elapsed = round((time.time() - start) * 1000)
        ok = resp.status_code == 200
        result = {"ok": ok, "latency_ms": elapsed,
                  "checked_at": datetime.utcnow().isoformat()}
    except Exception as e:
        result = {"ok": False, "latency_ms": None,
                  "checked_at": datetime.utcnow().isoformat(),
                  "error": str(e)[:100]}
    cache.set(ck, result, timeout=60)
    return result

# =====================================================================
#  HEALTH + STATUS + ROOT
# =====================================================================
@app.route("/health")
def health():
    record_uptime_beat(True)
    return jsonify({"status": "ok", "brand": settings()["brand_name"],
                    "time": datetime.utcnow().isoformat(),
                    "redis": bool(REDIS_URL)})

@app.route("/")
def root():
    s = settings()
    return Response(f"""<html><head><title>{s['site_title']}</title>
<style>body{{font-family:system-ui;background:#0a0a0a;color:#eee;
display:grid;place-items:center;height:100vh;margin:0;text-align:center}}
h1{{font-size:48px;background:linear-gradient(90deg,#f59e0b,#ef4444,#8b5cf6);
-webkit-background-clip:text;-webkit-text-fill-color:transparent}}
a{{color:#f59e0b}}code{{background:#1a1a1a;padding:3px 8px;border-radius:4px}}
.links{{margin-top:24px;display:flex;gap:16px;justify-content:center;flex-wrap:wrap}}
.links a{{background:#1a1a1a;padding:10px 18px;border-radius:8px;text-decoration:none}}
</style></head><body><div><h1>👑 {s['brand_name']}</h1>
<p>VAHAN Vehicle Info API</p>
<p>Telegram: <a href="https://t.me/{s['telegram'].lstrip('@')}">{s['telegram']}</a>
&nbsp;|&nbsp; Join: <b>{s['join_link']}</b></p>
<p style="margin-top:30px"><code>GET /info?vehicle=DL9C0001</code><br>
Header: <code>X-API-Key: rdx_...</code></p>
<div class="links">
<a href="/docs">📚 API Docs</a>
<a href="/status">📊 Status</a>
<a href="/admin/login">🔐 Admin</a>
</div>
</div></body></html>""", mimetype="text/html")

@app.route("/status")
def status_page():
    s = settings()
    html = (STATUS_HTML
            .replace("__BRAND__", s["brand_name"])
            .replace("__TG__", s["telegram"].lstrip('@'))
            .replace("__TGCLEAN__", s["telegram"].lstrip('@'))
            .replace("__JOIN__", s["join_link"]))
    return Response(html, mimetype="text/html")

@app.route("/status.json")
def status_json():
    keys = r.hgetall("apikey_index").keys()
    active = 0
    for kid in keys:
        d = r.hgetall(f"apikey:{kid}")
        if d and d.get("active") == "1" and not is_expired(d):
            active += 1
    hourly = []
    for i in range(23, -1, -1):
        h = (datetime.utcnow() - timedelta(hours=i)).strftime('%Y-%m-%dT%H')
        hourly.append({"hour": h, "count": int(r.get(f"hourly:{h}") or 0)})
    return jsonify({
        "api_health": check_api_health(),
        "live": get_live_requests(),
        "latency": latency_percentiles(),
        "uptime": get_uptime_stats(),
        "hourly": hourly,
        "active_keys": active,
        "total_keys": len(keys),
        "brand": settings()["brand_name"],
        "time": datetime.utcnow().isoformat(),
    })

# =====================================================================
#  LOGIN
# =====================================================================
LOGIN_HTML = """
<!DOCTYPE html><html><head><title>RDX KING — Login</title>
<link href="https://fonts.googleapis.com/css2?family=Orbitron:wght@700;900&family=Inter:wght@400;600;700&display=swap" rel="stylesheet">
<style>
*{box-sizing:border-box;margin:0;padding:0}
body{font-family:'Inter',sans-serif;background:#0a0a0f;color:#e2e8f0;
display:grid;place-items:center;height:100vh;overflow:hidden}
body::before{content:'';position:fixed;inset:0;
background:radial-gradient(circle at 20% 30%,rgba(245,158,11,.15),transparent 50%),
radial-gradient(circle at 80% 70%,rgba(139,92,246,.15),transparent 50%);
animation:shift 15s ease-in-out infinite alternate}
@keyframes shift{100%{transform:scale(1.2) rotate(5deg)}}
.card{position:relative;background:rgba(15,15,25,.85);backdrop-filter:blur(20px);
border:1px solid rgba(245,158,11,.3);border-radius:20px;padding:48px 40px;
width:380px;box-shadow:0 20px 60px rgba(0,0,0,.7),0 0 60px rgba(245,158,11,.15)}
.logo{font-family:'Orbitron',sans-serif;font-size:32px;font-weight:900;text-align:center;
background:linear-gradient(135deg,#f59e0b,#ef4444,#8b5cf6);
-webkit-background-clip:text;-webkit-text-fill-color:transparent;
letter-spacing:2px;margin-bottom:8px}
.sub{text-align:center;color:#64748b;font-size:12px;letter-spacing:3px;
text-transform:uppercase;margin-bottom:36px}
label{display:block;font-size:12px;color:#94a3b8;margin-bottom:6px;
text-transform:uppercase;letter-spacing:1px;font-weight:600}
input{width:100%;padding:13px 16px;margin-bottom:20px;background:#0a0a0f;
border:1px solid #1e293b;color:#fff;border-radius:10px;font-size:14px}
input:focus{outline:none;border-color:#f59e0b;box-shadow:0 0 0 3px rgba(245,158,11,.15)}
button{width:100%;padding:14px;background:linear-gradient(135deg,#f59e0b,#ef4444);
color:#000;border:0;border-radius:10px;cursor:pointer;font-weight:700;font-size:14px;
letter-spacing:1px;text-transform:uppercase}
button:hover{transform:translateY(-2px);box-shadow:0 8px 25px rgba(245,158,11,.4)}
.err{background:rgba(239,68,68,.15);border:1px solid rgba(239,68,68,.4);
color:#fca5a5;padding:12px;border-radius:8px;font-size:13px;margin-bottom:20px;text-align:center}
.foot{text-align:center;margin-top:28px;font-size:12px;color:#475569}
.foot a{color:#f59e0b;text-decoration:none;font-weight:600}
</style></head><body><div class="card">
<div class="logo">👑 RDX KING</div><div class="sub">Control Panel</div>{{ERR}}
<form method="POST">
<label>Username</label><input name="username" placeholder="admin" required>
<label>Password</label><input name="password" type="password" placeholder="••••••••" required>
<button type="submit">🔐 Access Panel</button></form>
<div class="foot">Telegram: <a href="https://t.me/itzrdxking">@itzrdxking</a> · Join: <b>RDXBIO2</b></div>
</div></body></html>
"""

@app.route("/admin/login", methods=["GET", "POST"])
def admin_login():
    if request.method == "POST":
        if (request.form.get("username") == os.environ.get("ADMIN_USERNAME") and
            request.form.get("password") == os.environ.get("ADMIN_PASSWORD")):
            session["admin"] = True
            audit("admin.login", request.remote_addr or "")
            return redirect(url_for("admin_dashboard"))
        return render_template_string(LOGIN_HTML,
            ERR='<div class="err">❌ Invalid credentials</div>')
    return render_template_string(LOGIN_HTML, ERR="")

@app.route("/admin/logout")
def admin_logout():
    session.pop("admin", None)
    return redirect(url_for("admin_login"))

# =====================================================================
#  STATUS PAGE HTML (placed before dashboard for readability)
# =====================================================================
STATUS_HTML = r"""
<!DOCTYPE html><html><head><title>__BRAND__ — Status</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<link href="https://fonts.googleapis.com/css2?family=Orbitron:wght@700;900&family=Inter:wght@400;500;600;700&family=JetBrains+Mono:wght@500&display=swap" rel="stylesheet">
<style>
:root{--bg:#0a0a0f;--panel:#0f0f19;--border:#1e293b;--text:#e2e8f0;--muted:#94a3b8;
--dim:#64748b;--accent:#f59e0b;--accent2:#ef4444;--accent3:#8b5cf6;
--ok:#10b981;--warn:#f59e0b;--err:#ef4444}
[data-theme="light"]{--bg:#f1f5f9;--panel:#fff;--border:#e2e8f0;--text:#0f172a;
--muted:#475569;--dim:#94a3b8}
*{box-sizing:border-box;margin:0;padding:0}
body{font-family:'Inter',sans-serif;background:var(--bg);color:var(--text);
min-height:100vh;transition:background .3s,color .3s}
body::before{content:'';position:fixed;inset:0;
background:radial-gradient(circle at 10% 0%,rgba(245,158,11,.08),transparent 40%),
radial-gradient(circle at 90% 100%,rgba(139,92,246,.08),transparent 40%);
pointer-events:none;z-index:0}
header{background:var(--panel);border-bottom:1px solid var(--border);
padding:16px 28px;display:flex;justify-content:space-between;align-items:center;
position:sticky;top:0;z-index:100}
.brand{font-family:'Orbitron',sans-serif;font-size:20px;font-weight:900;
background:linear-gradient(135deg,var(--accent),var(--accent2),var(--accent3));
-webkit-background-clip:text;-webkit-text-fill-color:transparent;letter-spacing:2px}
.top-links{display:flex;gap:14px;align-items:center;font-size:13px}
.top-links a{color:var(--muted);text-decoration:none}
.top-links a:hover{color:var(--accent)}
.icon-btn{background:var(--border);border:0;color:var(--text);padding:8px 12px;
border-radius:8px;cursor:pointer;font-size:14px}
.wrap{max-width:1100px;margin:0 auto;padding:28px;position:relative;z-index:1}
.hero{text-align:center;padding:30px 0 20px}
.hero h1{font-family:'Orbitron',sans-serif;font-size:38px;font-weight:900;
background:linear-gradient(135deg,var(--accent),var(--accent2),var(--accent3));
-webkit-background-clip:text;-webkit-text-fill-color:transparent;letter-spacing:3px}
.hero .sub{color:var(--muted);font-size:14px;margin-top:8px}
.status-badge{display:inline-flex;align-items:center;gap:10px;
padding:14px 28px;border-radius:50px;font-weight:700;font-size:16px;
margin-top:20px;letter-spacing:.5px;
background:linear-gradient(135deg,rgba(16,185,129,.15),rgba(16,185,129,.05));
border:1px solid rgba(16,185,129,.4);color:#6ee7b7}
.status-badge.down{background:linear-gradient(135deg,rgba(239,68,68,.15),rgba(239,68,68,.05));
border-color:rgba(239,68,68,.4);color:#fca5a5}
.pulse{width:14px;height:14px;border-radius:50%;background:var(--ok);
box-shadow:0 0 0 0 rgba(16,185,129,.7);animation:pulse 2s infinite}
@keyframes pulse{0%{box-shadow:0 0 0 0 rgba(16,185,129,.7)}
70%{box-shadow:0 0 0 14px rgba(16,185,129,0)}100%{box-shadow:0 0 0 0 rgba(16,185,129,0)}}
.status-badge.down .pulse{background:var(--err);animation:pulseErr 2s infinite}
@keyframes pulseErr{0%{box-shadow:0 0 0 0 rgba(239,68,68,.7)}
70%{box-shadow:0 0 0 14px rgba(239,68,68,0)}100%{box-shadow:0 0 0 0 rgba(239,68,68,0)}}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));
gap:16px;margin-top:28px}
.card{background:var(--panel);border:1px solid var(--border);border-radius:14px;
padding:22px;transition:transform .2s}
.card:hover{transform:translateY(-3px);border-color:rgba(245,158,11,.3)}
.card .lbl{font-size:11px;color:var(--muted);text-transform:uppercase;
letter-spacing:1.5px;font-weight:700;margin-bottom:10px}
.card .val{font-family:'Orbitron',sans-serif;font-size:30px;font-weight:700;
background:linear-gradient(135deg,var(--accent),var(--accent2));
-webkit-background-clip:text;-webkit-text-fill-color:transparent;line-height:1}
.card .unit{font-size:14px;color:var(--dim);margin-left:4px}
.card .sub{font-size:12px;color:var(--dim);margin-top:8px}
.section-title{font-size:16px;color:var(--text);margin:32px 0 14px;
display:flex;align-items:center;gap:10px;font-weight:600}
.chart-wrap{background:var(--panel);border:1px solid var(--border);
border-radius:14px;padding:22px}
.chart{display:flex;align-items:flex-end;height:140px;gap:4px}
.bar{flex:1;background:linear-gradient(180deg,var(--accent),var(--accent2));
border-radius:3px 3px 0 0;min-height:4px;transition:all .3s;position:relative;cursor:pointer}
.bar:hover{filter:brightness(1.3)}
.bar:hover::after{content:attr(data-v);position:absolute;top:-28px;left:50%;
transform:translateX(-50%);background:var(--panel);padding:4px 10px;
border-radius:6px;font-size:11px;border:1px solid var(--accent);white-space:nowrap;z-index:10}
.chart-labels{display:flex;gap:4px;margin-top:8px}
.chart-lbl{flex:1;text-align:center;font-size:9px;color:var(--dim)}
.uptime-row{display:flex;justify-content:space-between;align-items:center;
padding:14px 0;border-bottom:1px solid var(--border)}
.uptime-row:last-child{border:0}
.uptime-lbl{font-weight:600;font-size:14px;color:var(--text)}
.uptime-bar{flex:1;height:8px;background:var(--border);border-radius:10px;
overflow:hidden;margin:0 20px}
.uptime-fill{height:100%;border-radius:10px;transition:width .6s}
.uptime-pct{font-family:'JetBrains Mono',monospace;font-weight:700;
font-size:16px;min-width:70px;text-align:right}
.foot{text-align:center;padding:40px 0 20px;color:var(--dim);font-size:13px}
.foot a{color:var(--accent);text-decoration:none;font-weight:600}
.refresh-hint{text-align:center;color:var(--dim);font-size:11px;margin-top:12px;
font-family:'JetBrains Mono',monospace}
@keyframes fadeIn{from{opacity:0;transform:translateY(10px)}to{opacity:1;transform:none}}
.fade{animation:fadeIn .5s}
</style></head><body>
<header>
  <div class="brand">👑 __BRAND__</div>
  <div class="top-links">
    <a href="/">🏠 Home</a>
    <a href="/docs">📚 Docs</a>
    <a href="https://t.me/__TG__" target="_blank">📱 Telegram</a>
    <button class="icon-btn" onclick="toggleTheme()" id="theme-btn">🌙</button>
  </div>
</header>
<div class="wrap">
  <div class="hero fade">
    <h1>__BRAND__ STATUS</h1>
    <div class="sub">Real-time availability · Vehicle Info API</div>
    <div class="status-badge" id="status-badge">
      <span class="pulse"></span>
      <span id="status-text">Checking...</span>
    </div>
  </div>
  <div class="grid fade" id="live-grid"></div>
  <div class="section-title">📈 Last 24 Hours</div>
  <div class="chart-wrap fade">
    <div class="chart" id="hourly-chart"></div>
    <div class="chart-labels" id="hourly-labels"></div>
  </div>
  <div class="section-title">⏱️ Uptime</div>
  <div class="card fade">
    <div id="uptime-rows"></div>
  </div>
  <div class="refresh-hint">Auto-refresh every 30s · <span id="last-update">—</span></div>
  <div class="foot">👑 __BRAND__ · <a href="https://t.me/__TG__">@__TGCLEAN__</a> · Join <b>__JOIN__</b></div>
</div>
<script>
function toggleTheme() {
  const cur = document.documentElement.getAttribute('data-theme');
  const next = cur === 'light' ? 'dark' : 'light';
  document.documentElement.setAttribute('data-theme', next);
  localStorage.setItem('theme', next);
  document.getElementById('theme-btn').textContent = next === 'light' ? '☀️' : '🌙';
}
(function(){const t=localStorage.getItem('theme')||'dark';
document.documentElement.setAttribute('data-theme',t);
document.getElementById('theme-btn').textContent=t==='light'?'☀️':'🌙';})();

async function refresh() {
  try {
    const res = await fetch('/status.json');
    const d = await res.json();
    const badge = document.getElementById('status-badge');
    const txt = document.getElementById('status-text');
    if (d.api_health.ok) {
      badge.className = 'status-badge';
      txt.textContent = `All Systems Operational · ${d.api_health.latency_ms}ms`;
    } else {
      badge.className = 'status-badge down';
      txt.textContent = 'Service Disrupted';
    }
    document.getElementById('live-grid').innerHTML = `
      <div class="card"><div class="lbl">⚡ Live Requests</div>
        <div class="val">${d.live['1min']}<span class="unit">/min</span></div>
        <div class="sub">5min: ${d.live['5min']} · Today: ${d.live.today.toLocaleString()}</div></div>
      <div class="card"><div class="lbl">🎯 Response Time</div>
        <div class="val">${d.latency.p50}<span class="unit">ms</span></div>
        <div class="sub">p95: ${d.latency.p95}ms · p99: ${d.latency.p99}ms</div></div>
      <div class="card"><div class="lbl">🔑 Active Keys</div>
        <div class="val">${d.active_keys}</div>
        <div class="sub">Total keys: ${d.total_keys}</div></div>
      <div class="card"><div class="lbl">💚 Uptime 30d</div>
        <div class="val">${d.uptime['30d']}<span class="unit">%</span></div>
        <div class="sub">24h: ${d.uptime['24h']}% · 7d: ${d.uptime['7d']}%</div></div>
    `;
    const chart = document.getElementById('hourly-chart');
    const labels = document.getElementById('hourly-labels');
    const max = Math.max(1, ...d.hourly.map(x => x.count));
    chart.innerHTML = d.hourly.map(x => 
      `<div class="bar" data-v="${x.count} req" style="height:${Math.max(4,(x.count/max)*100)}%"></div>`
    ).join('');
    labels.innerHTML = d.hourly.map((x, i) => 
      `<div class="chart-lbl">${i % 4 === 0 ? x.hour.slice(11) : ''}</div>`
    ).join('');
    document.getElementById('uptime-rows').innerHTML = ['24h','7d','30d'].map(k => {
      const pct = d.uptime[k];
      const color = pct >= 99 ? 'var(--ok)' : pct >= 95 ? 'var(--warn)' : 'var(--err)';
      return `<div class="uptime-row">
        <div class="uptime-lbl">Last ${k}</div>
        <div class="uptime-bar"><div class="uptime-fill" style="width:${pct}%;background:${color}"></div></div>
        <div class="uptime-pct" style="color:${color}">${pct}%</div>
      </div>`;
    }).join('');
    document.getElementById('last-update').textContent = 'updated ' + new Date().toLocaleTimeString();
  } catch(e) {
    document.getElementById('status-text').textContent = 'Connection error';
    document.getElementById('status-badge').className = 'status-badge down';
  }
}
refresh();
setInterval(refresh, 30000);
</script></body></html>
"""

# =====================================================================
#  DASHBOARD HTML (admin panel)
# =====================================================================
DASHBOARD_HTML = r"""
<!DOCTYPE html><html><head><title>RDX KING — Control Panel</title>
<link href="https://fonts.googleapis.com/css2?family=Orbitron:wght@700;900&family=Inter:wght@400;500;600;700&family=JetBrains+Mono:wght@500&display=swap" rel="stylesheet">
<style>
:root{--bg:#0a0a0f;--panel:#0f0f19;--border:#1e293b;--text:#e2e8f0;--muted:#94a3b8;
--dim:#64748b;--accent:#f59e0b;--accent2:#ef4444;--accent3:#8b5cf6;--ok:#10b981}
[data-theme="light"]{--bg:#f1f5f9;--panel:#ffffff;--border:#e2e8f0;--text:#0f172a;
--muted:#475569;--dim:#94a3b8}
*{box-sizing:border-box;margin:0;padding:0}
body{font-family:'Inter',sans-serif;background:var(--bg);color:var(--text);min-height:100vh;transition:background .3s,color .3s}
body::before{content:'';position:fixed;inset:0;
background:radial-gradient(circle at 10% 0%,rgba(245,158,11,.08),transparent 40%),
radial-gradient(circle at 90% 100%,rgba(139,92,246,.08),transparent 40%);pointer-events:none;z-index:0}
header{background:var(--panel);border-bottom:1px solid var(--border);padding:16px 28px;
display:flex;justify-content:space-between;align-items:center;position:sticky;top:0;z-index:100}
.brand{font-family:'Orbitron',sans-serif;font-size:20px;font-weight:900;
background:linear-gradient(135deg,var(--accent),var(--accent2),var(--accent3));
-webkit-background-clip:text;-webkit-text-fill-color:transparent;letter-spacing:2px}
.top-links{display:flex;gap:14px;align-items:center;font-size:13px}
.top-links a{color:var(--muted);text-decoration:none}
.top-links a:hover{color:var(--accent)}
.icon-btn{background:var(--border);border:0;color:var(--text);padding:8px 12px;
border-radius:8px;cursor:pointer;font-size:14px}
.icon-btn:hover{background:var(--dim);color:#fff}
.logout-btn{background:rgba(239,68,68,.15);border:1px solid rgba(239,68,68,.4);
color:#fca5a5;padding:8px 14px;border-radius:8px;text-decoration:none;font-weight:600;font-size:12px}
.wrap{max-width:1400px;margin:0 auto;padding:24px 28px;position:relative;z-index:1}
.tabs{display:flex;gap:6px;margin-bottom:22px;flex-wrap:wrap}
.tab{padding:10px 18px;background:var(--panel);border:1px solid var(--border);
color:var(--muted);border-radius:10px;cursor:pointer;font-weight:600;font-size:13px}
.tab:hover{color:var(--accent);border-color:rgba(245,158,11,.4)}
.tab.active{background:linear-gradient(135deg,rgba(245,158,11,.15),rgba(239,68,68,.1));
border-color:var(--accent);color:var(--accent)}
.panel{background:var(--panel);border:1px solid var(--border);border-radius:14px;
padding:26px;margin-bottom:18px;display:none}
.panel.active{display:block;animation:fadeIn .3s}
@keyframes fadeIn{from{opacity:0;transform:translateY(8px)}to{opacity:1;transform:none}}
.panel h2{font-size:18px;margin-bottom:4px;
background:linear-gradient(90deg,var(--accent),var(--accent2));
-webkit-background-clip:text;-webkit-text-fill-color:transparent;
display:flex;align-items:center;gap:8px}
.panel .desc{color:var(--dim);font-size:12px;margin-bottom:20px}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(240px,1fr));gap:14px}
.field{display:flex;flex-direction:column;gap:5px}
.field label{font-size:11px;color:var(--muted);text-transform:uppercase;
letter-spacing:1px;font-weight:700}
.field input,.field select,.field textarea{padding:10px 13px;background:var(--bg);
border:1px solid var(--border);color:var(--text);border-radius:8px;font-size:13px;
font-family:'JetBrains Mono',monospace}
.field input:focus,.field select:focus{outline:none;border-color:var(--accent);
box-shadow:0 0 0 3px rgba(245,158,11,.15)}
.btn{padding:10px 18px;border:0;border-radius:8px;font-weight:700;font-size:13px;
cursor:pointer;font-family:'Inter',sans-serif;transition:all .2s;text-decoration:none;
display:inline-block}
.btn-primary{background:linear-gradient(135deg,var(--accent),var(--accent2));color:#000}
.btn-primary:hover{transform:translateY(-2px);box-shadow:0 8px 25px rgba(245,158,11,.4)}
.btn-ghost{background:rgba(245,158,11,.1);border:1px solid rgba(245,158,11,.3);color:var(--accent)}
.btn-ghost:hover{background:rgba(245,158,11,.2)}
.btn-danger{background:rgba(239,68,68,.15);border:1px solid rgba(239,68,68,.4);color:#fca5a5}
.btn-danger:hover{background:rgba(239,68,68,.3)}
.btn-sm{padding:5px 10px;font-size:11px}
table{width:100%;border-collapse:collapse;font-size:13px;margin-top:8px}
th{text-align:left;padding:11px 8px;color:var(--dim);font-size:11px;
text-transform:uppercase;letter-spacing:1px;font-weight:700;
border-bottom:1px solid var(--border);cursor:pointer;user-select:none}
th:hover{color:var(--accent)}
td{padding:12px 8px;border-bottom:1px solid rgba(30,41,59,.5)}
tr:hover td{background:rgba(245,158,11,.03)}
.k-id{font-family:'JetBrains Mono',monospace;font-size:11px;color:var(--dim)}
.k-label{font-weight:600}
.badge{padding:3px 9px;border-radius:20px;font-size:10px;font-weight:700;
text-transform:uppercase;display:inline-block}
.b-on{background:rgba(16,185,129,.15);color:#6ee7b7;border:1px solid rgba(16,185,129,.3)}
.b-off{background:rgba(239,68,68,.15);color:#fca5a5;border:1px solid rgba(239,68,68,.3)}
.b-plan{background:rgba(139,92,246,.15);color:#c4b5fd;border:1px solid rgba(139,92,246,.3)}
.b-exp{background:rgba(239,68,68,.15);color:#fca5a5;border:1px solid rgba(239,68,68,.3)}
.usage-bar{width:80px;height:5px;background:var(--border);border-radius:10px;
overflow:hidden;display:inline-block;vertical-align:middle;margin-right:6px}
.usage-fill{height:100%;border-radius:10px}
.usage-ok{background:linear-gradient(90deg,#10b981,#34d399)}
.usage-warn{background:linear-gradient(90deg,#f59e0b,#fbbf24)}
.usage-full{background:linear-gradient(90deg,#ef4444,#f87171)}
.newkey{background:linear-gradient(135deg,rgba(16,185,129,.1),rgba(16,185,129,.05));
border:1px solid rgba(16,185,129,.4);border-radius:12px;padding:18px;
margin-top:14px;font-family:'JetBrains Mono',monospace;font-size:13px;
word-break:break-all;color:#6ee7b7;position:relative}
.newkey .close-x{position:absolute;top:8px;right:12px;cursor:pointer;font-size:18px}
.stat-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:14px;margin-bottom:20px}
.stat{background:linear-gradient(135deg,rgba(245,158,11,.08),rgba(239,68,68,.03));
border:1px solid rgba(245,158,11,.2);border-radius:12px;padding:16px}
.stat .lbl{font-size:11px;color:var(--muted);text-transform:uppercase;
letter-spacing:1px;font-weight:700;margin-bottom:4px}
.stat .val{font-family:'Orbitron',sans-serif;font-size:24px;font-weight:700;
background:linear-gradient(135deg,var(--accent),var(--accent2));
-webkit-background-clip:text;-webkit-text-fill-color:transparent}
.toast{position:fixed;bottom:22px;right:22px;background:rgba(16,185,129,.95);
color:#fff;padding:13px 20px;border-radius:10px;font-weight:600;font-size:13px;
box-shadow:0 8px 30px rgba(0,0,0,.5);transform:translateX(400px);
transition:transform .3s;z-index:9999}
.toast.show{transform:translateX(0)}
.toast.err{background:rgba(239,68,68,.95)}
.tele{text-align:center;padding:18px 0 8px;color:var(--dim);font-size:12px}
.tele a{color:var(--accent);text-decoration:none;font-weight:600}
.row{display:flex;gap:10px;flex-wrap:wrap;align-items:center;margin-top:14px}
.search-bar{display:flex;gap:10px;margin-bottom:14px;flex-wrap:wrap}
.search-bar input{flex:1;min-width:200px;padding:10px 14px;background:var(--bg);
border:1px solid var(--border);color:var(--text);border-radius:8px;font-size:13px}
.search-bar input:focus{outline:none;border-color:var(--accent)}
.checkbox-col{width:24px}
.audit-row{padding:10px;border-bottom:1px solid var(--border);font-size:12px;
display:flex;gap:12px;align-items:flex-start}
.audit-row .ts{color:var(--dim);font-family:'JetBrains Mono',monospace;min-width:140px}
.audit-row .act{color:var(--accent);font-weight:600;min-width:110px}
.chart{display:flex;align-items:flex-end;height:150px;gap:8px;padding:16px;
background:var(--bg);border-radius:10px;margin-top:14px}
.bar{flex:1;background:linear-gradient(180deg,var(--accent),var(--accent2));
border-radius:6px 6px 0 0;min-height:4px;position:relative}
.bar:hover::after{content:attr(data-v);position:absolute;top:-22px;left:50%;
transform:translateX(-50%);background:var(--panel);padding:3px 8px;border-radius:4px;
font-size:11px;border:1px solid var(--accent)}
.bar-lbl{text-align:center;font-size:10px;color:var(--dim);margin-top:6px}
</style></head><body>
<header>
  <div class="brand">👑 RDX KING</div>
  <div class="top-links">
    <a href="/docs" target="_blank">📚 Docs</a>
    <a href="/status" target="_blank">📊 Status</a>
    <a href="https://t.me/itzrdxking" target="_blank">📱 Telegram</a>
    <button class="icon-btn" onclick="toggleTheme()" id="theme-btn">🌙</button>
    <a href="/admin/logout" class="logout-btn">Logout</a>
  </div>
</header>
<div class="wrap">
  <div class="tabs">
    <div class="tab active" onclick="switchTab('keys',this)">🔑 Keys</div>
    <div class="tab" onclick="switchTab('config',this)">⚙️ Config</div>
    <div class="tab" onclick="switchTab('branding',this)">🎨 Branding</div>
    <div class="tab" onclick="switchTab('tester',this)">🧪 Tester</div>
    <div class="tab" onclick="switchTab('stats',this)">📊 Stats</div>
    <div class="tab" onclick="switchTab('audit',this)">📜 Audit</div>
    <div class="tab" onclick="switchTab('pages',this)">🌐 Pages</div>
  </div>

  <div class="panel active" id="p-keys">
    <h2>🔑 API Keys</h2>
    <div class="desc">Create, upgrade, rotate, disable, export keys.</div>
    <div class="grid">
      <div class="field"><label>Label</label>
        <input id="k-label" placeholder="client-name"></div>
      <div class="field"><label>Plan</label>
        <select id="k-plan" onchange="syncPlanLimit()">
          <option value="free">Free — 100/day</option>
          <option value="basic">Basic — 1,000/day</option>
          <option value="pro">Pro — 10,000/day</option>
          <option value="unlimited">Unlimited</option>
        </select></div>
      <div class="field"><label>Daily Limit</label>
        <input id="k-limit" type="number" value="100"></div>
      <div class="field"><label>Expires in days (0 = never)</label>
        <input id="k-days" type="number" value="30"></div>
      <div class="field"><label>Notes</label>
        <input id="k-notes" placeholder="optional"></div>
    </div>
    <div class="row">
      <button class="btn btn-primary" onclick="createKey()">➕ Generate Key</button>
      <button class="btn btn-ghost" onclick="exportCSV()">📥 Export CSV</button>
      <button class="btn btn-ghost" onclick="loadKeys()">🔄 Refresh</button>
    </div>
    <div id="newkey-box"></div>
    <div class="search-bar" style="margin-top:18px">
      <input id="search" placeholder="🔍 Search by label or id..." oninput="renderKeys()">
      <select id="filter-status" onchange="renderKeys()" style="padding:10px 14px;
        background:var(--bg);border:1px solid var(--border);color:var(--text);
        border-radius:8px;font-size:13px">
        <option value="">All Status</option>
        <option value="active">Active</option>
        <option value="disabled">Disabled</option>
        <option value="expired">Expired</option>
      </select>
      <button class="btn btn-danger btn-sm" onclick="bulkDelete()">🗑 Delete Selected</button>
    </div>
    <table>
      <thead><tr>
        <th class="checkbox-col"><input type="checkbox" id="sel-all" onchange="toggleAll(this)"></th>
        <th onclick="sortBy('label')">Label ↕</th>
        <th onclick="sortBy('plan')">Plan ↕</th>
        <th onclick="sortBy('active')">Status ↕</th>
        <th onclick="sortBy('used_today')">Usage ↕</th>
        <th onclick="sortBy('expires_at')">Expires ↕</th>
        <th onclick="sortBy('total_requests')">Total ↕</th>
        <th>Actions</th>
      </tr></thead>
      <tbody id="keys-rows"></tbody>
    </table>
  </div>

  <div class="panel" id="p-config">
    <h2>⚙️ Configuration</h2>
    <div class="desc">Change everything from panel — no redeploy.</div>
    <div class="grid">
      <div class="field"><label>Vehicle API URL</label><input id="c-api_url"></div>
      <div class="field"><label>Timeout (s)</label><input id="c-timeout" type="number"></div>
      <div class="field"><label>Retries</label><input id="c-retries" type="number"></div>
      <div class="field"><label>Rate / min</label><input id="c-rate_min" type="number"></div>
      <div class="field"><label>Rate / 5min</label><input id="c-rate_5min" type="number"></div>
      <div class="field"><label>Block Hours</label><input id="c-block_hours" type="number"></div>
      <div class="field"><label>Default Key Days</label><input id="c-default_key_days" type="number"></div>
      <div class="field"><label>Maintenance</label>
        <select id="c-maintenance"><option value="0">OFF</option><option value="1">ON</option></select></div>
    </div>
    <h2 style="font-size:15px;margin-top:22px">🍪 VAHAN Cookies</h2>
    <div class="grid">
      <div class="field"><label>JSESSIONID</label><input id="c-cookie_jsessionid"></div>
      <div class="field"><label>SERVERID_175</label><input id="c-cookie_serverid_175"></div>
      <div class="field"><label>SERVERID_135</label><input id="c-cookie_serverid_135"></div>
    </div>
    <div class="row"><button class="btn btn-primary" onclick="saveConfig()">💾 Save</button></div>
  </div>

  <div class="panel" id="p-branding">
    <h2>🎨 Branding</h2>
    <div class="desc">Appears on landing page, API responses, login.</div>
    <div class="grid">
      <div class="field"><label>Brand Name</label><input id="c-brand_name"></div>
      <div class="field"><label>Site Title</label><input id="c-site_title"></div>
      <div class="field"><label>Telegram</label><input id="c-telegram"></div>
      <div class="field"><label>Join Link</label><input id="c-join_link"></div>
    </div>
    <div class="row"><button class="btn btn-primary" onclick="saveBranding()">💾 Save</button>
    <a href="/" target="_blank" class="btn btn-ghost">👁 Preview</a></div>
  </div>

  <div class="panel" id="p-tester">
    <h2>🧪 Live Tester</h2>
    <div class="desc">Test /info endpoint directly from panel.</div>
    <div class="grid">
      <div class="field"><label>API Key</label><input id="t-key" placeholder="rdx_..."></div>
      <div class="field"><label>Vehicle</label><input id="t-vehicle" value="DL9C0001"></div>
    </div>
    <div class="row"><button class="btn btn-primary" onclick="testApi()">🚀 Send</button></div>
    <pre id="t-json" style="background:var(--bg);border:1px solid var(--border);
      padding:18px;border-radius:10px;font-family:'JetBrains Mono',monospace;
      font-size:12px;color:#6ee7b7;overflow-x:auto;margin-top:16px;max-height:500px">
// Response here</pre>
  </div>

  <div class="panel" id="p-stats">
    <h2>📊 Analytics</h2>
    <div class="desc">Real-time overview + 7-day chart.</div>
    <div class="stat-grid" id="stats-grid"></div>
    <h3 style="font-size:14px;margin-top:22px;color:var(--muted)">Last 7 Days</h3>
    <div class="chart" id="chart"></div>
    <div id="chart-labels" style="display:flex;gap:8px;margin-top:6px"></div>
  </div>

  <div class="panel" id="p-audit">
    <h2>📜 Audit Log</h2>
    <div class="desc">Last 500 admin actions.</div>
    <button class="btn btn-ghost btn-sm" onclick="loadAudit()" style="margin-bottom:14px">🔄 Refresh</button>
    <div id="audit-log"></div>
  </div>

  <div class="panel" id="p-pages">
    <h2>🌐 Public Pages</h2>
    <div class="desc">Preview and open public pages.</div>
    <div class="row">
      <a href="/" target="_blank" class="btn btn-ghost">🏠 Landing Page</a>
      <a href="/docs" target="_blank" class="btn btn-ghost">📚 API Docs</a>
      <a href="/status" target="_blank" class="btn btn-ghost">📊 Status Page</a>
      <a href="/openapi.json" target="_blank" class="btn btn-ghost">📄 OpenAPI Spec</a>
    </div>
  </div>

  <div class="tele">👑 RDX KING · <a href="https://t.me/itzrdxking">@itzrdxking</a> · Join <b>RDXBIO2</b></div>
</div>
<div class="toast" id="toast"></div>

<script>
let ALL_KEYS = [];
let SORT_KEY = 'created', SORT_DIR = -1;
let CFG = {};
const PLAN_LIMITS = {free:100,basic:1000,pro:10000,unlimited:999999};

function toggleTheme() {
  const cur = document.documentElement.getAttribute('data-theme');
  const next = cur === 'light' ? 'dark' : 'light';
  document.documentElement.setAttribute('data-theme', next);
  localStorage.setItem('theme', next);
  document.getElementById('theme-btn').textContent = next === 'light' ? '☀️' : '🌙';
}
(function initTheme(){
  const saved = localStorage.getItem('theme') || 'dark';
  document.documentElement.setAttribute('data-theme', saved);
  const btn = document.getElementById('theme-btn');
  if (btn) btn.textContent = saved === 'light' ? '☀️' : '🌙';
})();

function toast(m, err) {
  const t = document.getElementById('toast');
  t.textContent = m;
  t.className = 'toast show' + (err ? ' err' : '');
  setTimeout(() => t.className = 'toast', 2500);
}

function switchTab(id, el) {
  document.querySelectorAll('.tab').forEach(x => x.classList.remove('active'));
  document.querySelectorAll('.panel').forEach(x => x.classList.remove('active'));
  el.classList.add('active');
  document.getElementById('p-' + id).classList.add('active');
  if (id === 'config' || id === 'branding') loadConfig();
  if (id === 'stats') loadStats();
  if (id === 'audit') loadAudit();
}

function syncPlanLimit() {
  const p = document.getElementById('k-plan').value;
  document.getElementById('k-limit').value = PLAN_LIMITS[p] || 100;
}

function sortBy(key) {
  if (SORT_KEY === key) SORT_DIR *= -1;
  else { SORT_KEY = key; SORT_DIR = -1; }
  renderKeys();
}

function isExpired(k) {
  return k.expires_at && new Date(k.expires_at) < new Date();
}

function renderKeys() {
  const q = (document.getElementById('search').value || '').toLowerCase();
  const f = document.getElementById('filter-status').value;
  let rows = ALL_KEYS.filter(k => {
    if (q && !k.label.toLowerCase().includes(q) && !k.id.includes(q)) return false;
    if (f === 'active' && (k.active !== '1' || isExpired(k))) return false;
    if (f === 'disabled' && k.active === '1') return false;
    if (f === 'expired' && !isExpired(k)) return false;
    return true;
  });
  rows.sort((a, b) => {
    const av = a[SORT_KEY], bv = b[SORT_KEY];
    if (typeof av === 'number') return (av - bv) * SORT_DIR;
    return String(av || '').localeCompare(String(bv || '')) * SORT_DIR;
  });
  document.getElementById('keys-rows').innerHTML = rows.map(k => {
    const pct = Math.min(100, (k.used_today / k.daily_limit) * 100);
    const cls = pct >= 100 ? 'usage-full' : pct >= 80 ? 'usage-warn' : 'usage-ok';
    const exp = isExpired(k);
    const expBadge = !k.expires_at ? '<span style="color:var(--dim);font-size:11px">never</span>'
      : exp ? `<span class="badge b-exp">EXPIRED</span>`
      : `<span style="font-size:11px">${k.expires_at.slice(0,10)}</span>`;
    return `<tr>
      <td class="checkbox-col"><input type="checkbox" class="key-cb" data-id="${k.id}"></td>
      <td><div class="k-label">${k.label}</div><div class="k-id">${k.id}</div></td>
      <td><span class="badge b-plan">${k.plan}</span></td>
      <td><span class="badge ${k.active==='1' && !exp?'b-on':'b-off'}">${exp?'EXPIRED':k.active==='1'?'ACTIVE':'DISABLED'}</span></td>
      <td><div class="usage-bar"><div class="usage-fill ${cls}" style="width:${pct}%"></div></div>
        <span class="k-id">${k.used_today}/${k.daily_limit}</span></td>
      <td>${expBadge}</td>
      <td>${k.total_requests}</td>
      <td style="display:flex;gap:4px;flex-wrap:wrap">
        <button class="btn btn-ghost btn-sm" onclick="upgradeKey('${k.id}','${k.label}')">⬆</button>
        <button class="btn btn-ghost btn-sm" onclick="toggleKey('${k.id}',${k.active==='1'})">
          ${k.active==='1'?'⏸':'▶'}</button>
        <button class="btn btn-ghost btn-sm" onclick="rotateKey('${k.id}','${k.label}')" title="Rotate">🔄</button>
        <button class="btn btn-danger btn-sm" onclick="deleteKey('${k.id}','${k.label}')">🗑</button>
      </td>
    </tr>`;
  }).join('');
}

async function loadKeys() {
  const res = await fetch('/admin/api/keys');
  const d = await res.json();
  ALL_KEYS = d.keys;
  renderKeys();
}

async function createKey() {
  const label = document.getElementById('k-label').value.trim();
  if (!label) return toast('Label required', true);
  const body = {
    label,
    plan: document.getElementById('k-plan').value,
    daily_limit: parseInt(document.getElementById('k-limit').value),
    days: parseInt(document.getElementById('k-days').value),
    notes: document.getElementById('k-notes').value
  };
  const res = await fetch('/admin/api/keys',
    {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify(body)});
  const d = await res.json();
  document.getElementById('newkey-box').innerHTML = `
    <div class="newkey"><span class="close-x" onclick="this.parentElement.remove()">✕</span>
    ✅ Key created — copy now, shows only once:<br><br><b>${d.key}</b></div>`;
  toast('Key created ✓');
  document.getElementById('k-label').value = '';
  loadKeys(); loadStats();
}

async function upgradeKey(id, label) {
  const choice = prompt(`Upgrade key "${label}"\n\nEnter: free / basic / pro / unlimited\nOr custom limit like: 500`, 'pro');
  if (!choice) return;
  let patch = {};
  if (PLAN_LIMITS[choice] !== undefined) {
    patch = { plan: choice, daily_limit: PLAN_LIMITS[choice] };
  } else if (!isNaN(parseInt(choice))) {
    patch = { daily_limit: parseInt(choice) };
  } else return toast('Invalid input', true);
  await fetch('/admin/api/keys/'+id,
    {method:'PATCH', headers:{'Content-Type':'application/json'}, body: JSON.stringify(patch)});
  toast(`Updated → ${choice}`);
  loadKeys();
}

async function toggleKey(id, active) {
  await fetch('/admin/api/keys/'+id,
    {method:'PATCH', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({active: !active})});
  toast(active ? 'Disabled' : 'Enabled');
  loadKeys();
}

async function rotateKey(id, label) {
  if (!confirm(`Rotate "${label}"?\nOld key will be revoked instantly.`)) return;
  const res = await fetch('/admin/api/keys/'+id+'/rotate', {method:'POST'});
  const d = await res.json();
  document.getElementById('newkey-box').innerHTML = `
    <div class="newkey"><span class="close-x" onclick="this.parentElement.remove()">✕</span>
    🔄 <b>Rotated "${label}"</b> — new key (old revoked):<br><br><b>${d.key}</b></div>`;
  toast('Key rotated');
  loadKeys();
}

async function deleteKey(id, label) {
  if (!confirm(`Delete "${label}" permanently?`)) return;
  await fetch('/admin/api/keys/'+id, {method:'DELETE'});
  toast('Deleted'); loadKeys(); loadStats();
}

function toggleAll(cb) {
  document.querySelectorAll('.key-cb').forEach(x => x.checked = cb.checked);
}

async function bulkDelete() {
  const ids = [...document.querySelectorAll('.key-cb:checked')].map(x => x.dataset.id);
  if (!ids.length) return toast('None selected', true);
  if (!confirm(`Delete ${ids.length} keys?`)) return;
  for (const id of ids) await fetch('/admin/api/keys/'+id, {method:'DELETE'});
  toast(`Deleted ${ids.length} keys`); loadKeys(); loadStats();
}

function exportCSV() {
  window.location = '/admin/api/export.csv';
}

async function loadConfig() {
  const res = await fetch('/admin/api/config');
  CFG = await res.json();
  Object.keys(CFG).forEach(k => {
    const el = document.getElementById('c-' + k);
    if (el) el.value = CFG[k];
  });
}

async function saveConfig() {
  const patch = {};
  ['api_url','timeout','retries','rate_min','rate_5min','block_hours',
   'default_key_days','cookie_jsessionid','cookie_serverid_175',
   'cookie_serverid_135','maintenance'].forEach(k => {
    const el = document.getElementById('c-' + k);
    if (el) patch[k] = el.value;
  });
  await fetch('/admin/api/config',
    {method:'PATCH', headers:{'Content-Type':'application/json'}, body: JSON.stringify(patch)});
  toast('Config saved ✓');
}

async function saveBranding() {
  const patch = {};
  ['brand_name','site_title','telegram','join_link'].forEach(k => {
    const el = document.getElementById('c-' + k);
    if (el) patch[k] = el.value;
  });
  await fetch('/admin/api/config',
    {method:'PATCH', headers:{'Content-Type':'application/json'}, body: JSON.stringify(patch)});
  toast('Branding saved ✓');
}

async function testApi() {
  const key = document.getElementById('t-key').value.trim();
  const veh = document.getElementById('t-vehicle').value.trim().toUpperCase();
  if (!key) return toast('Key required', true);
  document.getElementById('t-json').textContent = '// loading...';
  const start = Date.now();
  try {
    const res = await fetch('/info?vehicle=' + encodeURIComponent(veh),
      {headers: {'X-API-Key': key}});
    const d = await res.json();
    d._status = res.status; d._ms = Date.now() - start;
    document.getElementById('t-json').textContent = JSON.stringify(d, null, 2);
  } catch(e) {
    document.getElementById('t-json').textContent = '// Error: ' + e.message;
  }
}

async function loadStats() {
  const res = await fetch('/admin/api/stats');
  const d = await res.json();
  document.getElementById('stats-grid').innerHTML = `
    <div class="stat"><div class="lbl">Total Keys</div><div class="val">${d.total_keys}</div></div>
    <div class="stat"><div class="lbl">Active</div><div class="val">${d.active_keys}</div></div>
    <div class="stat"><div class="lbl">Today</div><div class="val">${d.requests_today}</div></div>
    <div class="stat"><div class="lbl">Total</div><div class="val">${d.total_requests}</div></div>`;
  const chart = document.getElementById('chart');
  const labels = document.getElementById('chart-labels');
  const days = d.chart || [];
  const max = Math.max(1, ...days.map(x => x.count));
  chart.innerHTML = days.map(x => 
    `<div class="bar" data-v="${x.count}" style="height:${(x.count/max)*100}%"></div>`
  ).join('');
  labels.innerHTML = days.map(x => 
    `<div class="bar-lbl" style="flex:1">${x.date.slice(5)}</div>`
  ).join('');
}

async function loadAudit() {
  const res = await fetch('/admin/api/audit');
  const d = await res.json();
  document.getElementById('audit-log').innerHTML = d.entries.map(e => `
    <div class="audit-row">
      <span class="ts">${e.ts.slice(0,19).replace('T',' ')}</span>
      <span class="act">${e.action}</span>
      <span>${e.detail}</span>
    </div>`).join('');
}

loadKeys(); loadConfig();
setInterval(loadKeys, 15000);
</script></body></html>
"""

@app.route("/admin/dashboard")
@admin_required
def admin_dashboard():
    return render_template_string(DASHBOARD_HTML)

# =====================================================================
#  ADMIN JSON APIs
# =====================================================================
@app.route("/admin/api/keys")
@admin_required
def api_list_keys():
    out = []
    for kid in r.hgetall("apikey_index").keys():
        d = r.hgetall(f"apikey:{kid}")
        if not d: continue
        used = int(r.get(today(kid)) or 0)
        out.append({
            "id": kid, "label": d.get("label"), "plan": d.get("plan"),
            "active": d.get("active"),
            "daily_limit": int(d.get("daily_limit", 100)),
            "used_today": used,
            "total_requests": d.get("total_requests", "0"),
            "last_used": d.get("last_used", "") or None,
            "expires_at": d.get("expires_at", ""),
            "notes": d.get("notes", ""),
            "created": d.get("created", ""),
        })
    out.sort(key=lambda x: x["created"], reverse=True)
    return jsonify({"keys": out})

@app.route("/admin/api/keys", methods=["POST"])
@admin_required
def api_create_key():
    b = request.get_json() or {}
    label = (b.get("label") or "").strip()
    if not label: return jsonify({"error": "label required"}), 400
    plan = b.get("plan", "free")
    limit = int(b.get("daily_limit", PLAN_LIMITS.get(plan, 100)))
    days = int(b.get("days", 30))
    raw, kid = create_key(label, plan, limit, b.get("notes", ""), days)
    return jsonify({"key": raw, "id": kid, "label": label, "plan": plan,
                    "daily_limit": limit, "days": days})

@app.route("/admin/api/keys/<kid>", methods=["PATCH"])
@admin_required
def api_update_key(kid):
    b = request.get_json() or {}
    if "active" in b:
        r.hset(f"apikey:{kid}", "active", "1" if b["active"] else "0")
        audit("key." + ("enable" if b["active"] else "disable"), kid)
    if "daily_limit" in b:
        r.hset(f"apikey:{kid}", "daily_limit", str(b["daily_limit"]))
        audit("key.limit", f"{kid} → {b['daily_limit']}")
    if "plan" in b:
        r.hset(f"apikey:{kid}", "plan", b["plan"])
        audit("key.upgrade", f"{kid} → {b['plan']}")
        tg_notify(f"⬆ Key upgraded: <code>{kid}</code> → <b>{b['plan']}</b>")
    if "expires_at" in b:
        r.hset(f"apikey:{kid}", "expires_at", b["expires_at"])
        audit("key.expiry", f"{kid} → {b['expires_at']}")
    if "label" in b:
        r.hset(f"apikey:{kid}", "label", b["label"])
        r.hset("apikey_index", kid, b["label"])
    if "notes" in b:
        r.hset(f"apikey:{kid}", "notes", b["notes"])
    return jsonify({"ok": True})

@app.route("/admin/api/keys/<kid>", methods=["DELETE"])
@admin_required
def api_delete_key(kid):
    label = r.hget(f"apikey:{kid}", "label") or kid
    r.delete(f"apikey:{kid}")
    r.hdel("apikey_index", kid)
    audit("key.delete", label)
    tg_notify(f"🗑 Key deleted: <code>{label}</code>")
    return jsonify({"ok": True})

@app.route("/admin/api/keys/<kid>/rotate", methods=["POST"])
@admin_required
def api_rotate_key(kid):
    d = r.hgetall(f"apikey:{kid}")
    if not d: return jsonify({"error": "not found"}), 404
    new_raw = "rdx_" + secrets.token_urlsafe(24)
    r.hset(f"apikey:{kid}", "hash", _hash(new_raw))
    audit("key.rotate", f"{d.get('label')}")
    tg_notify(f"🔄 Key rotated: <code>{d.get('label')}</code>")
    return jsonify({"key": new_raw, "id": kid, "label": d.get("label")})

@app.route("/admin/api/config", methods=["GET"])
@admin_required
def api_get_config():
    return jsonify(settings())

@app.route("/admin/api/config", methods=["PATCH"])
@admin_required
def api_set_config():
    patch = request.get_json() or {}
    save_settings(patch)
    audit("config.update", ", ".join(patch.keys()))
    return jsonify({"ok": True, "settings": settings()})

@app.route("/admin/api/stats")
@admin_required
def api_stats():
    keys = r.hgetall("apikey_index").keys()
    total = 0; active = 0; today_total = 0
    for kid in keys:
        d = r.hgetall(f"apikey:{kid}")
        if not d: continue
        if d.get("active") == "1" and not is_expired(d): active += 1
        total += int(d.get("total_requests", 0))
        today_total += int(r.get(today(kid)) or 0)
    chart = []
    for i in range(6, -1, -1):
        date = (datetime.utcnow() - timedelta(days=i)).strftime('%Y-%m-%d')
        chart.append({"date": date, "count": int(r.get(f"analytics:{date}") or 0)})
    return jsonify({"total_keys": len(keys), "active_keys": active,
                    "requests_today": today_total, "total_requests": total,
                    "chart": chart})

@app.route("/admin/api/audit")
@admin_required
def api_audit():
    raw = r.lrange("audit_log", 0, 499)
    out = []
    for e in raw:
        try: out.append(json.loads(e))
        except: pass
    return jsonify({"entries": out})

@app.route("/admin/api/export.csv")
@admin_required
def api_export_csv():
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["id","label","plan","active","daily_limit","used_today",
                "total_requests","last_used","expires_at","created","notes"])
    for kid in r.hgetall("apikey_index").keys():
        d = r.hgetall(f"apikey:{kid}")
        if not d: continue
        w.writerow([kid, d.get("label"), d.get("plan"), d.get("active"),
                    d.get("daily_limit"), int(r.get(today(kid)) or 0),
                    d.get("total_requests"), d.get("last_used"),
                    d.get("expires_at"), d.get("created"), d.get("notes","")])
    audit("keys.export_csv")
    return Response(out.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": "attachment; filename=rdx_keys.csv"})

# =====================================================================
#  SWAGGER DOCS
# =====================================================================
@app.route("/openapi.json")
def openapi_spec():
    s = settings()
    spec = {
        "openapi": "3.0.3",
        "info": {
            "title": f"{s['brand_name']} — Vehicle Info API",
            "description": (
                f"REST API for vehicle information and owner mobile lookup.\n\n"
                f"**Brand:** {s['brand_name']}  \n"
                f"**Telegram:** [{s['telegram']}](https://t.me/{s['telegram'].lstrip('@')})  \n"
                f"**Join:** {s['join_link']}\n\n"
                f"### Authentication\n"
                f"All `/info` requests require an API key. Pass it in the `X-API-Key` header:\n\n"
                f"```\nX-API-Key: rdx_your_key_here\n```\n\n"
                f"Get your key from the admin panel."
            ),
            "version": "4.0.0",
            "contact": {"name": s["telegram"], "url": f"https://t.me/{s['telegram'].lstrip('@')}"},
        },
        "servers": [{"url": "/", "description": "Current deployment"}],
        "tags": [
            {"name": "Vehicle Info", "description": "Lookup vehicle details + owner mobile"},
            {"name": "System", "description": "Health & status endpoints"},
        ],
        "paths": {
            "/info": {
                "get": {
                    "tags": ["Vehicle Info"],
                    "summary": "Get vehicle details + owner mobile",
                    "description": "Returns full vehicle data including chassis, engine, owner name and mobile number.",
                    "operationId": "getVehicleInfo",
                    "security": [{"ApiKeyAuth": []}],
                    "parameters": [
                        {"name": "vehicle", "in": "query", "required": True,
                         "description": "Vehicle registration number (e.g. DL9C0001)",
                         "schema": {"type": "string", "example": "DL9C0001"}},
                        {"name": "refresh", "in": "query", "required": False,
                         "description": "Force cache bypass",
                         "schema": {"type": "boolean", "default": False}},
                    ],
                    "responses": {
                        "200": {"description": "Vehicle found",
                            "content": {"application/json": {"schema": {"$ref": "#/components/schemas/VehicleInfo"}}}},
                        "400": {"description": "Invalid vehicle number",
                            "content": {"application/json": {"schema": {"$ref": "#/components/schemas/Error"}}}},
                        "401": {"description": "Missing or invalid API key",
                            "content": {"application/json": {"schema": {"$ref": "#/components/schemas/Error"}}}},
                        "403": {"description": "API key disabled / expired",
                            "content": {"application/json": {"schema": {"$ref": "#/components/schemas/Error"}}}},
                        "404": {"description": "Vehicle not found",
                            "content": {"application/json": {"schema": {"$ref": "#/components/schemas/Error"}}}},
                        "429": {"description": "Rate limit exceeded",
                            "content": {"application/json": {"schema": {"$ref": "#/components/schemas/Error"}}}},
                        "503": {"description": "Maintenance mode",
                            "content": {"application/json": {"schema": {"$ref": "#/components/schemas/Error"}}}},
                    },
                }
            },
            "/health": {
                "get": {
                    "tags": ["System"], "summary": "Health check",
                    "description": "Basic liveness probe.", "operationId": "health",
                    "responses": {"200": {"description": "Healthy",
                        "content": {"application/json": {"schema": {"$ref": "#/components/schemas/Health"}}}}},
                }
            },
            "/status": {
                "get": {
                    "tags": ["System"], "summary": "Public status page (HTML)",
                    "description": "Human-readable status page.",
                    "responses": {"200": {"description": "Status HTML page"}},
                }
            },
            "/status.json": {
                "get": {
                    "tags": ["System"], "summary": "Status data (JSON)",
                    "description": "Uptime, live counts, latency percentiles, hourly chart.",
                    "operationId": "statusJson",
                    "responses": {"200": {"description": "Status data",
                        "content": {"application/json": {"schema": {"$ref": "#/components/schemas/StatusData"}}}}},
                }
            },
        },
        "components": {
            "securitySchemes": {
                "ApiKeyAuth": {"type": "apiKey", "in": "header", "name": "X-API-Key",
                               "description": "API key obtained from admin panel (starts with `rdx_`)"}
            },
            "schemas": {
                "VehicleInfo": {
                    "type": "object",
                    "properties": {
                        "reg_no": {"type": "string", "example": "DL9C0001"},
                        "chassis": {"type": "string", "example": "MA3EWDE1S00XXXXXX"},
                        "chassis_last5": {"type": "string", "example": "XXXXX"},
                        "engine": {"type": "string", "example": "K12MN1234567"},
                        "mobile": {"type": "string", "example": "9876543210",
                                   "description": "Owner mobile — `\"Not Available\"` if not found"},
                        "mobile_found": {"type": "boolean", "example": True},
                        "manufacturer": {"type": "string", "example": "MARUTI SUZUKI INDIA LTD"},
                        "vehicle_model": {"type": "string", "example": "SWIFT VXI"},
                        "reg_date": {"type": "string", "example": "15-Mar-2018"},
                        "fuel_type": {"type": "string", "example": "PETROL"},
                        "cubic_capacity": {"type": "string", "example": "1197"},
                        "owner_name": {"type": "string", "example": "RAHUL SHARMA"},
                        "vehicle_class": {"type": "string", "example": "MOTOR CAR"},
                        "status": {"type": "string", "example": "ACTIVE"},
                        "response_time": {"type": "number", "example": 4.23},
                        "cached": {"type": "boolean", "example": False},
                        "brand": {"type": "string", "example": "RDX KING"},
                        "telegram": {"type": "string", "example": "@itzrdxking"},
                        "join": {"type": "string", "example": "RDXBIO2"},
                    }
                },
                "Error": {
                    "type": "object",
                    "properties": {
                        "error": {"type": "string", "example": "Invalid or missing API key"},
                        "hint": {"type": "string", "example": "Pass X-API-Key header"},
                    }
                },
                "Health": {
                    "type": "object",
                    "properties": {
                        "status": {"type": "string", "example": "ok"},
                        "brand": {"type": "string", "example": "RDX KING"},
                        "redis": {"type": "boolean", "example": True},
                        "time": {"type": "string", "example": "2026-12-12T10:30:00"},
                    }
                },
                "StatusData": {
                    "type": "object",
                    "properties": {
                        "api_health": {"type": "object", "properties": {
                            "ok": {"type": "boolean"}, "latency_ms": {"type": "integer"}}},
                        "live": {"type": "object", "properties": {
                            "1min": {"type": "integer"}, "5min": {"type": "integer"},
                            "today": {"type": "integer"}}},
                        "latency": {"type": "object", "properties": {
                            "p50": {"type": "integer"}, "p95": {"type": "integer"},
                            "p99": {"type": "integer"}, "count": {"type": "integer"}}},
                        "uptime": {"type": "object", "properties": {
                            "24h": {"type": "number"}, "7d": {"type": "number"},
                            "30d": {"type": "number"}}},
                        "hourly": {"type": "array",
                            "items": {"type": "object", "properties": {
                                "hour": {"type": "string"}, "count": {"type": "integer"}}}},
                        "active_keys": {"type": "integer"},
                        "total_keys": {"type": "integer"},
                    }
                },
            },
        },
    }
    return jsonify(spec)

DOCS_HTML = r"""<!DOCTYPE html><html><head>
<title>__BRAND__ — API Docs</title>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<link rel="stylesheet" href="https://cdn.jsdelivr.net/npm/swagger-ui-dist@5.9.0/swagger-ui.css">
<style>
:root{--bg:#0a0a0f;--panel:#0f0f19;--border:#1e293b;--text:#e2e8f0;
--accent:#f59e0b;--accent2:#ef4444}
body{margin:0;font-family:'Inter',sans-serif;background:var(--bg);color:var(--text)}
.header{background:var(--panel);border-bottom:1px solid var(--border);
padding:16px 28px;display:flex;justify-content:space-between;align-items:center;
position:sticky;top:0;z-index:100}
.brand{font-family:'Orbitron',sans-serif;font-size:22px;font-weight:900;
background:linear-gradient(135deg,var(--accent),var(--accent2),#8b5cf6);
-webkit-background-clip:text;-webkit-text-fill-color:transparent;letter-spacing:2px}
.header-links{display:flex;gap:14px;font-size:13px;align-items:center}
.header-links a{color:#94a3b8;text-decoration:none}
.header-links a:hover{color:var(--accent)}
#swagger-ui{max-width:1200px;margin:0 auto;padding:20px}
.swagger-ui{filter:invert(1) hue-rotate(180deg)}
.swagger-ui img{filter:invert(1) hue-rotate(180deg)}
.swagger-ui .scheme-container,.swagger-ui .opblock-tag,
.swagger-ui .info .title,.swagger-ui .info p,.swagger-ui .info a,
.swagger-ui .info li,.swagger-ui .info h1,.swagger-ui .info h2,
.swagger-ui .info h3,.swagger-ui .info h4,.swagger-ui .info h5,
.swagger-ui .opblock-tag small,.swagger-ui .opblock-tag a,
.swagger-ui .opblock .opblock-summary-description,
.swagger-ui .response-col_status,.swagger-ui .response-col_links,
.swagger-ui table thead tr td,.swagger-ui table thead tr th,
.swagger-ui .parameters-col_description p,
.swagger-ui .parameter__name,.swagger-ui .parameter__type,
.swagger-ui .responses-inner h4,.swagger-ui .responses-inner h5,
.swagger-ui .opblock-description-wrapper p,
.swagger-ui .model-box,.swagger-ui .model,.swagger-ui .model-title,
.swagger-ui section.models h4,.swagger-ui section.models .model-container,
.swagger-ui .btn,.swagger-ui select,.swagger-ui input[type=text]{
filter:invert(1) hue-rotate(180deg)}
</style></head><body>
<div class="header">
  <div class="brand">👑 __BRAND__ — API Docs</div>
  <div class="header-links">
    <a href="/">🏠 Home</a>
    <a href="/status">📊 Status</a>
    <a href="/admin/login">🔐 Admin</a>
  </div>
</div>
<div id="swagger-ui"></div>
<script src="https://cdn.jsdelivr.net/npm/swagger-ui-dist@5.9.0/swagger-ui-bundle.js"></script>
<script>
window.onload = () => {
  SwaggerUIBundle({
    url: '/openapi.json',
    dom_id: '#swagger-ui',
    deepLinking: true,
    presets: [SwaggerUIBundle.presets.apis],
    layout: "BaseLayout",
    tryItOutEnabled: true,
    persistAuthorization: true,
    requestInterceptor: (req) => {
      if (!req.headers['X-API-Key']) {
        const k = localStorage.getItem('docs_api_key');
        if (k) req.headers['X-API-Key'] = k;
      } else {
        localStorage.setItem('docs_api_key', req.headers['X-API-Key']);
      }
      return req;
    },
  });
};
</script>
</body></html>"""

@app.route("/docs")
def docs_page():
    s = settings()
    html = DOCS_HTML.replace("__BRAND__", s["brand_name"])
    return Response(html, mimetype="text/html")

# =====================================================================
#  CRON
# =====================================================================
@app.route("/cron/daily")
def cron_daily():
    secret = request.args.get("secret") or request.headers.get("X-Cron-Secret")
    if secret != os.environ.get("CRON_SECRET"):
        return jsonify({"error": "Unauthorized"}), 401
    expired_count = 0
    for kid in r.hgetall("apikey_index").keys():
        d = r.hgetall(f"apikey:{kid}")
        if not d: continue
        if is_expired(d) and d.get("active") == "1":
            r.hset(f"apikey:{kid}", "active", "0")
            expired_count += 1
            tg_notify(f"⏰ Key expired: <code>{d.get('label')}</code>")
    record_uptime_beat(True)
    audit("cron.daily", f"expired={expired_count}")
    logger.info(f"Cron: {expired_count} keys auto-expired")
    return jsonify({"ok": True, "expired": expired_count,
                    "time": datetime.utcnow().isoformat()})

# =====================================================================
#  VERCEL ENTRY (auto-detects `app`)
# =====================================================================
if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, debug=True)