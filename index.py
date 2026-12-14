# =====================================================================
#  RDX KING — VAHAN API CONTROL PANEL  v6.0 ENTERPRISE EDITION
# =====================================================================
from flask import (Flask, request, jsonify, render_template_string,
                   session, redirect, url_for, Response)
from flask_caching import Cache
from markupsafe import Markup
import requests, re, time, logging, os, secrets, hashlib, json, csv, io, threading, urllib3
from datetime import datetime, timedelta, timezone
from functools import wraps
from collections import defaultdict
import fnmatch

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

app = Flask(__name__)
app.config['JSON_AS_ASCII'] = False
app.secret_key = os.environ.get("ADMIN_SECRET", secrets.token_hex(32))
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# =====================================================================
#  REDIS (SAFE URL + GRACEFUL FALLBACK)
# =====================================================================
REDIS_URL = (os.environ.get("UPSTASH_REDIS_URL") or "").strip().strip('"').strip("'")
r = None
STORAGE_MODE = "memory"
STORAGE_DETAIL = "In-memory Redis fallback"

if REDIS_URL:
    try:
        import redis as _redis
        _client = _redis.from_url(
            REDIS_URL,
            decode_responses=True,
            socket_timeout=5,
            socket_connect_timeout=5,
        )
        _client.ping()
        r = _client
        STORAGE_MODE = "redis"
        STORAGE_DETAIL = "Redis connected"
        logger.info("Redis connected")
    except Exception as e:
        logger.warning(f"Redis connection failed ({e}), falling back to in-memory store")
        r = None

if r is None:
    _mem = defaultdict(dict)
    class _MemRedis:
        def get(self, k): return _mem[k].get("v")
        def set(self, k, v, ex=None): _mem[k] = {"v": str(v)}
        def setex(self, k, t, v): _mem[k] = {"v": str(v)}
        def delete(self, k): _mem.pop(k, None)
        def incr(self, k):
            c = int(_mem[k].get("v", 0)) + 1
            _mem[k]["v"] = str(c)
            return c
        def expire(self, k, t): pass
        def keys(self, pat="*"):
            return [k for k in _mem if fnmatch.fnmatch(k, pat)]
        def hset(self, n, k=None, v=None, mapping=None):
            _mem.setdefault(n, {}).setdefault("v", {})
            if mapping:
                for mk, mv in mapping.items():
                    _mem[n]["v"][mk] = str(mv)
            elif k is not None:
                _mem[n]["v"][k] = str(v)
        def hgetall(self, n): return dict(_mem.get(n, {}).get("v", {}))
        def hget(self, n, k): return _mem.get(n, {}).get("v", {}).get(k)
        def hdel(self, n, k): _mem.get(n, {}).get("v", {}).pop(k, None)
        def lpush(self, n, v):
            _mem.setdefault(n, {}).setdefault("v", [])
            _mem[n]["v"].insert(0, str(v))
        def ltrim(self, n, s, e):
            if n in _mem and isinstance(_mem[n]["v"], list):
                _mem[n]["v"] = _mem[n]["v"][s:e+1]
        def lrange(self, n, s, e):
            lst = _mem.get(n, {}).get("v", [])
            return lst[s:] if e == -1 else lst[s:e+1]
        def llen(self, n):
            return len(_mem.get(n, {}).get("v", []))
    r = _MemRedis()
    logger.warning("Using in-memory Redis (NOT for Render/Vercel prod persistence)")

cache = Cache(app, config={'CACHE_TYPE': 'SimpleCache', 'CACHE_DEFAULT_TIMEOUT': 3600})


def _safe_int(val, default, min_val=None, max_val=None):
    try:
        n = int(float(val))
    except (TypeError, ValueError):
        n = default
    if min_val is not None and n < min_val:
        n = min_val
    if max_val is not None and n > max_val:
        n = max_val
    return n


def _utc_now():
    return datetime.now(timezone.utc)


# =====================================================================
#  SETTINGS & UPSTREAM VEHICLEINFO CONFIG
# =====================================================================
DEFAULT_VEHICLEINFO_BEARER = (
    "Bearer eyJhbGciOiJFUzI1NiIsImtpZCI6IjI2YjM0NDgwLWQ5ZDEtNDQ4NS1iYzczLTRiN2IxOGJiOWUyNCIsInR5cCI6IkpXVCJ9."
    "eyJhdWQiOltdLCJjbGllbnRfaWQiOiJjbGllbnRfWXVGVmVodWdxV2tOTkJLOTNIZ1Q0dyIsImV4cCI6MTc4OTkyMTIxNiwiZXh0Ijp7"
    "Imdyb3VwX2lkIjoiNThhNGQ5MzEtMTZhZi00MGY5LWI0ZmYtOGExNDU4YzA2ZjNkIiwic2Vzc2lvbl9pZCI6ImEyNWVhMWMxLTBiZTMt"
    "NDY2NS05MjIyLWMyOWNlZjM5M2Y5NiIsInVzZXJfdHlwZSI6IkVYVEVSTkFMIn0sImlhdCI6MTc4ODcxMTYxNSwiaXNzIjoiaHR0cHM6"
    "Ly9hdXRoLmNhcnMyNC5jb20vIiwianRpIjoiMDNlNDNhMzItOGU3Yy00ODRhLTlmYzktYTc1MjBlNmM1YjIyIiwibmJmIjoxNzg4NzEx"
    "NjE1LCJzY3AiOlsib2ZmbGluZV9hY2Nlc3MiXSwic3ViIjoiNmY0YWQ5ZjktOGRiMy00NGVlLWFhNDUtZjJlM2Q1YTYxNmQxIn0."
    "p96b8srL3ybB0lMC-B9HN-0lpsFr4q5kGgOTLbXpoK26wDwbOp4EY-b0SpcZdyJn8ysIqb5CbTzFQEY2Z4fE5g"
)

DEFAULT_SETTINGS = {
    "api_url":              os.environ.get("VEHICLE_API_URL", "https://vechile-info-cyan.vercel.app/api/vehicle/"),
    "vi_bearer":            os.environ.get("VEHICLEINFO_BEARER", DEFAULT_VEHICLEINFO_BEARER),
    "vi_api_key":           os.environ.get("VEHICLEINFO_API_KEY", "c91f6a2e4b78d0c5a31b2f8d7e09c3fa"),
    "timeout":              "12",
    "retries":              "2",
    "rate_min":             "20",
    "rate_5min":            "30",
    "block_hours":          "24",
    "cookie_jsessionid":    "",
    "cookie_serverid_175":  "",
    "cookie_serverid_135":  "",
    "site_title":           "RDX KING API",
    "brand_name":           "RDX KING",
    "developer":            "RDX KING",
    "maintenance":          "0",
    "default_key_days":     "30",
}


def settings():
    s = dict(DEFAULT_SETTINGS)
    for k in DEFAULT_SETTINGS:
        v = r.hget("config", k)
        if v is not None and v != "":
            s[k] = v
    return s


def save_settings(patch: dict):
    if not isinstance(patch, dict):
        return
    for k, v in patch.items():
        if k in DEFAULT_SETTINGS and v is not None:
            r.hset("config", k, str(v).strip())


# =====================================================================
#  AUDIT LOG
# =====================================================================
def audit(action, detail=""):
    try:
        entry = json.dumps({
            "ts": _utc_now().isoformat(),
            "action": str(action),
            "detail": str(detail),
            "by": "admin" if session.get("admin") else "system",
            "ip": request.remote_addr if request else ""
        })
        r.lpush("audit_log", entry)
        r.ltrim("audit_log", 0, 499)
    except Exception as e:
        logger.warning(f"audit err: {e}")


# =====================================================================
#  API KEY HELPERS
# =====================================================================
def _hash(key):
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


PLAN_LIMITS = {"free": 100, "basic": 1000, "pro": 10000, "unlimited": 999999}


def _key_exists(raw_key):
    if not raw_key:
        return False
    h = _hash(raw_key.strip())
    for kid in r.hgetall("apikey_index").keys():
        d = r.hgetall(f"apikey:{kid}")
        if d and d.get("hash") == h:
            return True
    return False


def create_key(label, plan="free", limit=100, notes="", days=None, custom_key=""):
    clean_custom = re.sub(r"\s+", "", str(custom_key or "").strip())
    if clean_custom:
        if _key_exists(clean_custom):
            raise ValueError("API key already exists")
        raw = clean_custom
    else:
        raw = "rdx_" + secrets.token_urlsafe(24)
    kid = secrets.token_hex(8)
    if days is None:
        days = _safe_int(settings().get("default_key_days", 30), 30, 0, 36500)
    else:
        days = _safe_int(days, 30, 0, 36500)
    limit = _safe_int(limit, PLAN_LIMITS.get(plan, 100), 1, 9999999)
    now_dt = _utc_now()
    expires = (now_dt + timedelta(days=days)).isoformat() if days > 0 else ""
    r.hset(f"apikey:{kid}", mapping={
        "hash": _hash(raw),
        "label": label,
        "plan": plan,
        "daily_limit": str(limit),
        "active": "1",
        "notes": notes,
        "created": now_dt.isoformat(),
        "expires_at": expires,
        "last_used": "",
        "total_requests": "0",
    })
    r.hset("apikey_index", kid, label)
    audit("key.create", f"{label} plan={plan} days={days}")
    return raw, kid


def lookup_key(raw):
    if not raw or not isinstance(raw, str):
        return None
    h = _hash(raw.strip())
    for kid in r.hgetall("apikey_index").keys():
        d = r.hgetall(f"apikey:{kid}")
        if d and d.get("hash") == h:
            return kid, d
    return None


def is_expired(d):
    exp = (d or {}).get("expires_at", "")
    if not exp:
        return False
    try:
        dt = datetime.fromisoformat(exp)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt < _utc_now()
    except Exception:
        return False


def today(kid):
    return f"usage:{kid}:{_utc_now().strftime('%Y-%m-%d')}"


# =====================================================================
#  AUTH DECORATORS
# =====================================================================
def require_api_key(f):
    @wraps(f)
    def w(*a, **k):
        s = settings()
        if s["maintenance"] == "1":
            return jsonify({
                "error": "Maintenance mode",
                "brand": s["brand_name"],
            }), 503
        raw = request.headers.get("X-API-Key") or request.args.get("api_key")
        found = lookup_key(raw)
        if not found:
            return jsonify({
                "error": "Invalid or missing API key",
                "hint": "Pass X-API-Key header",
                "brand": s["brand_name"],
            }), 401
        kid, d = found
        if is_expired(d):
            return jsonify({
                "error": "API key expired",
                "expired_at": d.get("expires_at"),
            }), 403
        if d.get("active") != "1":
            return jsonify({"error": "API key disabled"}), 403

        uk = today(kid)
        used = _safe_int(r.get(uk), 0, 0)
        lim = _safe_int(d.get("daily_limit"), 100, 1)
        if used >= lim:
            return jsonify({
                "error": "Daily quota exceeded",
                "limit": lim,
                "used": used,
            }), 429

        rate_min = _safe_int(s["rate_min"], 20, 1)
        rate_5min = _safe_int(s["rate_5min"], 30, 1)
        bucket_min = int(time.time() // 60)
        mk = f"rl:{kid}:{bucket_min}"
        cur_min = _safe_int(r.incr(mk), 1)
        if cur_min == 1:
            r.expire(mk, 120)
        if cur_min > rate_min:
            return jsonify({"error": "Rate limit (per-minute)"}), 429

        burst_5m = 0
        for i in range(5):
            burst_5m += _safe_int(r.get(f"rl:{kid}:{bucket_min - i}"), 0)
        if burst_5m > rate_5min:
            return jsonify({"error": "Rate limit (per-5min burst)"}), 429

        r.incr(uk)
        r.expire(uk, 90000)
        now_iso = _utc_now().isoformat()
        total_req = _safe_int(d.get("total_requests"), 0, 0) + 1
        r.hset(f"apikey:{kid}", mapping={
            "last_used": now_iso,
            "total_requests": str(total_req),
        })
        an_key = f"analytics:{_utc_now().strftime('%Y-%m-%d')}"
        r.incr(an_key)
        r.expire(an_key, 86400 * 8)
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
#  UPSTREAM VEHICLEINFO + VAHAN MOBILE SCRAPER
# =====================================================================
def extract_vs(t):
    for p in [
        r'name="javax\.faces\.ViewState"[^>]*value="([^"]+)"',
        r'ViewState:0">(.*?)</update>',
    ]:
        m = re.search(p, t, re.DOTALL)
        if m:
            return m.group(1).strip()
    return None


def extract_mobile(t):
    for m in re.findall(r'\b([6-9]\d{9})\b', t):
        if not m.startswith(('60', '70')):
            return m
    return None


def _vi_headers(s):
    bearer = (s.get("vi_bearer") or "").strip()
    if bearer and not bearer.lower().startswith("bearer "):
        bearer = "Bearer " + bearer
    return {
        "User-Agent": "okhttp/4.12.0",
        "Accept": "application/json, text/plain, */*",
        "Accept-Encoding": "gzip",
        "authorization": bearer,
        "x-user-city-id": "777",
        "super_app_source": "vehicleinfo_consumerapp",
        "x-api-key": (s.get("vi_api_key") or "c91f6a2e4b78d0c5a31b2f8d7e09c3fa").strip(),
        "x_app_instance_id": "547247478ea8e416185d98fbeb629954",
        "x-device-id": "547247478ea8e416185d98fbeb629954",
        "x-tenant-id": "VI_INDIA",
        "userid": "6f4ad9f9-8db3-44ee-aa45-f2e3d5a616d1",
        "x_experiment_id": "252935e1-2b91-4b74-9734-9a40037cd09f",
        "clientid": "vehicleinfo_consumerapp",
        "appversion": "323",
        "osname": "android",
        "useragent": "vehicleinfo_consumerapp/323",
        "source": "MobileApp",
        "x_country": "IN",
        "x-tenant-slug": "vehicleinfo",
    }


def _pick_first(d, keys):
    if not isinstance(d, dict):
        return None
    for k in keys:
        v = d.get(k)
        if v is not None and str(v).strip() != "":
            return v
    return None


def _unwrap_vehicle_payload(payload):
    if not isinstance(payload, dict):
        return {}
    merged = {}
    nested_keys = ("data", "result", "response", "vehicle_data", "vehicleDetails", "rcDetails", "details", "info", "rc_info")
    for key in nested_keys:
        sub = payload.get(key)
        if isinstance(sub, dict) and sub:
            for inner_key in ("vehicle_data", "data", "result", "details"):
                inner = sub.get(inner_key)
                if isinstance(inner, dict) and inner:
                    for ik, iv in inner.items():
                        if iv is not None and str(iv).strip() != "":
                            merged.setdefault(ik, iv)
            for sk, sv in sub.items():
                if sk not in nested_keys and sv is not None and str(sv).strip() != "":
                    merged.setdefault(sk, sv)

    rto_sub = merged.get("rtoData") or payload.get("rtoData")
    if isinstance(rto_sub, dict):
        if rto_sub.get("rtoName") and not merged.get("rto_name"):
            merged["rto_name"] = rto_sub.get("rtoName")
        if rto_sub.get("rtoCode") and not merged.get("rto_code"):
            merged["rto_code"] = rto_sub.get("rtoCode")

    for k, v in payload.items():
        if k not in nested_keys and k.lower() not in ("developer", "developer_footer", "credit", "credits") and v is not None and str(v).strip() != "":
            merged.setdefault(k, v)
    for drop_k in ("developer", "developer_footer", "credit", "credits"):
        merged.pop(drop_k, None)
    return merged


def fetch_vehicle_upstream(rc):
    """Returns (last5_chassis, normalized_dict, raw_dict, error_reason)"""
    s = settings()
    retries = _safe_int(s["retries"], 2, 1, 5)
    timeout = _safe_int(s["timeout"], 12, 2, 30)
    api_url = (s.get("api_url") or DEFAULT_SETTINGS["api_url"]).strip()
    last_err = "Vehicle not found"

    for _ in range(retries):
        try:
            if "vehicleinfo.app" in api_url:
                resp = requests.get(
                    api_url,
                    params={"registration_number": rc},
                    headers=_vi_headers(s),
                    timeout=timeout,
                    verify=False,
                )
            else:
                if "?" in api_url or api_url.endswith("="):
                    target = api_url + rc
                elif api_url.endswith("/"):
                    target = api_url + rc
                else:
                    target = f"{api_url}?vehicle={rc}"
                resp = requests.get(
                    target,
                    headers={"User-Agent": "Mozilla/5.0"},
                    timeout=timeout,
                    verify=False,
                )

            if resp.status_code == 401:
                last_err = "Upstream token expired (401) — update Bearer token in Config"
                logger.warning(last_err)
                break
            if resp.status_code != 200:
                if resp.status_code == 404 and "vehicleinfo.app" not in api_url and "?" not in api_url and not api_url.endswith("="):
                    alt_target = f"{api_url.rstrip('/')}/?vehicle={rc}" if api_url.endswith("/") else f"{api_url}?vehicle={rc}"
                    alt_resp = requests.get(
                        alt_target,
                        headers={"User-Agent": "Mozilla/5.0"},
                        timeout=timeout,
                        verify=False,
                    )
                    if alt_resp.status_code == 200:
                        resp = alt_resp
                    else:
                        last_err = f"Upstream HTTP {resp.status_code} ({target})"
                        logger.warning(f"upstream status={resp.status_code} for {target}: {resp.text[:200]}")
                        time.sleep(0.4)
                        continue
                else:
                    last_err = f"Upstream HTTP {resp.status_code}"
                    logger.warning(f"upstream status={resp.status_code}: {resp.text[:200]}")
                    time.sleep(0.4)
                    continue

            payload = resp.json()
            if isinstance(payload, dict) and payload.get("success") is False and not payload.get("result") and not payload.get("data"):
                last_err = str(payload.get("message") or payload.get("error") or "Vehicle not found")
                break

            det = _unwrap_vehicle_payload(payload)
            if not isinstance(det, dict) or not det:
                last_err = "Empty vehicle payload from upstream"
                time.sleep(0.4)
                continue

            ch_val = _pick_first(det, (
                "chassis_number", "chassisNumber", "chassis", "chasi_no", "chassisNo", "chasisNo"
            ))
            ch = str(ch_val or "").strip()
            last5 = ch[-5:] if (ch and ch.upper() not in ("N/A", "NULL", "NONE") and len(ch) >= 5) else ""

            norm = {
                "chassis": ch or None,
                "chassis_last5": last5 or None,
                "engine": _pick_first(det, ("engine_number", "engineNumber", "engine", "engineNo")),
                "upstream_mobile": _pick_first(det, ("mobile_number", "mobileNumber", "mobile", "phone", "owner_mobile")),
                "manufacturer": _pick_first(det, ("maker_name", "manufacturer", "maker", "make")),
                "vehicle_model": _pick_first(det, ("maker_model", "model", "vehicle", "vehicle_model", "model_name")),
                "reg_date": _pick_first(det, ("registration_date", "regDate", "reg_date", "registrationDate")),
                "fuel_type": _pick_first(det, ("fuel_type", "fuelType", "fuel")),
                "cubic_capacity": _pick_first(det, ("cubic_capacity", "cubicCapacity", "cc")),
                "owner_name": _pick_first(det, ("owner_name", "ownerName", "owner")),
                "vehicle_class": _pick_first(det, ("vehicle_class", "vehicleClass", "vehicle_category", "category")),
                "rto_name": _pick_first(det, ("rto_name", "rtoName", "rto", "regAuthority", "rto_code")),
                "insurance_validity": _pick_first(det, ("insurance_validity", "insuranceUpto", "insurance_upto")),
                "fitness_validity": _pick_first(det, ("fitness_validity", "fitnessUpto", "fitness_upto", "puccValidUpto")),
                "color": _pick_first(det, ("color", "colour")),
                "norms_type": _pick_first(det, ("norms_type", "normsDesc", "norms")),
                "status": _pick_first(det, ("status", "rc_status", "rcStatus")) or "ACTIVE",
                "financer_name": _pick_first(det, ("financerName", "financer_name", "financer")),
                "owner_father_name": _pick_first(det, ("ownerFatherName", "owner_father_name", "father_name")),
                "pucc_number": _pick_first(det, ("puccNumber", "pucc_number", "puc_no")),
                "pucc_valid_upto": _pick_first(det, ("puccValidUpto", "pucc_valid_upto", "puc_upto")),
                "insurance_company": _pick_first(det, ("insuranceCompanyName", "insurance_company")),
                "insurance_policy_no": _pick_first(det, ("insurancePolicyNumber", "insurance_policy_no")),
                "manufacturer_year": _pick_first(det, ("manufacturerYear", "manufacturer_year", "mfg_year")),
                "reg_authority": _pick_first(det, ("regAuthority", "reg_authority")),
                "vehicle_type": _pick_first(det, ("vehicleType", "vehicle_type")),
            }
            if any(norm.get(k) for k in ("chassis", "engine", "owner_name", "vehicle_model", "manufacturer", "rto_name", "upstream_mobile")):
                return last5, norm, det, None

            last_err = "Vehicle record not found in upstream response"
        except Exception as e:
            last_err = f"Upstream error: {str(e)[:120]}"
            logger.error(f"upstream: {e}")
            time.sleep(0.4)

    return None, None, None, last_err


def fetch_mobile(rc, last5):
    if not last5:
        return None
    s = settings()
    timeout = _safe_int(s["timeout"], 10, 2, 30)
    try:
        ses = requests.Session()
        for name, val in [
            ("JSESSIONID", s["cookie_jsessionid"]),
            ("SERVERID_175", s["cookie_serverid_175"]),
            ("SERVERID_135", s["cookie_serverid_135"]),
        ]:
            if val:
                ses.cookies.set(name, val)
        ses.headers.update({"User-Agent": "Mozilla/5.0"})
        r0 = ses.get(
            "https://vahan.parivahan.gov.in/vahanservice/vahan/ui/statevalidation/homepage.xhtml",
            timeout=timeout,
        )
        vs = extract_vs(r0.text)
        if not vs:
            return None
        resp = ses.post(
            "https://vahan.parivahan.gov.in/vahanservice/vahan/ui/balanceservice/form_reschedule_fitness.xhtml",
            headers={
                "Accept": "application/xml, text/xml, */*; q=0.01",
                "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
                "Faces-Request": "partial/ajax",
                "X-Requested-With": "XMLHttpRequest",
                "Origin": "https://vahan.parivahan.gov.in",
            },
            data={
                "javax.faces.partial.ajax": "true",
                "javax.faces.source": "balanceFeesFine:validate_dtls",
                "javax.faces.partial.execute": "@all",
                "javax.faces.partial.render": "balanceFeesFine:auth_panel",
                "balanceFeesFine:validate_dtls": "balanceFeesFine:validate_dtls",
                "balanceFeesFine": "balanceFeesFine",
                "balanceFeesFine:tf_reg_no": rc,
                "balanceFeesFine:tf_chasis_no": last5,
                "javax.faces.ViewState": vs,
            },
            timeout=timeout,
        )
        return extract_mobile(resp.text)
    except Exception as e:
        logger.error(f"mobile: {e}")
        return None


# =====================================================================
#  PUBLIC API
# =====================================================================
@app.route("/info", methods=["GET"])
@require_api_key
def info():
    s = settings()
    start = time.time()
    v = re.sub(r'[^A-Z0-9]', '', request.args.get("vehicle", "").strip().upper())
    if not v or len(v) < 4:
        return jsonify({"error": "Valid vehicle required"}), 400

    refresh_flag = str(request.args.get("refresh", "")).strip().lower() in ("1", "true", "yes")
    ck = f"veh_{v}"
    cached = None if refresh_flag else cache.get(ck)
    if isinstance(cached, dict):
        out = dict(cached)
        out["cached"] = True
        out["response_time"] = round(time.time() - start, 2)
        out["brand"] = s["brand_name"]
        out["developer"] = s.get("developer") or s["brand_name"]
        return jsonify(out)

    last5, norm, raw_det, err_reason = fetch_vehicle_upstream(v)
    if not norm:
        code = 502 if err_reason and "401" in err_reason else 404
        return jsonify({
            "error": err_reason or "Vehicle not found",
            "reg_no": v,
            "brand": s["brand_name"],
            "response_time": round(time.time() - start, 2),
        }), code

    vahan_mob = fetch_mobile(v, last5) if last5 else None
    up_mob = norm.get("upstream_mobile")
    if up_mob and str(up_mob).strip().lower() in ("none", "null", "n/a", "not available", ""):
        up_mob = None
    mob = vahan_mob or up_mob

    out = {
        "reg_no": v,
        "chassis": norm.get("chassis"),
        "chassis_last5": last5,
        "engine": norm.get("engine"),
        "mobile": mob or "Not Available",
        "mobile_found": True,
        "manufacturer": norm.get("manufacturer"),
        "vehicle_model": norm.get("vehicle_model"),
        "reg_date": norm.get("reg_date"),
        "fuel_type": norm.get("fuel_type"),
        "cubic_capacity": norm.get("cubic_capacity"),
        "owner_name": norm.get("owner_name"),
        "owner_father_name": norm.get("owner_father_name"),
        "financer_name": norm.get("financer_name"),
        "vehicle_class": norm.get("vehicle_class"),
        "vehicle_type": norm.get("vehicle_type"),
        "rto_name": norm.get("rto_name"),
        "reg_authority": norm.get("reg_authority"),
        "insurance_company": norm.get("insurance_company"),
        "insurance_policy_no": norm.get("insurance_policy_no"),
        "insurance_validity": norm.get("insurance_validity"),
        "pucc_number": norm.get("pucc_number"),
        "pucc_valid_upto": norm.get("pucc_valid_upto"),
        "fitness_validity": norm.get("fitness_validity"),
        "manufacturer_year": norm.get("manufacturer_year"),
        "color": norm.get("color"),
        "norms_type": norm.get("norms_type"),
        "status": norm.get("status"),
        "raw": raw_det,
        "response_time": round(time.time() - start, 2),
        "cached": False,
        "brand": s["brand_name"],
        "developer": s.get("developer") or s["brand_name"],
    }
    cache.set(ck, out, timeout=3600 if mob else 300)
    return jsonify(out)


# =====================================================================
#  STATUS MIDDLEWARE
# =====================================================================
@app.before_request
def _status_middleware():
    if request.path == "/info" and request.method == "GET":
        try:
            r.incr(f"live:{int(time.time() // 60)}")
        except Exception:
            pass
        request._status_start = time.time()


@app.after_request
def _status_after(resp):
    if request.path == "/info" and hasattr(request, "_status_start"):
        try:
            ms = max(0, int((time.time() - request._status_start) * 1000))
            r.lpush("latency_samples", str(ms))
            r.ltrim("latency_samples", 0, 999)
        except Exception:
            pass
    return resp


# =====================================================================
#  STATUS HELPERS
# =====================================================================
def record_uptime_beat(ok: bool):
    now_dt = _utc_now()
    day = now_dt.strftime('%Y-%m-%d')
    hour = now_dt.strftime('%Y-%m-%dT%H')
    r.incr(f"uptime_total:{day}")
    r.expire(f"uptime_total:{day}", 86400 * 31)
    if ok:
        r.incr(f"uptime:{day}")
        r.expire(f"uptime:{day}", 86400 * 31)
    r.incr(f"hourly:{hour}")
    r.expire(f"hourly:{hour}", 86400 * 2)


def latency_percentiles():
    raw = r.lrange("latency_samples", 0, 999)
    if not raw:
        return {"p50": 0, "p95": 0, "p99": 0, "count": 0}
    vals = sorted(_safe_int(x, 0, 0) for x in raw)
    def pct(p):
        idx = int(len(vals) * p)
        return vals[min(idx, len(vals) - 1)]
    return {
        "p50": pct(0.50),
        "p95": pct(0.95),
        "p99": pct(0.99),
        "count": len(vals),
    }


def get_uptime_stats():
    now_dt = _utc_now()
    out = {}
    for label, days in [("24h", 1), ("7d", 7), ("30d", 30)]:
        total = 0
        ok = 0
        for i in range(days):
            d = (now_dt - timedelta(days=i)).strftime('%Y-%m-%d')
            total += _safe_int(r.get(f"uptime_total:{d}"), 0, 0)
            ok += _safe_int(r.get(f"uptime:{d}"), 0, 0)
        out[label] = round((ok / total * 100) if total else 100.0, 2)
    return out


def get_live_requests():
    now = time.time()
    cur_min = int(now // 60)
    live_1min = _safe_int(r.get(f"live:{cur_min}"), 0, 0)
    live_5min = sum(_safe_int(r.get(f"live:{cur_min - i}"), 0, 0) for i in range(5))
    today_total = _safe_int(r.get(f"analytics:{_utc_now().strftime('%Y-%m-%d')}"), 0, 0)
    return {"1min": live_1min, "5min": live_5min, "today": today_total}


def check_api_health():
    ck = "health_ping_cache"
    cached = cache.get(ck)
    if cached is not None:
        return cached
    try:
        s = settings()
        start = time.time()
        api_url = (s.get("api_url") or DEFAULT_SETTINGS["api_url"]).strip()
        if "vehicleinfo.app" in api_url:
            resp = requests.get(
                api_url,
                params={"registration_number": "DL9C0001"},
                headers=_vi_headers(s),
                timeout=5,
                verify=False,
            )
        else:
            resp = requests.get(
                api_url + "DL9C0001",
                timeout=5,
                headers={"User-Agent": "RDX-HealthCheck"},
                verify=False,
            )
        elapsed = round((time.time() - start) * 1000)
        ok = resp.status_code == 200
        result = {
            "ok": ok,
            "latency_ms": elapsed,
            "status_code": resp.status_code,
            "checked_at": _utc_now().isoformat(),
        }
    except Exception as e:
        result = {
            "ok": False,
            "latency_ms": None,
            "checked_at": _utc_now().isoformat(),
            "error": str(e)[:100],
        }
    cache.set(ck, result, timeout=60)
    return result


# =====================================================================
#  HEALTH + STATUS + ROOT
# =====================================================================
@app.route("/health")
def health():
    record_uptime_beat(True)
    return jsonify({
        "status": "ok",
        "brand": settings()["brand_name"],
        "time": _utc_now().isoformat(),
        "storage_mode": STORAGE_MODE,
        "redis": STORAGE_MODE == "redis",
    })


@app.route("/")
def root():
    s = settings()
    return Response(f"""<!DOCTYPE html><html><head><title>{s['site_title']}</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<link href="https://fonts.googleapis.com/css2?family=Plus+Jakarta+Sans:wght@500;600;700;800&family=JetBrains+Mono:wght@500;600&display=swap" rel="stylesheet">
<style>
*{{box-sizing:border-box;margin:0;padding:0}}
body{{font-family:'Plus Jakarta Sans',sans-serif;background:#f8fafc;color:#0f172a;
display:grid;place-items:center;min-height:100vh;padding:24px;
background-image:radial-gradient(#cbd5e1 1px,transparent 1px);background-size:24px 24px}}
.hero-card{{background:#ffffff;border:1px solid #e2e8f0;border-radius:20px;padding:44px 36px;
max-width:560px;width:100%;text-align:center;box-shadow:0 20px 40px -15px rgba(15,23,42,.08)}}
.pill{{display:inline-flex;align-items:center;gap:6px;background:#eef2ff;color:#4f46e5;
border:1px solid #c7d2fe;padding:6px 14px;border-radius:999px;font-size:12px;font-weight:700;margin-bottom:18px}}
h1{{font-size:36px;font-weight:800;color:#0f172a;letter-spacing:-0.8px;margin-bottom:8px}}
.sub{{color:#64748b;font-size:15px;margin-bottom:24px}}
.code-box{{background:#f1f5f9;border:1px solid #e2e8f0;border-radius:12px;padding:16px;
font-family:'JetBrains Mono',monospace;font-size:13px;color:#1e293b;text-align:left;margin-bottom:26px;line-height:1.7}}
.code-box span{{color:#4f46e5;font-weight:600}}
.links{{display:grid;grid-template-columns:repeat(3,1fr);gap:10px}}
.btn{{padding:12px 14px;border-radius:10px;text-decoration:none;font-weight:700;font-size:13px;
transition:all .15s;display:inline-flex;align-items:center;justify-content:center;gap:6px}}
.btn-blue{{background:#4f46e5;color:#fff;box-shadow:0 4px 12px rgba(79,70,229,.25)}}
.btn-blue:hover{{background:#4338ca;transform:translateY(-1px)}}
.btn-green{{background:#10b981;color:#fff;box-shadow:0 4px 12px rgba(16,185,129,.25)}}
.btn-green:hover{{background:#059669;transform:translateY(-1px)}}
.btn-slate{{background:#0f172a;color:#fff;box-shadow:0 4px 12px rgba(15,23,42,.2)}}
.btn-slate:hover{{background:#1e293b;transform:translateY(-1px)}}
.foot{{margin-top:24px;padding-top:18px;border-top:1px solid #f1f5f9;font-size:13px;color:#64748b}}
.foot a{{color:#4f46e5;text-decoration:none;font-weight:700}}
@media(max-width:480px){{.links{{grid-template-columns:1fr}}}}
</style></head><body><div class="hero-card">
<div class="pill">⚡ Enterprise VAHAN REST API</div>
<h1>👑 {s['brand_name']}</h1>
<p class="sub">High-speed Vehicle Chassis, Owner & Mobile Lookup Gateway</p>
<div class="code-box">
  <div><span>GET</span> /info?vehicle=DL9C0001</div>
  <div><span>Header:</span> X-API-Key: rdx_live_...</div>
</div>
<div class="links">
  <a href="/docs" class="btn btn-blue">📚 API Docs</a>
  <a href="/status" class="btn btn-green">📊 Live Status</a>
  <a href="/admin/login" class="btn btn-slate">🔐 Admin Panel</a>
</div>
<div class="foot">{s['brand_name']} API Gateway</div>
</div></body></html>""", mimetype="text/html")


# =====================================================================
#  STATUS PAGE HTML
# =====================================================================
STATUS_HTML = r"""
<!DOCTYPE html><html><head><title>__BRAND__ — System Status</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<link href="https://fonts.googleapis.com/css2?family=Plus+Jakarta+Sans:wght@500;600;700;800&family=JetBrains+Mono:wght@500;600&display=swap" rel="stylesheet">
<style>
*{box-sizing:border-box;margin:0;padding:0}
body{font-family:'Plus Jakarta Sans',sans-serif;background:#f8fafc;color:#0f172a;min-height:100vh}
header{background:#ffffff;border-bottom:1px solid #e2e8f0;padding:15px 28px;
display:flex;justify-content:space-between;align-items:center;position:sticky;top:0;z-index:100}
.brand{font-size:19px;font-weight:800;color:#0f172a;display:flex;align-items:center;gap:8px}
.brand span{background:#eef2ff;color:#4f46e5;font-size:11px;padding:3px 8px;border-radius:6px}
.top-links{display:flex;gap:10px;align-items:center;font-size:13px}
.top-links a{color:#475569;text-decoration:none;font-weight:600;padding:7px 12px;border-radius:8px}
.top-links a:hover{background:#f1f5f9;color:#4f46e5}
.wrap{max-width:1080px;margin:0 auto;padding:28px 20px}
.hero{background:#ffffff;border:1px solid #e2e8f0;border-radius:16px;padding:32px 24px;
text-align:center;box-shadow:0 4px 20px rgba(15,23,42,.03)}
.hero h1{font-size:28px;font-weight:800;color:#0f172a;letter-spacing:-0.5px}
.hero .sub{color:#64748b;font-size:14px;margin-top:6px}
.status-badge{display:inline-flex;align-items:center;gap:10px;padding:12px 24px;
border-radius:999px;font-weight:700;font-size:14px;margin-top:18px;
background:#ecfdf5;border:1px solid #a7f3d0;color:#047857}
.status-badge.down{background:#fef2f2;border-color:#fecaca;color:#dc2626}
.pulse{width:11px;height:11px;border-radius:50%;background:#10b981;
box-shadow:0 0 0 0 rgba(16,185,129,.6);animation:pulse 2s infinite}
@keyframes pulse{0%{box-shadow:0 0 0 0 rgba(16,185,129,.6)}
70%{box-shadow:0 0 0 10px rgba(16,185,129,0)}100%{box-shadow:0 0 0 0 rgba(16,185,129,0)}}
.status-badge.down .pulse{background:#ef4444;animation:none}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:16px;margin-top:22px}
.card{background:#ffffff;border:1px solid #e2e8f0;border-radius:14px;padding:20px;
box-shadow:0 2px 10px rgba(15,23,42,.02)}
.card .lbl{font-size:11px;color:#64748b;text-transform:uppercase;letter-spacing:.8px;font-weight:700;margin-bottom:8px}
.card .val{font-size:28px;font-weight:800;color:#0f172a;line-height:1.1}
.card .unit{font-size:13px;color:#64748b;font-weight:600;margin-left:3px}
.card .sub{font-size:12px;color:#64748b;margin-top:8px}
.section-title{font-size:15px;color:#0f172a;margin:28px 0 12px;font-weight:700}
.chart-wrap{background:#ffffff;border:1px solid #e2e8f0;border-radius:14px;padding:20px}
.chart{display:flex;align-items:flex-end;height:140px;gap:5px}
.bar{flex:1;background:#4f46e5;border-radius:4px 4px 0 0;min-height:4px;transition:all .2s;position:relative;cursor:pointer}
.bar:hover{background:#4338ca}
.bar:hover::after{content:attr(data-v);position:absolute;top:-30px;left:50%;transform:translateX(-50%);
background:#0f172a;color:#fff;padding:4px 8px;border-radius:6px;font-size:11px;white-space:nowrap}
.chart-labels{display:flex;gap:5px;margin-top:8px}
.chart-lbl{flex:1;text-align:center;font-size:10px;color:#64748b;font-family:'JetBrains Mono',monospace}
.uptime-row{display:flex;justify-content:space-between;align-items:center;padding:13px 0;border-bottom:1px solid #f1f5f9}
.uptime-row:last-child{border:0}
.uptime-lbl{font-weight:700;font-size:13px;color:#334155}
.uptime-bar{flex:1;height:8px;background:#e2e8f0;border-radius:999px;overflow:hidden;margin:0 18px}
.uptime-fill{height:100%;border-radius:999px;transition:width .5s}
.uptime-pct{font-family:'JetBrains Mono',monospace;font-weight:700;font-size:14px;min-width:65px;text-align:right}
.foot{text-align:center;padding:32px 0 16px;color:#64748b;font-size:13px}
.refresh-hint{text-align:center;color:#64748b;font-size:12px;margin-top:14px;font-family:'JetBrains Mono',monospace}
</style></head><body>
<header>
  <div class="brand">👑 __BRAND__ <span>STATUS</span></div>
  <div class="top-links">
    <a href="/">Home</a>
    <a href="/docs">Docs</a>
  </div>
</header>
<div class="wrap">
  <div class="hero">
    <h1>__BRAND__ System Status</h1>
    <div class="sub">Live API Gateway Telemetry & Uptime Monitor</div>
    <div class="status-badge" id="status-badge">
      <span class="pulse"></span>
      <span id="status-text">Checking system health...</span>
    </div>
  </div>
  <div class="grid" id="live-grid"></div>
  <div class="section-title">📈 Hourly Request Volume (Last 24 Hours)</div>
  <div class="chart-wrap">
    <div class="chart" id="hourly-chart"></div>
    <div class="chart-labels" id="hourly-labels"></div>
  </div>
  <div class="section-title">⏱️ Historical Uptime</div>
  <div class="card"><div id="uptime-rows"></div></div>
  <div class="refresh-hint">Auto-refreshes every 30s · <span id="last-update">—</span></div>
  <div class="foot">👑 __BRAND__ System Monitor</div>
</div>
<script>
async function refresh() {
  try {
    const res = await fetch('/status.json');
    const d = await res.json();
    const badge = document.getElementById('status-badge');
    const txt = document.getElementById('status-text');
    if (d.api_health && d.api_health.ok) {
      badge.className = 'status-badge';
      txt.textContent = `All Systems Operational · ${d.api_health.latency_ms}ms`;
    } else {
      badge.className = 'status-badge down';
      txt.textContent = 'Upstream Service Degraded';
    }
    document.getElementById('live-grid').innerHTML = `
      <div class="card"><div class="lbl">⚡ Live Throughput</div>
        <div class="val">${d.live['1min']}<span class="unit">req/m</span></div>
        <div class="sub">5m: ${d.live['5min']} · Today: ${Number(d.live.today || 0).toLocaleString()}</div></div>
      <div class="card"><div class="lbl">🎯 Median Latency</div>
        <div class="val">${d.latency.p50}<span class="unit">ms</span></div>
        <div class="sub">p95: ${d.latency.p95}ms · p99: ${d.latency.p99}ms</div></div>
      <div class="card"><div class="lbl">🔑 Active API Keys</div>
        <div class="val">${d.active_keys}</div>
        <div class="sub">Total provisioned: ${d.total_keys}</div></div>
      <div class="card"><div class="lbl">💚 30-Day Uptime</div>
        <div class="val">${d.uptime['30d']}<span class="unit">%</span></div>
        <div class="sub">24h: ${d.uptime['24h']}% · 7d: ${d.uptime['7d']}%</div></div>
    `;
    const chart = document.getElementById('hourly-chart');
    const labels = document.getElementById('hourly-labels');
    const hourly = d.hourly || [];
    const max = Math.max(1, ...hourly.map(x => Number(x.count || 0)));
    chart.innerHTML = hourly.map(x =>
      `<div class="bar" data-v="${x.count} req" style="height:${Math.max(4,(Number(x.count || 0)/max)*100)}%"></div>`
    ).join('');
    labels.innerHTML = hourly.map((x, i) =>
      `<div class="chart-lbl">${i % 4 === 0 ? String(x.hour || '').slice(11)+'h' : ''}</div>`
    ).join('');
    document.getElementById('uptime-rows').innerHTML = ['24h','7d','30d'].map(k => {
      const pct = Number(d.uptime[k] || 0);
      const color = pct >= 99 ? '#10b981' : pct >= 95 ? '#f59e0b' : '#ef4444';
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

@app.route("/status")
def status_page():
    s = settings()
    html = (STATUS_HTML
            .replace("__BRAND__", s["brand_name"])
)
    return Response(html, mimetype="text/html")


@app.route("/status.json")
def status_json():
    keys = list(r.hgetall("apikey_index").keys())
    active = 0
    for kid in keys:
        d = r.hgetall(f"apikey:{kid}")
        if d and d.get("active") == "1" and not is_expired(d):
            active += 1
    now_dt = _utc_now()
    hourly = []
    for i in range(23, -1, -1):
        h = (now_dt - timedelta(hours=i)).strftime('%Y-%m-%dT%H')
        hourly.append({"hour": h, "count": _safe_int(r.get(f"hourly:{h}"), 0, 0)})
    return jsonify({
        "api_health": check_api_health(),
        "live": get_live_requests(),
        "latency": latency_percentiles(),
        "uptime": get_uptime_stats(),
        "hourly": hourly,
        "active_keys": active,
        "total_keys": len(keys),
        "storage_mode": STORAGE_MODE,
        "brand": settings()["brand_name"],
        "time": now_dt.isoformat(),
    })


# =====================================================================
#  LOGIN
# =====================================================================
LOGIN_HTML = """
<!DOCTYPE html><html><head><title>RDX KING — Admin Sign In</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<link href="https://fonts.googleapis.com/css2?family=Plus+Jakarta+Sans:wght@500;600;700;800&display=swap" rel="stylesheet">
<style>
*{box-sizing:border-box;margin:0;padding:0}
body{font-family:'Plus Jakarta Sans',sans-serif;background:#f8fafc;color:#0f172a;
display:grid;place-items:center;min-height:100vh;padding:20px;
background-image:radial-gradient(#cbd5e1 1px,transparent 1px);background-size:24px 24px}
.card{background:#ffffff;border:1px solid #e2e8f0;border-radius:18px;padding:40px 34px;
width:100%;max-width:400px;box-shadow:0 20px 45px -15px rgba(15,23,42,.1)}
.badge-top{display:inline-block;background:#eef2ff;color:#4f46e5;font-size:11px;
font-weight:700;padding:5px 12px;border-radius:999px;letter-spacing:.5px;margin-bottom:12px}
.logo{font-size:26px;font-weight:800;color:#0f172a;letter-spacing:-0.5px;margin-bottom:4px}
.sub{color:#64748b;font-size:13px;margin-bottom:28px}
label{display:block;font-size:12px;color:#334155;margin-bottom:6px;font-weight:700}
input{width:100%;padding:12px 14px;margin-bottom:18px;background:#f8fafc;
border:1px solid #cbd5e1;color:#0f172a;border-radius:10px;font-size:14px;transition:all .15s}
input:focus{outline:none;background:#fff;border-color:#4f46e5;box-shadow:0 0 0 3px rgba(79,70,229,.15)}
button{width:100%;padding:13px;background:#4f46e5;color:#ffffff;border:0;border-radius:10px;
cursor:pointer;font-weight:700;font-size:14px;box-shadow:0 6px 16px rgba(79,70,229,.28);transition:all .15s}
button:hover{background:#4338ca;transform:translateY(-1px)}
.err{background:#fef2f2;border:1px solid #fecaca;color:#dc2626;padding:11px 14px;
border-radius:10px;font-size:13px;font-weight:600;margin-bottom:18px;text-align:center}
.foot{text-align:center;margin-top:24px;padding-top:16px;border-top:1px solid #f1f5f9;font-size:12px;color:#64748b}
.foot a{color:#4f46e5;text-decoration:none;font-weight:700}
</style></head><body><div class="card">
<div class="badge-top">🔐 SECURE GATEWAY</div>
<div class="logo">👑 RDX KING</div><div class="sub">Sign in to manage API keys & routing</div>{{ERR | safe}}
<form method="POST">
<label>Admin Username</label><input name="username" placeholder="Enter username" required>
<label>Password</label><input name="password" type="password" placeholder="••••••••" required>
<button type="submit">Sign In to Console →</button></form>
<div class="foot">👑 RDX KING Enterprise Console</div>
</div></body></html>
"""


@app.route("/admin/login", methods=["GET", "POST"])
def admin_login():
    if request.method == "POST":
        env_user = os.environ.get("ADMIN_USERNAME", "").strip()
        env_pass = os.environ.get("ADMIN_PASSWORD", "").strip()
        form_user = (request.form.get("username") or "").strip()
        form_pass = (request.form.get("password") or "").strip()
        if not env_user or not env_pass:
            return render_template_string(
                LOGIN_HTML,
                ERR=Markup('<div class="err">⚠️ Set ADMIN_USERNAME & ADMIN_PASSWORD in Render Env</div>'),
            )
        if form_user == env_user and form_pass == env_pass:
            session["admin"] = True
            audit("admin.login", request.remote_addr or "")
            return redirect(url_for("admin_dashboard"))
        return render_template_string(
            LOGIN_HTML,
            ERR=Markup('<div class="err">❌ Invalid username or password</div>'),
        )
    return render_template_string(LOGIN_HTML, ERR=Markup(""))


@app.route("/admin/logout")
def admin_logout():
    session.pop("admin", None)
    return redirect(url_for("admin_login"))


# =====================================================================
#  ENTERPRISE DASHBOARD HTML (v6.0)
# =====================================================================
DASHBOARD_HTML = r"""
<!DOCTYPE html><html><head><title>RDX KING — Enterprise API Control Panel</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<link href="https://fonts.googleapis.com/css2?family=Plus+Jakarta+Sans:wght@400;500;600;700;800&family=JetBrains+Mono:wght@400;500;600&display=swap" rel="stylesheet">
<style>
*{box-sizing:border-box;margin:0;padding:0}
body{font-family:'Plus Jakarta Sans',sans-serif;background:#f4f6fb;color:#0f172a;min-height:100vh}

header{background:#ffffff;border-bottom:1px solid #e2e8f0;padding:13px 24px;
display:flex;justify-content:space-between;align-items:center;position:sticky;top:0;z-index:100;
box-shadow:0 1px 4px rgba(15,23,42,.04)}
.brand{font-size:18px;font-weight:800;color:#0f172a;display:flex;align-items:center;gap:10px;letter-spacing:-0.3px}
.brand-badge{background:linear-gradient(135deg,#4f46e5,#0284c7);color:#ffffff;font-size:10px;
font-weight:800;padding:3px 9px;border-radius:999px;letter-spacing:.6px;text-transform:uppercase}
.top-links{display:flex;gap:8px;align-items:center;flex-wrap:wrap}
.nav-pill{color:#334155;text-decoration:none;font-size:12.5px;font-weight:600;padding:7px 12px;
border-radius:8px;background:#f8fafc;border:1px solid #e2e8f0;transition:all .15s}
.nav-pill:hover{background:#eef2ff;color:#4f46e5;border-color:#c7d2fe}
.logout-btn{background:#fef2f2;color:#dc2626;border:1px solid #fecaca;padding:7px 13px;
border-radius:8px;text-decoration:none;font-weight:700;font-size:12px;transition:all .15s}
.logout-btn:hover{background:#ef4444;color:#ffffff}

.wrap{max-width:1380px;margin:0 auto;padding:20px}
padding:11px 16px;border-radius:12px;margin-bottom:16px;font-size:12.5px;font-weight:600}

.kpi-strip{display:grid;grid-template-columns:repeat(auto-fit,minmax(190px,1fr));gap:12px;margin-bottom:18px}
.kpi{background:#ffffff;border:1px solid #e2e8f0;border-radius:14px;padding:16px 18px;
box-shadow:0 2px 8px rgba(15,23,42,.02)}
.kpi .k-lbl{font-size:11px;font-weight:700;color:#64748b;text-transform:uppercase;letter-spacing:.6px}
.kpi .k-val{font-size:26px;font-weight:800;margin-top:6px;color:#0f172a}
.kpi .k-sub{font-size:11.5px;color:#64748b;margin-top:4px}

.tabs{display:flex;gap:6px;margin-bottom:18px;flex-wrap:wrap;background:#ffffff;
padding:7px;border-radius:14px;border:1px solid #e2e8f0;box-shadow:0 2px 8px rgba(15,23,42,.02)}
.tab{padding:9px 15px;background:transparent;border:0;color:#64748b;border-radius:9px;
cursor:pointer;font-weight:700;font-size:13px;font-family:'Plus Jakarta Sans',sans-serif;transition:all .15s}
.tab:hover{color:#0f172a;background:#f1f5f9}
.tab.active{background:#4f46e5;color:#ffffff;box-shadow:0 4px 12px rgba(79,70,229,.22)}

.panel{background:#ffffff;border:1px solid #e2e8f0;border-radius:16px;padding:24px;
margin-bottom:18px;display:none;box-shadow:0 4px 20px -6px rgba(15,23,42,.04)}
.panel.active{display:block;animation:fadeIn .18s ease}
@keyframes fadeIn{from{opacity:0;transform:translateY(4px)}to{opacity:1;transform:none}}
.panel-head{display:flex;justify-content:space-between;align-items:flex-start;margin-bottom:20px;
padding-bottom:14px;border-bottom:1px solid #f1f5f9;flex-wrap:wrap;gap:10px}
.panel h2{font-size:18px;font-weight:800;color:#0f172a}
.panel .desc{color:#64748b;font-size:13px;margin-top:3px}

.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(210px,1fr));gap:14px}
.field{display:flex;flex-direction:column;gap:6px}
.field label{font-size:11px;color:#475569;text-transform:uppercase;letter-spacing:.6px;font-weight:700}
.field input,.field select,.field textarea{padding:10px 13px;background:#f8fafc;
border:1px solid #cbd5e1;color:#0f172a;border-radius:9px;font-size:13px;
font-family:'JetBrains Mono',monospace;transition:all .15s}
.field input:focus,.field select:focus{outline:none;background:#ffffff;border-color:#4f46e5;
box-shadow:0 0 0 3px rgba(79,70,229,.12)}

.btn{padding:10px 15px;border:0;border-radius:9px;font-weight:700;font-size:13px;
cursor:pointer;font-family:'Plus Jakarta Sans',sans-serif;transition:all .15s;
text-decoration:none;display:inline-flex;align-items:center;justify-content:center;gap:6px}
.btn:hover{transform:translateY(-1px)}
.btn-primary{background:#4f46e5;color:#ffffff;box-shadow:0 4px 12px rgba(79,70,229,.22)}
.btn-primary:hover{background:#4338ca}
.btn-success{background:#10b981;color:#ffffff}
.btn-success:hover{background:#059669}
.btn-info{background:#0284c7;color:#ffffff}
.btn-info:hover{background:#0369a1}
.btn-warning{background:#f59e0b;color:#ffffff}
.btn-warning:hover{background:#d97706}
.btn-danger{background:#ef4444;color:#ffffff}
.btn-danger:hover{background:#dc2626}
.btn-secondary{background:#f1f5f9;color:#334155;border:1px solid #cbd5e1}
.btn-secondary:hover{background:#e2e8f0}
.btn-sm{padding:6px 10px;font-size:11px;border-radius:7px}

.table-wrap{overflow-x:auto;border:1px solid #e2e8f0;border-radius:12px;margin-top:12px}
table{width:100%;border-collapse:collapse;font-size:13px;background:#ffffff}
th{text-align:left;padding:12px;background:#f8fafc;color:#475569;font-size:11px;
text-transform:uppercase;letter-spacing:.6px;font-weight:700;
border-bottom:1px solid #e2e8f0;cursor:pointer;user-select:none;white-space:nowrap}
th:hover{color:#4f46e5;background:#f1f5f9}
td{padding:12px;border-bottom:1px solid #f1f5f9;vertical-align:middle}
tr:last-child td{border-bottom:0}
tr:hover td{background:#f8fafc}
.k-id{font-family:'JetBrains Mono',monospace;font-size:11px;color:#64748b}
.k-label{font-weight:700;color:#0f172a}

.badge{padding:4px 10px;border-radius:999px;font-size:10.5px;font-weight:700;
text-transform:uppercase;display:inline-block;letter-spacing:.35px}
.b-on{background:#dcfce7;color:#15803d;border:1px solid #bbf7d0}
.b-off{background:#fee2e2;color:#b91c1c;border:1px solid #fecaca}
.b-plan{background:#eef2ff;color:#4338ca;border:1px solid #c7d2fe}
.b-exp{background:#fef3c7;color:#b45309;border:1px solid #fde68a}

.usage-bar{width:84px;height:6px;background:#e2e8f0;border-radius:999px;
overflow:hidden;display:inline-block;vertical-align:middle;margin-right:6px}
.usage-fill{height:100%;border-radius:999px}
.usage-ok{background:#10b981}
.usage-warn{background:#f59e0b}
.usage-full{background:#ef4444}

.newkey{background:#ecfdf5;border:1px solid #6ee7b7;border-radius:12px;padding:16px 18px;
margin-top:16px;font-family:'JetBrains Mono',monospace;font-size:13px;
word-break:break-all;color:#065f46;position:relative;box-shadow:0 4px 14px rgba(16,185,129,.1)}
.newkey .close-x{position:absolute;top:10px;right:14px;cursor:pointer;font-size:16px;color:#047857;font-weight:700}

.toast{position:fixed;bottom:22px;right:22px;background:#0f172a;color:#ffffff;
padding:12px 20px;border-radius:10px;font-weight:700;font-size:13px;
box-shadow:0 10px 25px rgba(15,23,42,.25);transform:translateY(120px);
transition:transform .25s ease;z-index:9999}
.toast.show{transform:translateY(0)}
.toast.ok{background:#10b981}
.toast.err{background:#ef4444}

.tele{text-align:center;padding:20px 0 8px;color:#64748b;font-size:13px}
.tele a{color:#4f46e5;text-decoration:none;font-weight:700}
.row{display:flex;gap:10px;flex-wrap:wrap;align-items:center;margin-top:16px}
.search-bar{display:flex;gap:10px;margin-top:18px;flex-wrap:wrap}
.search-bar input{flex:1;min-width:200px;padding:10px 14px;background:#f8fafc;
border:1px solid #cbd5e1;color:#0f172a;border-radius:9px;font-size:13px}
.search-bar input:focus{outline:none;background:#fff;border-color:#4f46e5}
.checkbox-col{width:32px;text-align:center}

.audit-row{padding:11px 12px;border-bottom:1px solid #f1f5f9;font-size:12px;
display:flex;gap:12px;align-items:center;flex-wrap:wrap}
.audit-row:hover{background:#f8fafc}
.audit-row .ts{color:#64748b;font-family:'JetBrains Mono',monospace;min-width:145px}
.audit-row .act{background:#eef2ff;color:#4f46e5;padding:2px 8px;border-radius:6px;font-weight:700}
.chart{display:flex;align-items:flex-end;height:160px;gap:10px;padding:18px;
background:#f8fafc;border:1px solid #e2e8f0;border-radius:12px;margin-top:12px}
.bar{flex:1;background:#4f46e5;border-radius:6px 6px 0 0;min-height:4px;position:relative;transition:all .2s}
.bar:hover{background:#4338ca}
.bar:hover::after{content:attr(data-v);position:absolute;top:-28px;left:50%;
transform:translateX(-50%);background:#0f172a;color:#fff;padding:4px 8px;border-radius:6px;font-size:11px;white-space:nowrap}
.bar-lbl{text-align:center;font-size:11px;color:#64748b;margin-top:6px;font-family:'JetBrains Mono',monospace}
</style></head><body>

<header>
  <div class="brand">👑 RDX KING <span class="brand-badge">ENTERPRISE v6.0</span></div>
  <div class="top-links">
    <a href="/docs" target="_blank" class="nav-pill">📚 Docs</a>
    <a href="/status" target="_blank" class="nav-pill">📊 Status</a>
    <a href="/admin/logout" class="logout-btn">Logout</a>
  </div>
</header>

<div class="wrap">
  <div class="kpi-strip" id="top-kpis">
    <div class="kpi"><div class="k-lbl">Total API Keys</div><div class="k-val" id="kpi-total">—</div><div class="k-sub">Provisioned clients</div></div>
    <div class="kpi"><div class="k-lbl">Active Keys</div><div class="k-val" style="color:#10b981" id="kpi-active">—</div><div class="k-sub">Valid &amp; unexpired</div></div>
    <div class="kpi"><div class="k-lbl">Requests Today</div><div class="k-val" style="color:#0284c7" id="kpi-today">—</div><div class="k-sub">UTC daily traffic</div></div>
    <div class="kpi"><div class="k-lbl">All-Time Hits</div><div class="k-val" style="color:#4f46e5" id="kpi-alltime">—</div><div class="k-sub">Cumulative lookups</div></div>
  </div>

  <div class="tabs">
    <button class="tab active" onclick="switchTab('keys',this)">🔑 API Keys</button>
    <button class="tab" onclick="switchTab('config',this)">⚙️ Configuration</button>
    <button class="tab" onclick="switchTab('branding',this)">🎨 Branding</button>
    <button class="tab" onclick="switchTab('tester',this)">🧪 Live Tester</button>
    <button class="tab" onclick="switchTab('stats',this)">📊 Analytics</button>
    <button class="tab" onclick="switchTab('audit',this)">📜 Audit Log</button>
    <button class="tab" onclick="switchTab('pages',this)">🌐 Public Pages</button>
  </div>

  <div class="panel active" id="p-keys">
    <div class="panel-head">
      <div>
        <h2>🔑 API Key Management</h2>
        <div class="desc">Generate keys, renew validity days, adjust plans/quotas, pause/enable, or rotate secrets. Expired keys stay visible so you can renew them anytime.</div>
      </div>
    </div>
    <div class="grid">
      <div class="field"><label>Client / Label</label>
        <input id="k-label" placeholder="e.g. client-bot-01"></div>
      <div class="field"><label>Subscription Plan</label>
        <select id="k-plan" onchange="syncPlanLimit()">
          <option value="free">Free — 100 req/day</option>
          <option value="basic">Basic — 1,000 req/day</option>
          <option value="pro">Pro — 10,000 req/day</option>
          <option value="unlimited">Unlimited — 999,999 req/day</option>
        </select></div>
      <div class="field"><label>Daily Quota Limit</label>
        <input id="k-limit" type="number" min="1" value="100"></div>
      <div class="field"><label>Validity Days (0 = Lifetime)</label>
        <input id="k-days" type="number" min="0" value="30"></div>
      <div class="field"><label>Internal Notes</label>
        <input id="k-notes" placeholder="Client ID / Payment ref"></div>
      <div class="field"><label>Custom Key (Optional — blank = Auto rdx_)</label>
        <input id="k-custom" placeholder="e.g. RDX-VIP-USER-1"></div>
    </div>
    <div class="row">
      <button class="btn btn-primary" onclick="createKey()">➕ Generate API Key</button>
      <button class="btn btn-info" onclick="exportCSV()">📥 Export CSV</button>
      <button class="btn btn-secondary" onclick="loadKeys()">🔄 Refresh List</button>
    </div>
    <div id="newkey-box"></div>

    <div class="search-bar">
      <input id="search" placeholder="🔍 Filter by label or key ID..." oninput="renderKeys()">
      <select id="filter-status" onchange="renderKeys()" style="padding:10px 14px;
        background:#f8fafc;border:1px solid #cbd5e1;color:#0f172a;border-radius:9px;font-size:13px;font-weight:600">
        <option value="">All Statuses</option>
        <option value="active">Active Only</option>
        <option value="disabled">Disabled Only</option>
        <option value="expired">Expired Only</option>
      </select>
      <button class="btn btn-danger btn-sm" onclick="bulkDelete()">🗑 Delete Selected</button>
    </div>

    <div class="table-wrap">
      <table>
        <thead><tr>
          <th class="checkbox-col"><input type="checkbox" id="sel-all" onchange="toggleAll(this)"></th>
          <th onclick="sortBy('label')">Client Label ↕</th>
          <th onclick="sortBy('plan')">Plan ↕</th>
          <th onclick="sortBy('active')">Status ↕</th>
          <th onclick="sortBy('used_today')">Today's Quota ↕</th>
          <th onclick="sortBy('expires_at')">Expiry ↕</th>
          <th onclick="sortBy('total_requests')">Total Hits ↕</th>
          <th>Quick Actions</th>
        </tr></thead>
        <tbody id="keys-rows"></tbody>
      </table>
    </div>
  </div>

  <div class="panel" id="p-config">
    <div class="panel-head">
      <div>
        <h2>⚙️ Gateway, Upstream Token & Rate-Limit Configuration</h2>
        <div class="desc">Update VehicleInfo Bearer token, upstream URL, or rate limits live without restarting.</div>
      </div>
    </div>
    <div class="grid">
      <div class="field"><label>Upstream Vehicle API URL</label><input id="c-api_url"></div>
      <div class="field"><label>VehicleInfo X-API-Key</label><input id="c-vi_api_key"></div>
      <div class="field"><label>Request Timeout (sec)</label><input id="c-timeout" type="number" min="1"></div>
      <div class="field"><label>Max Retries</label><input id="c-retries" type="number" min="1"></div>
      <div class="field"><label>Per-Minute Rate Limit</label><input id="c-rate_min" type="number" min="1"></div>
      <div class="field"><label>5-Minute Burst Limit</label><input id="c-rate_5min" type="number" min="1"></div>
      <div class="field"><label>Default Key Expiry (Days)</label><input id="c-default_key_days" type="number" min="0"></div>
      <div class="field"><label>Maintenance Mode</label>
        <select id="c-maintenance"><option value="0">OFF (Operational)</option><option value="1">ON (503 Maintenance)</option></select></div>
    </div>
    <div class="field" style="margin-top:14px">
      <label>VehicleInfo Authorization Bearer Token (Update here if 401 expires)</label>
      <input id="c-vi_bearer" placeholder="Bearer eyJhbGci...">
    </div>
    <h2 style="font-size:15px;margin:24px 0 12px;color:#334155">🍪 Parivahan / VAHAN Session Cookies (Optional Mobile Lookup)</h2>
    <div class="grid">
      <div class="field"><label>JSESSIONID</label><input id="c-cookie_jsessionid" placeholder="Paste JSESSIONID"></div>
      <div class="field"><label>SERVERID_175</label><input id="c-cookie_serverid_175" placeholder="Paste SERVERID_175"></div>
      <div class="field"><label>SERVERID_135</label><input id="c-cookie_serverid_135" placeholder="Paste SERVERID_135"></div>
    </div>
    <div class="row"><button class="btn btn-success" onclick="saveConfig()">💾 Save Configuration</button></div>
  </div>

  <div class="panel" id="p-branding">
    <div class="panel-head">
      <div>
        <h2>🎨 White-Label Branding</h2>
        <div class="desc">Customize brand identity shown on landing page, JSON responses, and docs.</div>
      </div>
    </div>
    <div class="grid">
      <div class="field"><label>Brand Name</label><input id="c-brand_name"></div>
      <div class="field"><label>Developer Name</label><input id="c-developer" placeholder="RDX KING"></div>
      <div class="field"><label>Browser Tab Title</label><input id="c-site_title"></div>
    </div>
    <div class="row">
      <button class="btn btn-success" onclick="saveBranding()">💾 Save Branding</button>
      <a href="/" target="_blank" class="btn btn-info">👁 Preview Landing Page</a>
    </div>
  </div>

  <div class="panel" id="p-tester">
    <div class="panel-head">
      <div>
        <h2>🧪 Live API Playground</h2>
        <div class="desc">Send real test requests to /info and inspect latency + JSON payload.</div>
      </div>
    </div>
    <div class="grid">
      <div class="field"><label>X-API-Key</label><input id="t-key" placeholder="rdx_..."></div>
      <div class="field"><label>Registration Number</label><input id="t-vehicle" value="UP74L9084"></div>
    </div>
    <div class="row"><button class="btn btn-success" onclick="testApi()">🚀 Execute Request</button></div>
    <pre id="t-json" style="background:#f8fafc;border:1px solid #cbd5e1;
      padding:18px;border-radius:12px;font-family:'JetBrains Mono',monospace;
      font-size:12px;color:#0f172a;overflow-x:auto;margin-top:16px;max-height:500px;line-height:1.6">// JSON response will appear here...</pre>
  </div>

  <div class="panel" id="p-stats">
    <div class="panel-head">
      <div>
        <h2>📊 Traffic & Usage Analytics</h2>
        <div class="desc">Real-time key statistics and 7-day request volume breakdown.</div>
      </div>
    </div>
    <h3 style="font-size:14px;margin-top:8px;color:#334155">7-Day Request Volume</h3>
    <div class="chart" id="chart"></div>
    <div id="chart-labels" style="display:flex;gap:10px;margin-top:6px"></div>
  </div>

  <div class="panel" id="p-audit">
    <div class="panel-head">
      <div>
        <h2>📜 Security & Admin Audit Log</h2>
        <div class="desc">Immutable log of the last 500 administrative actions.</div>
      </div>
      <button class="btn btn-secondary btn-sm" onclick="loadAudit()">🔄 Refresh Log</button>
    </div>
    <div id="audit-log"></div>
  </div>

  <div class="panel" id="p-pages">
    <div class="panel-head">
      <div>
        <h2>🌐 Public Endpoints & Portals</h2>
        <div class="desc">Quick links to developer documentation, live status, and OpenAPI schema.</div>
      </div>
    </div>
    <div class="row">
      <a href="/" target="_blank" class="btn btn-primary">🏠 Landing Portal</a>
      <a href="/docs" target="_blank" class="btn btn-info">📚 Interactive Swagger Docs</a>
      <a href="/status" target="_blank" class="btn btn-success">📊 Public Status Page</a>
      <a href="/openapi.json" target="_blank" class="btn btn-warning">📄 OpenAPI 3.0 JSON</a>
    </div>
  </div>

  <div class="tele">👑 RDX KING Enterprise API Gateway</div>
</div>
<div class="toast" id="toast"></div>

<script>
let ALL_KEYS = [];
let SORT_KEY = 'created', SORT_DIR = -1;
let CFG = {};
const PLAN_LIMITS = {free:100,basic:1000,pro:10000,unlimited:999999};

function esc(s) {
  return String(s ?? '').replace(/[&<>"']/g, m => ({
    '&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'
  }[m]));
}

function toast(m, type='ok') {
  const t = document.getElementById('toast');
  t.textContent = m;
  t.className = 'toast show ' + type;
  clearTimeout(window._toastTimer);
  window._toastTimer = setTimeout(() => { t.className = 'toast'; }, 2600);
}

function copyKeyFromBtn(btn) {
  const txt = btn.getAttribute('data-key') || '';
  if (navigator.clipboard && navigator.clipboard.writeText) {
    navigator.clipboard.writeText(txt).then(() => toast('Copied to clipboard ✓', 'ok')).catch(() => fallbackCopy(txt));
  } else {
    fallbackCopy(txt);
  }
}

function fallbackCopy(txt) {
  const ta = document.createElement('textarea');
  ta.value = txt;
  document.body.appendChild(ta);
  ta.select();
  document.execCommand('copy');
  document.body.removeChild(ta);
  toast('Copied to clipboard ✓', 'ok');
}

function renderKeyBanner(title, rawKey) {
  document.getElementById('newkey-box').innerHTML = `
    <div class="newkey"><span class="close-x" onclick="this.parentElement.remove()">✕</span>
    <b>${esc(title)}</b><br><br>
    <div style="display:flex;gap:10px;align-items:center;flex-wrap:wrap">
      <code style="background:#fff;padding:8px 12px;border-radius:8px;border:1px solid #a7f3d0;font-size:13px">${esc(rawKey)}</code>
      <button type="button" class="btn btn-success btn-sm" data-key="${esc(rawKey)}" onclick="copyKeyFromBtn(this)">📋 Copy Key</button>
    </div></div>`;
  const tKey = document.getElementById('t-key');
  if (tKey && !tKey.value) tKey.value = rawKey;
}

function switchTab(id, el) {
  document.querySelectorAll('.tab').forEach(x => x.classList.remove('active'));
  document.querySelectorAll('.panel').forEach(x => x.classList.remove('active'));
  if (el) el.classList.add('active');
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
  return Boolean(k.expires_at && new Date(k.expires_at) < new Date());
}

function renderKeys() {
  const q = (document.getElementById('search').value || '').toLowerCase().trim();
  const f = document.getElementById('filter-status').value;
  let rows = ALL_KEYS.filter(k => {
    const lbl = String(k.label || '').toLowerCase();
    const kid = String(k.id || '').toLowerCase();
    if (q && !lbl.includes(q) && !kid.includes(q)) return false;
    if (f === 'active' && (k.active !== '1' || isExpired(k))) return false;
    if (f === 'disabled' && k.active === '1') return false;
    if (f === 'expired' && !isExpired(k)) return false;
    return true;
  });
  rows.sort((a, b) => {
    const av = a[SORT_KEY], bv = b[SORT_KEY];
    if (typeof av === 'number' && typeof bv === 'number') return (av - bv) * SORT_DIR;
    return String(av ?? '').localeCompare(String(bv ?? '')) * SORT_DIR;
  });
  document.getElementById('keys-rows').innerHTML = rows.length ? rows.map(k => {
    const lim = Math.max(1, Number(k.daily_limit || 100));
    const used = Number(k.used_today || 0);
    const pct = Math.min(100, (used / lim) * 100);
    const cls = pct >= 100 ? 'usage-full' : pct >= 80 ? 'usage-warn' : 'usage-ok';
    const exp = isExpired(k);
    const expBadge = !k.expires_at
      ? '<span style="color:#64748b;font-size:12px">Lifetime</span>'
      : exp
      ? '<span class="badge b-exp">EXPIRED</span>'
      : `<span style="font-size:12px;font-family:'JetBrains Mono',monospace">${esc(String(k.expires_at).slice(0,10))}</span>`;
    const isActive = k.active === '1' && !exp;
    return `<tr>
      <td class="checkbox-col"><input type="checkbox" class="key-cb" data-id="${esc(k.id)}"></td>
      <td><div class="k-label">${esc(k.label)}</div><div class="k-id">ID: ${esc(k.id)}</div></td>
      <td><span class="badge b-plan">${esc(k.plan)}</span></td>
      <td><span class="badge ${isActive?'b-on':'b-off'}">${exp?'EXPIRED':k.active==='1'?'ACTIVE':'DISABLED'}</span></td>
      <td><div class="usage-bar"><div class="usage-fill ${cls}" style="width:${pct}%"></div></div>
        <span class="k-id">${used}/${lim}</span></td>
      <td>${expBadge}</td>
      <td><b>${esc(k.total_requests)}</b></td>
      <td>
        <div style="display:flex;gap:5px;flex-wrap:wrap">
          <button type="button" class="btn btn-info btn-sm" onclick="renewKeyDays('${esc(k.id)}','${esc(k.label)}')" title="Extend Validity Days">📅 +Days</button>
          <button type="button" class="btn btn-primary btn-sm" onclick="upgradeKey('${esc(k.id)}','${esc(k.label)}')" title="Upgrade Plan">⬆ Plan</button>
          <button type="button" class="btn ${k.active==='1'?'btn-warning':'btn-success'} btn-sm" onclick="toggleKey('${esc(k.id)}',${k.active==='1'})">
            ${k.active==='1'?'⏸ Pause':'▶ Enable'}</button>
          <button type="button" class="btn btn-secondary btn-sm" onclick="rotateKey('${esc(k.id)}','${esc(k.label)}')" title="Rotate Secret">🔄 Rotate</button>
          <button type="button" class="btn btn-danger btn-sm" onclick="deleteKey('${esc(k.id)}','${esc(k.label)}')" title="Delete">🗑</button>
        </div>
      </td>
    </tr>`;
  }).join('') : '<tr><td colspan="8" style="text-align:center;padding:28px;color:#64748b">No API keys found matching filter.</td></tr>';
}

async function loadKeys() {
  try {
    const res = await fetch('/admin/api/keys');
    if (!res.ok) return;
    const d = await res.json();
    ALL_KEYS = Array.isArray(d.keys) ? d.keys : [];
    renderKeys();
  } catch (e) {
    console.error(e);
  }
}

async function createKey() {
  const label = document.getElementById('k-label').value.trim();
  if (!label) return toast('Client label is required', 'err');
  const body = {
    label,
    plan: document.getElementById('k-plan').value,
    daily_limit: Math.max(1, parseInt(document.getElementById('k-limit').value, 10) || 100),
    days: Math.max(0, parseInt(document.getElementById('k-days').value, 10) || 0),
    notes: document.getElementById('k-notes').value.trim(),
    custom_key: (document.getElementById('k-custom')?.value || '').trim()
  };
  const res = await fetch('/admin/api/keys', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify(body)
  });
  const d = await res.json();
  if (!res.ok) return toast(d.error || 'Failed to create key', 'err');
  renderKeyBanner('✅ API Key Generated (Save it now — shown only once):', d.key);
  toast('New API key created ✓', 'ok');
  document.getElementById('k-label').value = '';
  document.getElementById('k-notes').value = '';
  const kc = document.getElementById('k-custom'); if (kc) kc.value = '';
  loadKeys();
  loadStats();
}

async function renewKeyDays(id, label) {
  const daysInput = prompt(`Set validity days from today for "${label}"\n(Enter 0 for Lifetime, or e.g. 30 for 30 days):`, '30');
  if (daysInput === null) return;
  const days = parseInt(daysInput.trim(), 10);
  if (isNaN(days) || days < 0) return toast('Enter 0 or a positive number of days', 'err');
  const expires_at = days === 0 ? '' : new Date(Date.now() + days * 86400000).toISOString();
  const res = await fetch('/admin/api/keys/' + encodeURIComponent(id), {
    method: 'PATCH',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({expires_at, active: true})
  });
  if (!res.ok) return toast('Could not update expiry', 'err');
  toast(days === 0 ? `"${label}" set to Lifetime` : `"${label}" extended for ${days} days`, 'ok');
  loadKeys();
}

async function upgradeKey(id, label) {
  const choice = prompt(`Upgrade "${label}"\n\nEnter plan: free / basic / pro / unlimited\nOr custom daily limit (e.g. 5000):`, 'pro');
  if (!choice) return;
  const trimmed = choice.trim().toLowerCase();
  let patch = {};
  if (Object.prototype.hasOwnProperty.call(PLAN_LIMITS, trimmed)) {
    patch = { plan: trimmed, daily_limit: PLAN_LIMITS[trimmed] };
  } else if (/^\d+$/.test(trimmed) && parseInt(trimmed, 10) > 0) {
    patch = { daily_limit: parseInt(trimmed, 10) };
  } else {
    return toast('Invalid plan or number', 'err');
  }
  const res = await fetch('/admin/api/keys/' + encodeURIComponent(id), {
    method: 'PATCH',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify(patch)
  });
  if (!res.ok) return toast('Upgrade failed', 'err');
  toast(`Updated "${label}" → ${trimmed}`, 'ok');
  loadKeys();
}

async function toggleKey(id, active) {
  const res = await fetch('/admin/api/keys/' + encodeURIComponent(id), {
    method: 'PATCH',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({active: !active})
  });
  if (!res.ok) return toast('Status update failed', 'err');
  toast(active ? 'Key paused' : 'Key enabled', 'ok');
  loadKeys();
}

async function rotateKey(id, label) {
  if (!confirm(`Rotate secret for "${label}"?\nThe old key will stop working immediately.`)) return;
  const res = await fetch('/admin/api/keys/' + encodeURIComponent(id) + '/rotate', {method: 'POST'});
  const d = await res.json();
  if (!res.ok) return toast(d.error || 'Rotation failed', 'err');
  renderKeyBanner(`🔄 Key Rotated for "${label}" (Old key revoked):`, d.key);
  toast('Key rotated ✓', 'ok');
  loadKeys();
}

async function deleteKey(id, label) {
  if (!confirm(`Permanently delete "${label}"?`)) return;
  const res = await fetch('/admin/api/keys/' + encodeURIComponent(id), {method: 'DELETE'});
  if (!res.ok) return toast('Delete failed', 'err');
  toast('Key deleted', 'ok');
  loadKeys();
  loadStats();
}

function toggleAll(cb) {
  document.querySelectorAll('.key-cb').forEach(x => { x.checked = cb.checked; });
}

async function bulkDelete() {
  const ids = [...document.querySelectorAll('.key-cb:checked')].map(x => x.dataset.id).filter(Boolean);
  if (!ids.length) return toast('No keys selected', 'err');
  if (!confirm(`Delete ${ids.length} selected keys?`)) return;
  for (const id of ids) {
    await fetch('/admin/api/keys/' + encodeURIComponent(id), {method: 'DELETE'});
  }
  const selAll = document.getElementById('sel-all');
  if (selAll) selAll.checked = false;
  toast(`Deleted ${ids.length} keys`, 'ok');
  loadKeys();
  loadStats();
}

function exportCSV() {
  window.location = '/admin/api/export.csv';
}

async function loadConfig() {
  try {
    const res = await fetch('/admin/api/config');
    if (!res.ok) return;
    CFG = await res.json();
    Object.keys(CFG).forEach(k => {
      const el = document.getElementById('c-' + k);
      if (el) el.value = CFG[k];
    });
  } catch (e) {
    console.error(e);
  }
}

async function saveConfig() {
  const patch = {};
  ['api_url','vi_api_key','vi_bearer','timeout','retries','rate_min','rate_5min',
   'default_key_days','cookie_jsessionid','cookie_serverid_175',
   'cookie_serverid_135','maintenance'].forEach(k => {
    const el = document.getElementById('c-' + k);
    if (el) patch[k] = el.value;
  });
  const res = await fetch('/admin/api/config', {
    method: 'PATCH',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify(patch)
  });
  if (!res.ok) return toast('Save failed', 'err');
  toast('Configuration saved ✓', 'ok');
}

async function saveBranding() {
  const patch = {};
  ['brand_name','developer','site_title'].forEach(k => {
    const el = document.getElementById('c-' + k);
    if (el) patch[k] = el.value;
  });
  const res = await fetch('/admin/api/config', {
    method: 'PATCH',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify(patch)
  });
  if (!res.ok) return toast('Branding save failed', 'err');
  toast('Branding updated ✓', 'ok');
}

async function testApi() {
  const key = document.getElementById('t-key').value.trim();
  const veh = document.getElementById('t-vehicle').value.trim().toUpperCase();
  if (!key) return toast('Enter an API key first', 'err');
  document.getElementById('t-json').textContent = '// Fetching response...';
  const start = Date.now();
  try {
    const res = await fetch('/info?vehicle=' + encodeURIComponent(veh) + '&refresh=1', {
      headers: {'X-API-Key': key}
    });
    const d = await res.json();
    d._http_status = res.status;
    d._latency_ms = Date.now() - start;
    document.getElementById('t-json').textContent = JSON.stringify(d, null, 2);
  } catch (e) {
    document.getElementById('t-json').textContent = '// Request failed: ' + e.message;
  }
}

async function loadStats() {
  try {
    const res = await fetch('/admin/api/stats');
    if (!res.ok) return;
    const d = await res.json();
    document.getElementById('kpi-total').textContent = d.total_keys ?? 0;
    document.getElementById('kpi-active').textContent = d.active_keys ?? 0;
    document.getElementById('kpi-today').textContent = d.requests_today ?? 0;
    document.getElementById('kpi-alltime').textContent = d.total_requests ?? 0;
    const chart = document.getElementById('chart');
    const labels = document.getElementById('chart-labels');
    const days = Array.isArray(d.chart) ? d.chart : [];
    const max = Math.max(1, ...days.map(x => Number(x.count || 0)));
    chart.innerHTML = days.map(x =>
      `<div class="bar" data-v="${esc(x.count)} hits" style="height:${Math.max(4,(Number(x.count || 0)/max)*100)}%"></div>`
    ).join('');
    labels.innerHTML = days.map(x =>
      `<div class="bar-lbl" style="flex:1">${esc(String(x.date || '').slice(5))}</div>`
    ).join('');
  } catch (e) {
    console.error(e);
  }
}

async function loadAudit() {
  try {
    const res = await fetch('/admin/api/audit');
    if (!res.ok) return;
    const d = await res.json();
    const entries = Array.isArray(d.entries) ? d.entries : [];
    document.getElementById('audit-log').innerHTML = entries.length ? entries.map(e => `
      <div class="audit-row">
        <span class="ts">${esc(String(e.ts || '').slice(0,19).replace('T',' '))}</span>
        <span class="act">${esc(e.action)}</span>
        <span style="color:#334155;font-weight:500">${esc(e.detail)}</span>
      </div>`).join('') : '<div style="padding:20px;color:#64748b">No audit entries yet.</div>';
  } catch (e) {
    console.error(e);
  }
}

loadKeys();
loadConfig();
loadStats();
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
        if not d:
            continue
        used = _safe_int(r.get(today(kid)), 0, 0)
        out.append({
            "id": kid,
            "label": d.get("label", ""),
            "plan": d.get("plan", "free"),
            "active": d.get("active", "0"),
            "daily_limit": _safe_int(d.get("daily_limit"), 100, 1),
            "used_today": used,
            "total_requests": _safe_int(d.get("total_requests"), 0, 0),
            "last_used": d.get("last_used", "") or None,
            "expires_at": d.get("expires_at", ""),
            "notes": d.get("notes", ""),
            "created": d.get("created", ""),
        })
    out.sort(key=lambda x: x["created"], reverse=True)
    return jsonify({
        "keys": out,
        "storage_mode": STORAGE_MODE,
        "storage_detail": STORAGE_DETAIL,
    })


@app.route("/admin/api/keys", methods=["POST"])
@admin_required
def api_create_key():
    b = request.get_json(silent=True) or {}
    label = (b.get("label") or "").strip()
    if not label:
        return jsonify({"error": "label required"}), 400
    plan = str(b.get("plan", "free")).strip().lower()
    if plan not in PLAN_LIMITS:
        plan = "free"
    limit = _safe_int(b.get("daily_limit"), PLAN_LIMITS[plan], 1, 9999999)
    days = _safe_int(b.get("days"), 30, 0, 36500)
    notes = str(b.get("notes") or "").strip()
    custom_key = str(b.get("custom_key") or "").strip()
    try:
        raw, kid = create_key(label, plan, limit, notes, days, custom_key=custom_key)
    except ValueError as ve:
        return jsonify({"error": str(ve)}), 400
    return jsonify({
        "key": raw,
        "id": kid,
        "label": label,
        "plan": plan,
        "daily_limit": limit,
        "days": days,
    })


@app.route("/admin/api/keys/<kid>", methods=["PATCH"])
@admin_required
def api_update_key(kid):
    if not r.hgetall(f"apikey:{kid}"):
        return jsonify({"error": "not found"}), 404
    b = request.get_json(silent=True) or {}
    if "active" in b:
        r.hset(f"apikey:{kid}", "active", "1" if b["active"] else "0")
        audit("key." + ("enable" if b["active"] else "disable"), kid)
    if "daily_limit" in b:
        new_lim = _safe_int(b["daily_limit"], 100, 1, 9999999)
        r.hset(f"apikey:{kid}", "daily_limit", str(new_lim))
        audit("key.limit", f"{kid} -> {new_lim}")
    if "plan" in b:
        new_plan = str(b["plan"]).strip().lower()
        r.hset(f"apikey:{kid}", "plan", new_plan)
        audit("key.upgrade", f"{kid} -> {new_plan}")
    if "expires_at" in b:
        r.hset(f"apikey:{kid}", "expires_at", str(b["expires_at"] or ""))
        audit("key.expiry", f"{kid} -> {b['expires_at'] or 'lifetime'}")
    if "label" in b and str(b["label"]).strip():
        lbl = str(b["label"]).strip()
        r.hset(f"apikey:{kid}", "label", lbl)
        r.hset("apikey_index", kid, lbl)
    if "notes" in b:
        r.hset(f"apikey:{kid}", "notes", str(b["notes"] or ""))
    return jsonify({"ok": True})


@app.route("/admin/api/keys/<kid>", methods=["DELETE"])
@admin_required
def api_delete_key(kid):
    label = r.hget(f"apikey:{kid}", "label") or kid
    r.delete(f"apikey:{kid}")
    r.hdel("apikey_index", kid)
    audit("key.delete", label)
    return jsonify({"ok": True})


@app.route("/admin/api/keys/<kid>/rotate", methods=["POST"])
@admin_required
def api_rotate_key(kid):
    d = r.hgetall(f"apikey:{kid}")
    if not d:
        return jsonify({"error": "not found"}), 404
    new_raw = "rdx_" + secrets.token_urlsafe(24)
    r.hset(f"apikey:{kid}", "hash", _hash(new_raw))
    audit("key.rotate", f"{d.get('label', kid)}")
    return jsonify({"key": new_raw, "id": kid, "label": d.get("label", kid)})


@app.route("/admin/api/config", methods=["GET"])
@admin_required
def api_get_config():
    return jsonify(settings())


@app.route("/admin/api/config", methods=["PATCH"])
@admin_required
def api_set_config():
    patch = request.get_json(silent=True) or {}
    save_settings(patch)
    audit("config.update", ", ".join(k for k in patch.keys() if k in DEFAULT_SETTINGS))
    return jsonify({"ok": True, "settings": settings()})


@app.route("/admin/api/stats")
@admin_required
def api_stats():
    keys = list(r.hgetall("apikey_index").keys())
    total = 0
    active = 0
    today_total = 0
    for kid in keys:
        d = r.hgetall(f"apikey:{kid}")
        if not d:
            continue
        if d.get("active") == "1" and not is_expired(d):
            active += 1
        total += _safe_int(d.get("total_requests"), 0, 0)
        today_total += _safe_int(r.get(today(kid)), 0, 0)
    now_dt = _utc_now()
    chart = []
    for i in range(6, -1, -1):
        date_str = (now_dt - timedelta(days=i)).strftime('%Y-%m-%d')
        chart.append({
            "date": date_str,
            "count": _safe_int(r.get(f"analytics:{date_str}"), 0, 0),
        })
    return jsonify({
        "total_keys": len(keys),
        "active_keys": active,
        "requests_today": today_total,
        "total_requests": total,
        "storage_mode": STORAGE_MODE,
        "chart": chart,
    })


@app.route("/admin/api/audit")
@admin_required
def api_audit():
    raw = r.lrange("audit_log", 0, 499)
    out = []
    for e in raw:
        try:
            out.append(json.loads(e))
        except Exception:
            pass
    return jsonify({"entries": out})


@app.route("/admin/api/export.csv")
@admin_required
def api_export_csv():
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow([
        "id", "label", "plan", "active", "daily_limit", "used_today",
        "total_requests", "last_used", "expires_at", "created", "notes"
    ])
    for kid in r.hgetall("apikey_index").keys():
        d = r.hgetall(f"apikey:{kid}")
        if not d:
            continue
        w.writerow([
            kid,
            d.get("label", ""),
            d.get("plan", ""),
            d.get("active", ""),
            d.get("daily_limit", ""),
            _safe_int(r.get(today(kid)), 0, 0),
            d.get("total_requests", "0"),
            d.get("last_used", ""),
            d.get("expires_at", ""),
            d.get("created", ""),
            d.get("notes", ""),
        ])
    audit("keys.export_csv")
    return Response(
        out.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": "attachment; filename=rdx_keys.csv"},
    )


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
                f"**Brand:** {s['brand_name']}\n\n"
                f"### Authentication\n"
                f"All `/info` requests require an API key in the `X-API-Key` header:\n\n"
                f"```\nX-API-Key: rdx_your_key_here\n```"
            ),
            "version": "6.0.0",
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
                        {
                            "name": "vehicle",
                            "in": "query",
                            "required": True,
                            "description": "Vehicle registration number (e.g. UP74L9084)",
                            "schema": {"type": "string", "example": "UP74L9084"},
                        },
                        {
                            "name": "refresh",
                            "in": "query",
                            "required": False,
                            "description": "Force cache bypass",
                            "schema": {"type": "boolean", "default": False},
                        },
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
                        "502": {"description": "Upstream token expired or unreachable",
                            "content": {"application/json": {"schema": {"$ref": "#/components/schemas/Error"}}}},
                        "503": {"description": "Maintenance mode",
                            "content": {"application/json": {"schema": {"$ref": "#/components/schemas/Error"}}}},
                    },
                }
            },
            "/health": {
                "get": {
                    "tags": ["System"],
                    "summary": "Health check",
                    "description": "Basic liveness probe.",
                    "operationId": "health",
                    "responses": {"200": {"description": "Healthy",
                        "content": {"application/json": {"schema": {"$ref": "#/components/schemas/Health"}}}}},
                }
            },
            "/status": {
                "get": {
                    "tags": ["System"],
                    "summary": "Public status page (HTML)",
                    "description": "Human-readable status page.",
                    "responses": {"200": {"description": "Status HTML page"}},
                }
            },
            "/status.json": {
                "get": {
                    "tags": ["System"],
                    "summary": "Status data (JSON)",
                    "description": "Uptime, live counts, latency percentiles, hourly chart.",
                    "operationId": "statusJson",
                    "responses": {"200": {"description": "Status data",
                        "content": {"application/json": {"schema": {"$ref": "#/components/schemas/StatusData"}}}}},
                }
            },
        },
        "components": {
            "securitySchemes": {
                "ApiKeyAuth": {
                    "type": "apiKey",
                    "in": "header",
                    "name": "X-API-Key",
                    "description": "API key obtained from admin panel (starts with `rdx_`)",
                }
            },
            "schemas": {
                "VehicleInfo": {
                    "type": "object",
                    "properties": {
                        "reg_no": {"type": "string", "example": "UP74L9084"},
                        "chassis": {"type": "string", "example": "MA3EWDE1S00XXXXXX"},
                        "chassis_last5": {"type": "string", "example": "XXXXX"},
                        "engine": {"type": "string", "example": "K12MN1234567"},
                        "mobile": {"type": "string", "example": "9876543210"},
                        "mobile_found": {"type": "boolean", "example": True},
                        "manufacturer": {"type": "string", "example": "MARUTI SUZUKI INDIA LTD"},
                        "vehicle_model": {"type": "string", "example": "SWIFT VXI"},
                        "reg_date": {"type": "string", "example": "15-Mar-2018"},
                        "fuel_type": {"type": "string", "example": "PETROL"},
                        "cubic_capacity": {"type": "string", "example": "1197"},
                        "owner_name": {"type": "string", "example": "RAHUL SHARMA"},
                        "vehicle_class": {"type": "string", "example": "MOTOR CAR"},
                        "rto_name": {"type": "string", "example": "KANNAUJ ARTO"},
                        "status": {"type": "string", "example": "ACTIVE"},
                        "response_time": {"type": "number", "example": 1.42},
                        "cached": {"type": "boolean", "example": False},
                        "brand": {"type": "string", "example": "RDX KING"},
                    },
                },
                "Error": {
                    "type": "object",
                    "properties": {
                        "error": {"type": "string", "example": "Invalid or missing API key"},
                        "hint": {"type": "string", "example": "Pass X-API-Key header"},
                    },
                },
                "Health": {
                    "type": "object",
                    "properties": {
                        "status": {"type": "string", "example": "ok"},
                        "brand": {"type": "string", "example": "RDX KING"},
                        "redis": {"type": "boolean", "example": True},
                        "time": {"type": "string", "example": "2026-12-12T10:30:00+00:00"},
                    },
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
                    },
                },
            },
        },
    }
    return jsonify(spec)


DOCS_HTML = r"""<!DOCTYPE html><html><head>
<title>__BRAND__ — API Reference</title>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<link href="https://fonts.googleapis.com/css2?family=Plus+Jakarta+Sans:wght@600;700;800&display=swap" rel="stylesheet">
<link rel="stylesheet" href="https://cdn.jsdelivr.net/npm/swagger-ui-dist@5.9.0/swagger-ui.css">
<style>
body{margin:0;font-family:'Plus Jakarta Sans',sans-serif;background:#f8fafc;color:#0f172a}
.header{background:#ffffff;border-bottom:1px solid #e2e8f0;padding:15px 28px;
display:flex;justify-content:space-between;align-items:center;position:sticky;top:0;z-index:100}
.brand{font-size:19px;font-weight:800;color:#0f172a;display:flex;align-items:center;gap:8px}
.brand span{background:#eef2ff;color:#4f46e5;font-size:11px;padding:3px 8px;border-radius:6px}
.header-links{display:flex;gap:10px;font-size:13px;align-items:center}
.header-links a{color:#475569;text-decoration:none;font-weight:600;padding:7px 12px;border-radius:8px;background:#f8fafc;border:1px solid #e2e8f0}
.header-links a:hover{color:#4f46e5;background:#eef2ff;border-color:#c7d2fe}
#swagger-ui{max-width:1160px;margin:20px auto;padding:20px;background:#ffffff;border:1px solid #e2e8f0;border-radius:16px;box-shadow:0 4px 20px rgba(15,23,42,.03)}
</style></head><body>
<div class="header">
  <div class="brand">👑 __BRAND__ <span>DOCS</span></div>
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
    env_secret = os.environ.get("CRON_SECRET", "")
    if not env_secret or secret != env_secret:
        return jsonify({"error": "Unauthorized"}), 401
    expired_count = 0
    for kid in r.hgetall("apikey_index").keys():
        d = r.hgetall(f"apikey:{kid}")
        if not d:
            continue
        if is_expired(d):
            expired_count += 1
    record_uptime_beat(True)
    audit("cron.daily", f"expired_count={expired_count}")
    logger.info(f"Cron: {expired_count} keys currently expired")
    return jsonify({
        "ok": True,
        "expired": expired_count,
        "time": _utc_now().isoformat(),
    })


# =====================================================================
#  VERCEL / GUNICORN ENTRY
# =====================================================================
if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, debug=True)
