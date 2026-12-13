"""
Rdx DZHQ BYPASS API — MULTI-ACCOUNT + ADMIN PANEL + API KEYS + CUSTOM URLS + MAINTENANCE MODE
Developer: @itzrdxking
Version: 2.3

Features:
- Multi-account round-robin bypass
- /admin panel (password: Deepak)
- Maintenance Mode ON/OFF (blocks /bypass & /bypass/async with clean 503 JSON, shows on /status & /)
- Custom URL Bypass Rules (add/toggle/delete custom source URL -> bypassed URL overrides; API serves them immediately)
- API Key Manager (auto & manual key generation, days/expiry, per-minute & daily rate limits, pause/enable, extend, delete)
- Live Status & Live Bypass Tester inside /admin
- Add/Remove accounts & update session strings without restart
- Pause/Resume per account or all + live stats per account
- PERSISTENCE — accounts, API keys, custom URLs & maintenance state survive server restarts
- Nick_Bypass_Bot DM support + DZHQ Group + Alex Bypass API/Bot race
- Bot toggles & modes (Parallel / DZHQ First / Nick First / Random Mode)

HOW TO RUN:
  python bypassapisrc.py

BYPASS:
  GET /bypass?link=YOUR_LINK&api_key=YOUR_KEY
"""

# ══════════════════════════════════════════════════════════════
#  SETUP — loads .env automatically
# ══════════════════════════════════════════════════════════════
import os

def _load_dotenv(path=".env"):
    """Load key=value pairs from .env file into os.environ."""
    if not os.path.exists(path):
        example = ".env.example"
        if not os.path.exists(example):
            with open(example, "w") as f:
                f.write(
                    "# Admin panel password (default: Deepak)\n"
                    "ADMIN_PASSWORD=Deepak\n\n"
                    "# Flask secret key\n"
                    "SECRET_KEY=change_this_to_random_string\n"
                )
            print(f"ℹ️  Created {example} — copy it to .env and fill your values\n")
        return
    with open(path) as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, _, v = line.partition("=")
            k = k.strip(); v = v.strip().strip('"').strip("'")
            if k and k not in os.environ:
                os.environ[k] = v
    print(f"✅ Loaded {path}\n")

_load_dotenv()
# ══════════════════════════════════════════════════════════════

from flask import Flask, request, jsonify, session as flask_session, redirect, render_template_string
from telethon import TelegramClient, events
from telethon.sessions import StringSession
from telethon.network.connection.tcpabridged import ConnectionTcpAbridged
from telethon.tl.types import MessageEntityUrl
import asyncio
import threading
import time
import re
import logging
import secrets
import json as _json
import uuid
import json
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from datetime import datetime, timezone, timedelta
from functools import wraps

# ==================== CONFIG ====================
ADMIN_PASSWORD  = os.environ.get("ADMIN_PASSWORD", "Deepak")

# Group 1 — DZHQ
DZHQ_BOT        = "@DZHQ_BypassBot"
DZHQ_GROUP      = -1003644908415

# Group 2 — Nick (DM mode)
NICK_BOT        = "@Nick_Bypass_Bot"

# Group 3 — Alex Bypass Bot (DM mode) — races against the Alex HTTP API
ALEX_BOT        = "@alexbypassbot"

DEVELOPER       = "@itzrdxking"
PORT            = int(os.environ.get('PORT', 5000))
SECRET_KEY      = (
    os.environ.get("SECRET_KEY")
    or os.environ.get("SESSION_SECRET")
    or secrets.token_hex(32)
)
ACCOUNTS_FILE      = os.environ.get("ACCOUNTS_FILE", "accounts_data.json")
API_KEYS_FILE      = os.environ.get("API_KEYS_FILE", "api_keys.json")
CUSTOM_BYPASS_FILE = os.environ.get("CUSTOM_BYPASS_FILE", "custom_bypasses.json")
MAINTENANCE_FILE   = os.environ.get("MAINTENANCE_FILE", "maintenance_state.json")

# Alex API is only used for the two supported short-link domains.
ALEX_BYPASS_API = os.environ.get(
    "ALEX_BYPASS_API",
    "https://alexbypassapi.up.railway.app/bypass?url=",
).strip()
ALEX_TIMEOUT_SEC = float(os.environ.get("ALEX_TIMEOUT_SEC", "20"))
ALEX_ALLOWED_HOST_PARTS = ("urlking", "monteolympus")
ALEX_BOT_TIMEOUT_SEC = float(os.environ.get("ALEX_BOT_TIMEOUT_SEC", "75"))
BYPASS_IDLE_TIMEOUT_SEC = float(os.environ.get("BYPASS_IDLE_TIMEOUT_SEC", "30"))
ALEX_RACE_MAX_TIMEOUT_SEC = max(
    30.0, float(os.environ.get("ALEX_RACE_MAX_TIMEOUT_SEC", "90"))
)
MAX_BYPASS_TIMEOUT_SEC = max(
    30.0, float(os.environ.get("MAX_BYPASS_TIMEOUT_SEC", "120"))
)
TRACE_BOTS = os.environ.get("TRACE_BOTS", "0").lower() in ("1", "true", "yes", "on")

def _trace(label, message):
    if TRACE_BOTS:
        print(f"[TRACE][{label}] {message}", flush=True)

# ── Bot toggle settings ────────────────────────────────────────────────────────
bot_settings = {
    "dzhq": True,
    "nick": True,
    "dzhq_first": False,
    "nick_first": False,
    "random_mode": False,
    "alex_bot": True,
}

# ── Maintenance Mode state ─────────────────────────────────────────────────────
maintenance_state = {
    "enabled": False,
    "message": "API is currently under maintenance. Please try again shortly.",
    "updated_at": None,
}
maintenance_lock = threading.Lock()

# ── Custom URL Bypass Rules store ──────────────────────────────────────────────
custom_bypasses = {}  # rule_id -> dict
custom_bypass_lock = threading.Lock()

# ── API Key settings & store ───────────────────────────────────────────────────
api_key_settings = {
    "require_api_key": False,
}
api_keys = {}
api_keys_lock = threading.Lock()
_key_minute_hits = {}  # key_str -> deque of monotonic timestamps


def _utcnow():
    return datetime.now(timezone.utc)


def _today_utc_str():
    return _utcnow().strftime("%Y-%m-%d")


def _seconds_until_next_utc_day():
    now = _utcnow()
    tomorrow = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return max(1, int((tomorrow - now).total_seconds()))


def _parse_iso(ts_str):
    if not ts_str:
        return None
    try:
        dt = datetime.fromisoformat(str(ts_str).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except Exception:
        return None


def _normalize_url(raw):
    u = str(raw or "").strip()
    if not u:
        return ""
    if not u.startswith(("http://", "https://")):
        u = "https://" + u
    try:
        parts = urllib.parse.urlsplit(u)
        scheme = (parts.scheme or "https").lower()
        host = (parts.hostname or "").lower()
        port_part = f":{parts.port}" if parts.port else ""
        path = parts.path.rstrip("/") or "/"
        query = parts.query
        return urllib.parse.urlunsplit((scheme, f"{host}{port_part}", path, query, ""))
    except Exception:
        return u.rstrip("/")


def _same_link(left, right):
    if not left or not right:
        return False
    return _normalize_url(left) == _normalize_url(right)


# ==================== MAINTENANCE PERSISTENCE ====================
def save_maintenance_to_file():
    try:
        with maintenance_lock:
            payload = dict(maintenance_state)
        with open(MAINTENANCE_FILE, "w") as f:
            _json.dump(payload, f, indent=2)
    except Exception as e:
        print(f"⚠️ Could not save maintenance state: {e}")


def load_maintenance_from_file():
    if not os.path.exists(MAINTENANCE_FILE):
        return
    try:
        with open(MAINTENANCE_FILE, "r") as f:
            raw = _json.load(f)
        if isinstance(raw, dict):
            with maintenance_lock:
                maintenance_state["enabled"] = bool(raw.get("enabled", False))
                maintenance_state["message"] = str(
                    raw.get("message")
                    or "API is currently under maintenance. Please try again shortly."
                ).strip()
                maintenance_state["updated_at"] = raw.get("updated_at")
            if maintenance_state["enabled"]:
                print("🛠️ Maintenance Mode is ON (loaded from file)")
    except Exception as e:
        print(f"⚠️ Could not load maintenance file: {e}")


def get_maintenance_snapshot():
    with maintenance_lock:
        return dict(maintenance_state)


# ==================== CUSTOM URL BYPASSES ====================
def save_custom_bypasses_to_file():
    try:
        with custom_bypass_lock:
            items = list(custom_bypasses.values())
        with open(CUSTOM_BYPASS_FILE, "w") as f:
            _json.dump(items, f, indent=2)
    except Exception as e:
        print(f"⚠️ Could not save custom bypasses: {e}")


def load_custom_bypasses_from_file():
    if not os.path.exists(CUSTOM_BYPASS_FILE):
        return
    try:
        with open(CUSTOM_BYPASS_FILE, "r") as f:
            raw = _json.load(f)
        items = raw.get("rules", []) if isinstance(raw, dict) else (raw if isinstance(raw, list) else [])
        with custom_bypass_lock:
            custom_bypasses.clear()
            for item in items:
                if not isinstance(item, dict):
                    continue
                rid = str(item.get("id") or uuid.uuid4())[:8]
                src_raw = str(item.get("source_url") or "").strip()
                dst_raw = str(item.get("bypassed_url") or "").strip()
                if not src_raw or not dst_raw:
                    continue
                custom_bypasses[rid] = {
                    "id": rid,
                    "label": str(item.get("label") or "Custom URL").strip(),
                    "source_url": src_raw,
                    "normalized_source": item.get("normalized_source") or _normalize_url(src_raw),
                    "bypassed_url": dst_raw,
                    "enabled": bool(item.get("enabled", True)),
                    "hit_count": int(item.get("hit_count", 0)),
                    "last_hit": item.get("last_hit"),
                    "created_at": item.get("created_at") or _utcnow().isoformat(),
                }
        print(f"🔗 Loaded {len(custom_bypasses)} custom bypass URLs from {CUSTOM_BYPASS_FILE}")
    except Exception as e:
        print(f"⚠️ Could not load custom bypasses file: {e}")


def add_or_update_custom_bypass(source_url, bypassed_url, label="", rule_id=None):
    src_clean = str(source_url or "").strip()
    dst_clean = str(bypassed_url or "").strip()
    if not src_clean or not dst_clean:
        return None, "Both source_url and bypassed_url are required"
    if not src_clean.startswith(("http://", "https://")):
        src_clean = "https://" + src_clean
    if not dst_clean.startswith(("http://", "https://")):
        dst_clean = "https://" + dst_clean

    norm_src = _normalize_url(src_clean)
    now_iso = _utcnow().isoformat()

    with custom_bypass_lock:
        if rule_id and rule_id in custom_bypasses:
            rec = custom_bypasses[rule_id]
            rec["source_url"] = src_clean
            rec["normalized_source"] = norm_src
            rec["bypassed_url"] = dst_clean
            if label is not None and str(label).strip():
                rec["label"] = str(label).strip()
        else:
            # Update existing rule if same normalized source URL already exists
            existing = next(
                (r for r in custom_bypasses.values() if r.get("normalized_source") == norm_src),
                None,
            )
            if existing:
                existing["source_url"] = src_clean
                existing["bypassed_url"] = dst_clean
                existing["enabled"] = True
                if label and str(label).strip():
                    existing["label"] = str(label).strip()
                rec = existing
            else:
                rid = str(uuid.uuid4())[:8]
                rec = {
                    "id": rid,
                    "label": (str(label or "").strip() or "Custom Override"),
                    "source_url": src_clean,
                    "normalized_source": norm_src,
                    "bypassed_url": dst_clean,
                    "enabled": True,
                    "hit_count": 0,
                    "last_hit": None,
                    "created_at": now_iso,
                }
                custom_bypasses[rid] = rec
        snap = dict(rec)
    save_custom_bypasses_to_file()
    return snap, None


def match_custom_bypass(link):
    """Return matching custom bypass rule dict if enabled and matched, else None."""
    norm_link = _normalize_url(link)
    if not norm_link:
        return None
    with custom_bypass_lock:
        matched = None
        for r in custom_bypasses.values():
            if not r.get("enabled", True):
                continue
            r_norm = r.get("normalized_source") or _normalize_url(r.get("source_url"))
            if r_norm == norm_link or r.get("source_url", "").strip() == str(link).strip():
                r["hit_count"] = int(r.get("hit_count", 0)) + 1
                r["last_hit"] = _utcnow().isoformat()
                matched = dict(r)
                break
    if matched:
        save_custom_bypasses_to_file()
    return matched


# ==================== API KEY MANAGEMENT ====================
def _sync_key_counters_locked(entry, now_mono=None):
    """Refresh daily rollover & prune >60s entries while holding api_keys_lock."""
    today = _today_utc_str()
    if entry.get("daily_date") != today:
        entry["daily_date"] = today
        entry["daily_used"] = 0

    k = entry["key"]
    dq = _key_minute_hits.get(k)
    if dq is None:
        dq = deque()
        _key_minute_hits[k] = dq
    if now_mono is None:
        now_mono = time.monotonic()
    cutoff = now_mono - 60.0
    while dq and dq[0] <= cutoff:
        dq.popleft()
    return len(dq), int(entry.get("daily_used", 0))


def _decorate_key(entry):
    now = _utcnow()
    exp_dt = _parse_iso(entry.get("expires_at"))
    is_expired = bool(exp_dt and now >= exp_dt)
    remaining_days = None
    if exp_dt:
        rem_sec = max(0.0, (exp_dt - now).total_seconds())
        remaining_days = round(rem_sec / 86400.0, 2)
    enabled = bool(entry.get("enabled", True))
    if not enabled:
        computed_status = "disabled"
    elif is_expired:
        computed_status = "expired"
    else:
        computed_status = "active"

    minute_used, daily_used = _sync_key_counters_locked(entry)
    rpm_limit = int(entry.get("rpm_limit") or 0)
    daily_limit = int(entry.get("daily_limit") or 0)

    out = dict(entry)
    out["rpm_limit"] = rpm_limit
    out["daily_limit"] = daily_limit
    out["minute_used"] = minute_used
    out["daily_used"] = daily_used
    out["expired"] = is_expired
    out["remaining_days"] = remaining_days
    out["computed_status"] = computed_status
    out["valid_now"] = (computed_status == "active")
    return out


def save_api_keys_to_file():
    try:
        with api_keys_lock:
            payload = {
                "require_api_key": bool(api_key_settings.get("require_api_key", False)),
                "keys": list(api_keys.values()),
            }
        with open(API_KEYS_FILE, "w") as f:
            _json.dump(payload, f, indent=2)
    except Exception as e:
        print(f"⚠️ Could not save API keys: {e}")


def load_api_keys_from_file():
    if not os.path.exists(API_KEYS_FILE):
        return
    try:
        with open(API_KEYS_FILE, "r") as f:
            raw = _json.load(f)
        if isinstance(raw, dict):
            req_flag = bool(raw.get("require_api_key", False))
            items = raw.get("keys", [])
        elif isinstance(raw, list):
            req_flag = False
            items = raw
        else:
            return
        today = _today_utc_str()
        with api_keys_lock:
            api_key_settings["require_api_key"] = req_flag
            api_keys.clear()
            for item in items:
                k = str(item.get("key", "")).strip()
                if not k:
                    continue
                saved_date = str(item.get("daily_date") or today)
                saved_daily = int(item.get("daily_used", 0)) if saved_date == today else 0
                api_keys[k] = {
                    "key": k,
                    "label": str(item.get("label") or "API Key").strip(),
                    "mode": str(item.get("mode") or "auto").strip(),
                    "days": item.get("days"),
                    "rpm_limit": max(0, int(item.get("rpm_limit") or 0)),
                    "daily_limit": max(0, int(item.get("daily_limit") or 0)),
                    "daily_date": today,
                    "daily_used": saved_daily,
                    "created_at": item.get("created_at") or _utcnow().isoformat(),
                    "expires_at": item.get("expires_at"),
                    "enabled": bool(item.get("enabled", True)),
                    "usage_count": int(item.get("usage_count", 0)),
                    "success_count": int(item.get("success_count", 0)),
                    "fail_count": int(item.get("fail_count", 0)),
                    "last_used": item.get("last_used"),
                }
        print(f"🔑 Loaded {len(api_keys)} API keys from {API_KEYS_FILE}")
    except Exception as e:
        print(f"⚠️ Could not load API keys file: {e}")


def _to_nonneg_int(val, default=0):
    try:
        if val is None or str(val).strip() == "":
            return default
        n = int(val)
        return n if n >= 0 else 0
    except (ValueError, TypeError):
        return default


def create_api_key_record(custom_key="", days=30, label="Client Key", rpm_limit=0, daily_limit=0):
    clean_custom = re.sub(r"\s+", "", str(custom_key or "").strip())
    if clean_custom:
        key_str = clean_custom
        mode = "manual"
    else:
        key_str = "rdx_" + secrets.token_hex(12)
        mode = "auto"

    days_val = _to_nonneg_int(days, default=30)
    rpm_val = _to_nonneg_int(rpm_limit, default=0)
    daily_val = _to_nonneg_int(daily_limit, default=0)

    now = _utcnow()
    expires_at = (now + timedelta(days=days_val)).isoformat() if days_val > 0 else None
    record = {
        "key": key_str,
        "label": (str(label or "").strip() or ("Manual Key" if mode == "manual" else "Auto Key")),
        "mode": mode,
        "days": days_val,
        "rpm_limit": rpm_val,
        "daily_limit": daily_val,
        "daily_date": _today_utc_str(),
        "daily_used": 0,
        "created_at": now.isoformat(),
        "expires_at": expires_at,
        "enabled": True,
        "usage_count": 0,
        "success_count": 0,
        "fail_count": 0,
        "last_used": None,
    }
    with api_keys_lock:
        if key_str in api_keys:
            return None, "API key already exists"
        api_keys[key_str] = record
        dec = _decorate_key(record)
    save_api_keys_to_file()
    return dec, None


def _extract_request_api_key():
    q_key = (request.args.get("api_key") or request.args.get("key") or "").strip()
    if q_key:
        return q_key
    h_key = (request.headers.get("X-API-Key") or request.headers.get("x-api-key") or "").strip()
    if h_key:
        return h_key
    auth = (request.headers.get("Authorization") or "").strip()
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    if request.is_json:
        body = request.get_json(silent=True) or {}
        b_key = str(body.get("api_key") or body.get("key") or "").strip()
        if b_key:
            return b_key
    return ""


def validate_request_api_key(consume_quota=True):
    """
    Validate key existence, enabled state, expiry, and per-minute / daily limits.
    Returns (valid: bool, key_str_or_None, error_payload_or_None, http_status, extra_headers).
    """
    provided = _extract_request_api_key()
    now_mono = time.monotonic()
    dirty_daily = False

    with api_keys_lock:
        required = bool(api_key_settings.get("require_api_key", False))
        rec = api_keys.get(provided) if provided else None

        if not provided:
            if required:
                return False, None, {
                    "status": False,
                    "developer": DEVELOPER,
                    "message": "API key required. Pass ?api_key=YOUR_KEY or X-API-Key header.",
                }, 401, {}
            return True, None, None, 200, {}

        if not rec:
            return False, provided, {
                "status": False,
                "developer": DEVELOPER,
                "message": "Invalid API key",
            }, 403, {}

        dec = _decorate_key(rec)
        if not dec["enabled"]:
            return False, provided, {
                "status": False,
                "developer": DEVELOPER,
                "message": "API key is disabled",
            }, 403, {}

        if dec["expired"]:
            return False, provided, {
                "status": False,
                "developer": DEVELOPER,
                "message": "API key has expired",
                "expired_at": dec["expires_at"],
            }, 403, {}

        rpm_limit = dec["rpm_limit"]
        daily_limit = dec["daily_limit"]
        minute_used = dec["minute_used"]
        daily_used = dec["daily_used"]

        if rpm_limit > 0 and minute_used >= rpm_limit:
            dq = _key_minute_hits.get(provided)
            retry_after = max(1, int(60.0 - (now_mono - dq[0])) + 1) if dq else 60
            return False, provided, {
                "status": False,
                "developer": DEVELOPER,
                "message": f"Per-minute rate limit exceeded ({rpm_limit} requests/min)",
                "limit_type": "per_minute",
                "limit": rpm_limit,
                "used": minute_used,
                "retry_after_sec": retry_after,
            }, 429, {"Retry-After": str(retry_after)}

        if daily_limit > 0 and daily_used >= daily_limit:
            retry_after = _seconds_until_next_utc_day()
            return False, provided, {
                "status": False,
                "developer": DEVELOPER,
                "message": f"Daily request limit exceeded ({daily_limit} requests/day)",
                "limit_type": "daily",
                "limit": daily_limit,
                "used": daily_used,
                "retry_after_sec": retry_after,
            }, 429, {"Retry-After": str(retry_after)}

        if consume_quota:
            _key_minute_hits.setdefault(provided, deque()).append(now_mono)
            rec["daily_used"] = daily_used + 1
            dirty_daily = True

    if dirty_daily:
        save_api_keys_to_file()

    return True, provided, None, 200, {}


def record_api_key_usage(key_str, success):
    if not key_str:
        return
    with api_keys_lock:
        rec = api_keys.get(key_str)
        if not rec:
            return
        rec["usage_count"] = int(rec.get("usage_count", 0)) + 1
        if success:
            rec["success_count"] = int(rec.get("success_count", 0)) + 1
        else:
            rec["fail_count"] = int(rec.get("fail_count", 0)) + 1
        rec["last_used"] = _utcnow().isoformat()
    save_api_keys_to_file()


# ── Random Mode state ──────────────────────────────────────────────────────────
RANDOM_BATCH_MIN = 3
RANDOM_BATCH_MAX = 10
_random_state = {"bot": None, "left": 0, "batch": 0}
_random_lock  = threading.Lock()

def _random_pick_bot():
    """Return the bot ('dzhq'/'nick') that should handle this request in Random Mode."""
    import random as _rnd
    with _random_lock:
        if _random_state["bot"] is None or _random_state["left"] <= 0:
            prev = _random_state["bot"]
            nxt  = "nick" if prev == "dzhq" else ("dzhq" if prev == "nick" else _rnd.choice(["dzhq", "nick"]))
            size = _rnd.randint(RANDOM_BATCH_MIN, RANDOM_BATCH_MAX)
            _random_state["bot"]   = nxt
            _random_state["left"]  = size
            _random_state["batch"] = size
            print(f"[RandomMode] switched to {nxt.upper()} for next {size} link(s)", flush=True)
        _random_state["left"] -= 1
        return _random_state["bot"]

def _random_status():
    with _random_lock:
        return {
            "current": _random_state["bot"],
            "remaining": max(0, _random_state["left"]),
            "batch": _random_state["batch"],
        }

def _set_exclusive_mode(mode):
    """Only one of dzhq_first / nick_first / random_mode can be ON at a time."""
    for m in ("dzhq_first", "nick_first", "random_mode"):
        bot_settings[m] = (m == mode)

# Async job tracker
_jobs = {}
_jobs_lock = threading.Lock()
_MAX_JOBS = 1000


def _flow_update(job_id, status, message, **extra):
    if not job_id:
        return
    with _jobs_lock:
        job = _jobs.get(job_id)
        if not job:
            return
        job["status"] = status
        job["message"] = message
        job["updated_at"] = time.time()
        if "result" in extra:
            job["result"] = extra["result"]
        event = {"status": status, "message": message, "at": job["updated_at"]}
        event.update(extra)
        job["flow"].append(event)
        if len(job["flow"]) > 50:
            del job["flow"][:-50]

logging.basicConfig(level=logging.WARNING)
logging.getLogger('telethon').setLevel(logging.WARNING)

# ==================== ALEX API ====================
def alex_bypass(link):
    """Resolve a URL through the user-configured Alex Bypass API."""
    if not ALEX_BYPASS_API:
        return None, "Alex API is not configured"

    encoded_link = urllib.parse.quote(link, safe="")
    if ALEX_BYPASS_API.endswith("url="):
        target = f"{ALEX_BYPASS_API}{encoded_link}"
    else:
        separator = "&" if "?" in ALEX_BYPASS_API else "?"
        target = f"{ALEX_BYPASS_API}{separator}url={encoded_link}"
    req = urllib.request.Request(
        target,
        headers={
            "Accept": "application/json",
            "User-Agent": "RdxBypass-API/3.0",
        },
        method="GET",
    )

    try:
        api_timeout = (
            ALEX_TIMEOUT_SEC
            if ALEX_TIMEOUT_SEC > 0
            else ALEX_RACE_MAX_TIMEOUT_SEC
        )
        with urllib.request.urlopen(req, timeout=api_timeout) as response:
            raw = response.read().decode("utf-8", errors="replace")
            payload = json.loads(raw)
            _trace("ALEX_API", f"response for {link}: {str(payload)[:500]}")
    except urllib.error.HTTPError as exc:
        return None, f"Alex API HTTP {exc.code}"
    except urllib.error.URLError as exc:
        return None, f"Alex API unavailable: {exc.reason}"
    except TimeoutError:
        return None, "Alex API request timed out"
    except (ValueError, json.JSONDecodeError):
        return None, "Alex API returned invalid JSON"
    except Exception as exc:
        return None, f"Alex API error: {exc}"

    if not isinstance(payload, dict):
        return None, "Alex API returned an unexpected response"
    if str(payload.get("status", "")).lower() not in ("success", "ok", "true", "1"):
        return None, str(payload.get("message") or payload.get("error") or "Alex API could not bypass this URL")

    result_url = payload.get("url") or payload.get("bypassed") or payload.get("result")
    if isinstance(result_url, list):
        result_url = result_url[0] if result_url else None
    if not isinstance(result_url, str) or not result_url.startswith(("http://", "https://")):
        return None, "Alex API response did not contain a valid result URL"

    return {
        "status": "ok",
        "original": link,
        "bypassed": result_url,
        "raw_type": payload.get("module", "alex"),
        "alex_response": payload,
    }, None


def _should_use_alex(link):
    """Return True only for URLKing and MonteOlympus links."""
    try:
        hostname = (urllib.parse.urlsplit(link).hostname or "").lower()
    except ValueError:
        return False
    return any(part in hostname for part in ALEX_ALLOWED_HOST_PARTS)


# ==================== ACCOUNTS STORE ====================
accounts        = {}
accounts_lock   = threading.Lock()
round_robin_idx = 0
rr_lock         = threading.Lock()
admin_tokens    = set()


# ==================== PERSISTENCE ====================
def save_accounts_to_file():
    try:
        data = []
        with accounts_lock:
            for acc in accounts.values():
                data.append({
                    "id":             acc["id"],
                    "name":           acc["name"],
                    "api_id":         acc["api_id"],
                    "api_hash":       acc["api_hash"],
                    "session_string": acc["session_string"],
                })
        with open(ACCOUNTS_FILE, "w") as f:
            _json.dump(data, f, indent=2)
        print(f"💾 Saved {len(data)} accounts to {ACCOUNTS_FILE}")
    except Exception as e:
        print(f"⚠️ Could not save accounts: {e}")

def load_accounts_from_file():
    if not os.path.exists(ACCOUNTS_FILE):
        print(f"ℹ️ No saved accounts file found ({ACCOUNTS_FILE})")
        return
    try:
        with open(ACCOUNTS_FILE, "r") as f:
            data = _json.load(f)
        count = 0
        for entry in data:
            try:
                acc_id = entry["id"]
                with accounts_lock:
                    accounts[acc_id] = _make_acc_dict(
                        acc_id, entry["name"],
                        int(entry["api_id"]), entry["api_hash"], entry["session_string"]
                    )
                _start_account_thread(acc_id)
                count += 1
                print(f"✅ Loaded saved account: {entry['name']} ({acc_id})")
            except Exception as e:
                print(f"⚠️ Could not load account {entry.get('name', '?')}: {e}")
        print(f"💾 Loaded {count} accounts from {ACCOUNTS_FILE}")
    except Exception as e:
        print(f"⚠️ Could not load accounts file: {e}")


def _make_acc_dict(acc_id, name, api_id, api_hash, session_string):
    return {
        "id":             acc_id,
        "name":           name,
        "api_id":         int(api_id),
        "api_hash":       api_hash,
        "session_string": session_string,
        "status":         "connecting",
        "bypass_count":   0,
        "success_count":  0,
        "fail_count":     0,
        "last_used":      None,
        "error_message":  None,
        "client":         None,
        "loop":           None,
        "thread":         None,
        "dzhq_bot_id":    None,
        "nick_bot_id":    None,
        "alex_bot_id":    None,
        "pending":        {},
        "nick_dm_queue":  [],
        "nick_dm_lock":   threading.Lock(),
        "alex_dm_queue":  [],
        "alex_dm_lock":   threading.Lock(),
        "username":       None,
        "first_name":     None,
    }


def _add_account_record(name, api_id, api_hash, session_string):
    acc_id = str(uuid.uuid4())[:8]
    with accounts_lock:
        accounts[acc_id] = _make_acc_dict(acc_id, name, api_id, api_hash, session_string)
    _start_account_thread(acc_id)
    return acc_id


# ==================== REGEX ====================
_RX_IN  = re.compile(r'In\s+Link[^:\n]*?:-\s*\*{0,4}\s*(https?://[^\s*\n]+)', re.I)
_RX_GOT = re.compile(r'Got\s+Result[^:\n]*?:-\s*\*{0,4}\s*(https?://[^\s*\n]+)', re.I)
_RICH_LABELS = {
    'instant_dl':      re.compile(r'instant\s*dl|10gbps',  re.I),
    'telegram_link':   re.compile(r'telegram\s*link|tgcdn', re.I),
    'direct_download': re.compile(r'direct\s*download',     re.I),
    'got_result':      re.compile(r'got\s*result',          re.I),
}
_RX_ERR          = re.compile(
    r'invalid\s*link|not\s*support|unsupported|no\s*script|not\s*found|'
    r'error|failed|cannot|wrong|sorry|got\s+error',
    re.I,
)
_RX_RATE         = re.compile(r'rate\s*limit|flood|wait\s*\d+|try\s*again', re.I)
_RX_INTERMEDIATE = re.compile(
    r'^[\*\s]*bypass(?:ing)?\.{0,6}[\*\s]*$'
    r'|^[\*\s]*processing\.{0,6}[\*\s]*$'
    r'|^[\*\s]*please\s*wait[\*\s]*$'
    r'|^[\*\s]*fetching[\*\s]*$'
    r'|^[\*\s]*checking[\*\s]*$',
    re.I | re.M)
_RX_GOT_ERR = re.compile(r'Got\s+Error[^:\n]*?:-\s*[`*\s]*(.*?)\s*[`*]*\s*$', re.I | re.M)
_RX_JUNK    = re.compile(r'[\*`\'\"✔️✅]+')
_RX_FNAME   = re.compile(r'File\s+Name\s*:-\s*[`*\s]*(.+?)\s*[`*]*\s*$', re.I | re.M)
_RX_FSIZE   = re.compile(r'File\s+Size\s*:-\s*[`*\s]*(.+?)\s*[`*]*\s*$', re.I | re.M)
_RX_SEP     = re.compile(r'━{3,}.*?✦.*?━{3,}')

def _clean(u):
    return _RX_JUNK.sub('', u).rstrip('.,;:!?)>]\'"').strip()

def parse_dzhq_message(text, entities, sent_link):
    if not text:
        return [{"status": "empty"}]
    stripped = text.strip()
    lines = [l.strip() for l in stripped.splitlines() if l.strip()]
    if len(lines) <= 2 and _RX_INTERMEDIATE.search(stripped):
        return [{"status": "intermediate", "raw": stripped[:80]}]
    if _RX_RATE.search(text):
        return [{"status": "rate_limit", "error": "Rate limited by DZHQ bot"}]
    if _RX_ERR.search(text):
        err_m = _RX_GOT_ERR.search(text)
        clean_err = re.sub(r'[\*`]+', '', _clean(err_m.group(1))).strip() if err_m else stripped[:120]
        return [{"status": "failed", "error": clean_err}]

    results, ent_urls = [], []
    if entities:
        for ent in entities:
            off = getattr(ent, 'offset', None)
            lng = getattr(ent, 'length', None)
            url = getattr(ent, 'url', None)
            if not url:
                if isinstance(ent, MessageEntityUrl) and off is not None and lng:
                    url = text[off:off + lng]
                else:
                    continue
            url = _clean(url)
            if not url.startswith(('http://', 'https://')):
                continue
            if off is not None:
                ls = text.rfind('\n', 0, off) + 1
                le = text.find('\n', off)
                le = le if le != -1 else len(text)
                anchor = _clean(text[off:off + (lng or 0)]) if lng else ''
                line   = _clean(text[ls:le])
                if anchor and not anchor.startswith(('http://', 'https://')) \
                   and not re.fullmatch(r'(?i)[\s\*`\[\]\-–—:•]*((link|click|here|download|open|dl)[\s\*`\[\]\-–—:•]*)+', anchor):
                    label = anchor
                else:
                    label = line
                ent_urls.append((label, url))
            else:
                ent_urls.append((url, url))

    blocks = _RX_SEP.split(text)
    blocks = [b.strip() for b in blocks if b.strip()]
    for block in blocks:
        if 'Powered By' in block and 'DZHQBypass' in block and len(block) < 80:
            continue
        r = _parse_block(block, ent_urls, sent_link)
        if r:
            results.append(r)
    if not results:
        r = _parse_block(text, ent_urls, sent_link)
        if r:
            results.append(r)
    if not results:
        return [{"status": "no_link", "error": "No bypassed link found", "raw": text[:300]}]
    return results


def parse_nick_message(text, entities, sent_link):
    """Parse DM reply from Nick_Bypass_Bot"""
    if not text:
        return None
    stripped = text.strip()
    if _RX_INTERMEDIATE.search(stripped) and len(stripped) < 100:
        return None
    if _RX_RATE.search(text):
        return {
            "status": "rate_limit",
            "original": sent_link,
            "error": stripped[:300],
            "raw": stripped[:300],
        }
    if _RX_ERR.search(text):
        return {
            "status": "failed",
            "original": sent_link,
            "error": stripped[:300],
            "raw": stripped[:300],
        }

    urls_found = []
    if entities:
        for ent in entities:
            off = getattr(ent, 'offset', None)
            lng = getattr(ent, 'length', None)
            url = getattr(ent, 'url', None)
            if not url:
                if isinstance(ent, MessageEntityUrl) and off is not None and lng:
                    url = text[off:off + lng]
                else:
                    continue
            url = _clean(url)
            if not url.startswith(('http://', 'https://')):
                continue
            if sent_link and (sent_link in url or url in sent_link):
                continue
            if url not in urls_found:
                urls_found.append(url)

    if not urls_found:
        for u in re.findall(r'https?://[^\s\n\)\]>"\']+', text):
            u = _clean(u)
            if not u.startswith(('http://', 'https://')):
                continue
            if sent_link and (sent_link in u or u in sent_link):
                continue
            if u not in urls_found:
                urls_found.append(u)

    if not urls_found:
        return None

    def _flatten(lst):
        if not lst:       return None
        if len(lst) == 1: return lst[0]
        return lst

    return {
        "status":   "ok",
        "original": sent_link,
        "bypassed": _flatten(urls_found),
        "raw":      stripped[:300],
    }


def _parse_block(block, ent_urls, sent_link):
    original      = None
    bypassed      = []
    instant_dl    = []
    telegram_link = []
    direct_dl     = []
    file_name = file_size = None
    raw_type = "unknown"

    m = _RX_FNAME.search(block)
    if m: file_name = _clean(m.group(1))
    m = _RX_FSIZE.search(block)
    if m: file_size = _clean(m.group(1))
    m = _RX_IN.search(block)
    if m: original = _clean(m.group(1))
    m = _RX_GOT.search(block)
    if m:
        u = _clean(m.group(1))
        if u not in bypassed: bypassed.append(u)
        raw_type = "got_result"

    for label, url in ent_urls:
        ll, ul = label.lower(), url.lower()
        if original and (original in url or url in original):
            continue
        if _RICH_LABELS['instant_dl'].search(ll):
            if url not in instant_dl: instant_dl.append(url)
            raw_type = "rich"
        elif _RICH_LABELS['telegram_link'].search(ll) or 'tgcdn_bot' in ul or 'telegram.dog' in ul:
            if url not in telegram_link: telegram_link.append(url)
            raw_type = "rich"
        elif _RICH_LABELS['direct_download'].search(ll):
            if url not in direct_dl: direct_dl.append(url)
            raw_type = "rich"
        elif _RICH_LABELS['got_result'].search(ll):
            if url not in bypassed: bypassed.append(url)
            raw_type = "entity_got_result"
        else:
            if url not in bypassed: bypassed.append(url)
            if raw_type == "unknown": raw_type = "entity_generic"

    if not bypassed:
        urls = [_clean(u) for u in re.findall(r'https?://[^\s\*\n\)\]>]+', block)]
        for u in urls:
            if original and (original in u or u in original):
                continue
            if u not in bypassed: bypassed.append(u)
            raw_type = "plain_url"

    if not original:
        original = sent_link
    if not (bypassed or instant_dl or telegram_link or direct_dl):
        return None

    def _flatten(lst):
        if not lst:       return None
        if len(lst) == 1: return lst[0]
        return lst

    out = {"status": "ok", "original": original,
           "bypassed": _flatten(bypassed),
           "raw_type": raw_type, "file_name": file_name, "file_size": file_size}
    if instant_dl:    out["instant_dl"]   = _flatten(instant_dl)
    if telegram_link: out["telegram"]     = _flatten(telegram_link)
    if direct_dl:     out["direct"]       = _flatten(direct_dl)
    return out


# ==================== PER-ACCOUNT TELEGRAM CLIENT ====================
def make_dzhq_handler(acc_id):
    async def on_reply(event):
        with accounts_lock:
            state = accounts.get(acc_id)
        if not state:
            return
        bot_id = state.get("dzhq_bot_id")
        if bot_id:
            if event.sender_id != bot_id:
                return
        else:
            try:
                s = await event.get_sender()
                u = (getattr(s, 'username', '') or '').lower()
                if 'dzhq' not in u:
                    return
            except Exception:
                return

        msg  = event.message
        text = msg.text or ''
        if not text:
            return

        rt_obj      = getattr(msg, 'reply_to', None)
        reply_to_id = getattr(rt_obj, 'reply_to_msg_id', None) if rt_obj else None

        with accounts_lock:
            pending = state.get("pending", {})
        sent_id_map = {
            req['dzhq_sent_id']: rid
            for rid, req in pending.items()
            if not req.get('done') and req.get('dzhq_sent_id')
        }
        matched_id = sent_id_map.get(reply_to_id)
        if not matched_id or matched_id not in pending:
            return

        req     = pending[matched_id]
        ents    = msg.entities or []
        results = parse_dzhq_message(text, ents, req['link'])
        status  = results[0].get('status') if results else 'empty'
        _trace("DZHQ", f"received for {req['link']}: status={status} text={text[:500]!r} parsed={results}")
        req['last_dzhq_ts'] = time.time()
        if status in ('failed', 'rate_limit'):
            req['dzhq_fail'] = (
                results[0].get('error')
                or ("DZHQ rate limited" if status == "rate_limit" else "DZHQ rejected the link")
            )

        tg = state.get("client")
        if status not in ('intermediate', 'rate_limit'):
            if tg:
                async def _auto_click_delete(bot_msg, req_ref, acc):
                    try:
                        buttons = getattr(bot_msg, 'buttons', None)
                        clicked = False
                        if buttons:
                            flat = [btn for row in buttons for btn in row]
                            for btn in flat:
                                btn_text = (getattr(btn, 'text', '') or '').strip().lower()
                                if 'delete' in btn_text or '🗑' in btn_text or '❌' in btn_text:
                                    try:
                                        await btn.click()
                                        print(f"[DZHQ/{acc}] ✅ Delete button clicked")
                                        clicked = True
                                        break
                                    except Exception as e:
                                        print(f"[DZHQ/{acc}] ⚠️ btn.click error: {e}")
                        if not clicked:
                            print(f"[DZHQ/{acc}] ℹ️ No Delete button found — skipping")
                        req_ref['dzhq_sent_id'] = None
                    except Exception as e:
                        print(f"[DZHQ/{acc}] Delete error: {e}")

                asyncio.create_task(_auto_click_delete(msg, req, acc_id))

        if status in ('intermediate', 'empty'):
            return

        req['dzhq_result'] = results
        req['dzhq_event'].set()
    return on_reply


def make_nick_dm_handler(acc_id):
    async def on_dm(event):
        with accounts_lock:
            state = accounts.get(acc_id)
        if not state:
            return

        alex_bot_id_guard = state.get("alex_bot_id")
        if alex_bot_id_guard and event.sender_id == alex_bot_id_guard:
            return

        nick_bot_id = state.get("nick_bot_id")
        if nick_bot_id:
            if event.sender_id != nick_bot_id:
                return
        else:
            try:
                s = await event.get_sender()
                u = (getattr(s, 'username', '') or '').lower()
                n = (getattr(s, 'first_name', '') or '').lower()
                if 'nick' not in u and 'nick' not in n and 'bypass' not in u:
                    return
            except Exception:
                return

        msg  = event.message
        text = (msg.text or msg.caption or '').strip()
        if not text:
            return

        nick_lock = state.get("nick_dm_lock")
        if not nick_lock:
            return

        with nick_lock:
            queue = state.get("nick_dm_queue", [])
            if not queue:
                return
            req_id = queue[0]

        with accounts_lock:
            pending = state.get("pending", {})
            req     = pending.get(req_id)
        if not req or req.get('done'):
            with nick_lock:
                if queue and queue[0] == req_id:
                    queue.pop(0)
            return

        ents = msg.entities or []
        r    = parse_nick_message(text, ents, req['link'])
        _trace("NICK", f"received for {req['link']}: text={text[:500]!r} parsed={r}")
        req['last_nick_ts'] = time.time()
        if r is None:
            if TRACE_BOTS and not _RX_INTERMEDIATE.search(text) and not _RX_RATE.search(text):
                with nick_lock:
                    if queue and queue[0] == req_id:
                        queue.pop(0)
                req['nick_result'] = {
                    "status": "failed",
                    "error": "Nick parser found no bypassed URL",
                    "raw": text[:500],
                }
                req['nick_event'].set()
            return

        with nick_lock:
            if queue and queue[0] == req_id:
                queue.pop(0)

        req['nick_result'] = r
        req['nick_event'].set()
    return on_dm


_SMALLCAPS_MAP = {
    'ᴀ':'a','ʙ':'b','ᴄ':'c','ᴅ':'d','ᴇ':'e','ꜰ':'f','ɢ':'g','ʜ':'h','ɪ':'i','ᴊ':'j',
    'ᴋ':'k','ʟ':'l','ᴍ':'m','ɴ':'n','ᴏ':'o','ᴩ':'p','ᴘ':'p','q':'q','ǫ':'q','ʀ':'r',
    'ꜱ':'s','ѕ':'s','ᴛ':'t','ᴜ':'u','ᴠ':'v','ᴡ':'w','x':'x','ʏ':'y','ᴢ':'z','ɀ':'z',
}
def _fold(s):
    return ''.join(_SMALLCAPS_MAP.get(ch, ch) for ch in (s or ''))

_RX_ALEX_BYPASSED = re.compile(r'bypass(?:ed)?\s*link[^:\n]*:?-?\s*\**\s*\n?\s*(https?://\S+)', re.I)
_RX_ALEX_ORIGINAL = re.compile(r'original\s*link[^:\n]*:?-?\s*\**\s*\n?\s*(https?://\S+)', re.I)
_RX_ALEX_PROGRESS = re.compile(
    r'initialis|initializ|fetching|scanning|bypassing\s*security|cracking|decoding|solving|'
    r'processing|please\s*wait|\d{1,3}\s*%|[▰▱]', re.I)
_RX_ALEX_FAIL = re.compile(
    r'bypass\s*(?:failed|error)|invalid\s*link|not\s*support(?:ed)?|unsupported|'
    r'no\s*script|not\s*found|unable|unable\s+to|cannot|can[\'’]t|'
    r'could\s*not|couldn[\'’]t|not\s*possible|does\s*not\s*support|'
    r'doesn[\'’]t\s*support|failed|error', re.I)
_ALEX_SKIP_PARTS  = ("t.me/+", "t.me/alexmodz", "update", "join", "channel", "apkamitrr")


def parse_alex_message(text, entities, sent_link):
    if not text:
        return None
    stripped = text.strip()
    folded   = _fold(stripped)

    if (
        _RX_ALEX_PROGRESS.search(folded)
        and not _RX_ALEX_BYPASSED.search(folded)
        and not _RX_ALEX_FAIL.search(folded)
    ):
        return None
    if _RX_INTERMEDIATE.search(folded) and len(folded) < 120:
        return None
    if _RX_RATE.search(folded):
        return {
            "status": "rate_limit",
            "original": sent_link,
            "error": stripped[:300],
            "raw": stripped[:300],
        }
    if _RX_ALEX_FAIL.search(folded) and not _RX_ALEX_BYPASSED.search(folded):
        return {
            "status": "failed",
            "original": sent_link,
            "error": stripped[:300],
            "raw": stripped[:300],
        }

    m = _RX_ALEX_BYPASSED.search(folded)
    if m:
        u = _clean(m.group(1))
        mo = _RX_ALEX_ORIGINAL.search(folded)
        orig = _clean(mo.group(1)) if mo else sent_link
        same_as_input = (sent_link and (sent_link in u or u in sent_link)) or (orig and u == orig)
        if u.startswith(("http://", "https://")) and not same_as_input \
           and not any(k in u.lower() for k in _ALEX_SKIP_PARTS):
            return {"status": "ok", "original": orig or sent_link, "bypassed": u, "raw": stripped[:300]}

    r = parse_nick_message(text, entities, sent_link)
    if not r:
        return None
    if r.get("status") != "ok":
        return r
    b = r.get("bypassed")
    if isinstance(b, list):
        b = next((x for x in b if not any(k in x.lower() for k in _ALEX_SKIP_PARTS)), b[0] if b else None)
    if not b:
        return None
    r["bypassed"] = b
    return r


def make_alex_dm_handler(acc_id):
    async def on_dm(event):
        with accounts_lock:
            state = accounts.get(acc_id)
        if not state:
            return

        alex_bot_id = state.get("alex_bot_id")
        if alex_bot_id:
            if event.sender_id != alex_bot_id:
                return
        else:
            try:
                sndr = await event.get_sender()
                u = (getattr(sndr, 'username', '') or '').lower()
                if 'alex' not in u:
                    return
            except Exception:
                return

        msg  = event.message
        text = (msg.text or msg.caption or '').strip()
        if not text:
            return

        alex_lock = state.get("alex_dm_lock")
        if not alex_lock:
            return

        with alex_lock:
            queue = state.get("alex_dm_queue", [])
            if not queue:
                return
            req_id = queue[0]

        with accounts_lock:
            req = state.get("pending", {}).get(req_id)
        if not req or req.get('done'):
            with alex_lock:
                if queue and queue[0] == req_id:
                    queue.pop(0)
            return

        incoming_id = getattr(msg, "id", None)
        sent_id = req.get("alex_sent_id")
        if sent_id and incoming_id and incoming_id <= sent_id:
            return

        r = parse_alex_message(text, msg.entities or [], req['link'])
        if r and r.get("original") and not _same_link(r["original"], req["link"]):
            return
        _trace("ALEX_BOT", f"received for {req['link']}: text={text[:500]!r} parsed={r}")
        req["last_alex_ts"] = time.time()
        if r is None:
            folded_text = _fold(text)
            is_known_failure = _RX_ERR.search(folded_text) and not _RX_ALEX_BYPASSED.search(folded_text)
            if (TRACE_BOTS or is_known_failure) \
                    and not _RX_ALEX_PROGRESS.search(folded_text) \
                    and not _RX_RATE.search(folded_text):
                with alex_lock:
                    if queue and queue[0] == req_id:
                        queue.pop(0)
                req['alex_bot_result'] = {
                    "status": "failed",
                    "error": "Alex parser found no bypassed URL",
                    "raw": text[:500],
                }
                req['alex_bot_event'].set()
            return

        with alex_lock:
            if queue and queue[0] == req_id:
                queue.pop(0)

        req['alex_bot_result'] = r
        req['alex_bot_event'].set()
    return on_dm


async def _run_account(acc_id):
    with accounts_lock:
        state = accounts.get(acc_id)
    if not state:
        return

    api_id   = state['api_id']
    api_hash = state['api_hash']
    sess     = state['session_string']

    loop = asyncio.get_event_loop()
    tg = TelegramClient(
        StringSession(sess), api_id, api_hash,
        connection=ConnectionTcpAbridged,
        auto_reconnect=True, receive_updates=True, loop=loop,
    )
    with accounts_lock:
        accounts[acc_id]['client'] = tg
        accounts[acc_id]['loop']   = loop

    try:
        await tg.start()
        if not await tg.is_user_authorized():
            raise Exception("Session invalid / expired")

        try:
            ent = await tg.get_entity(DZHQ_BOT)
            with accounts_lock:
                accounts[acc_id]['dzhq_bot_id'] = ent.id
        except Exception:
            pass

        try:
            ent3 = await tg.get_entity(NICK_BOT)
            with accounts_lock:
                accounts[acc_id]['nick_bot_id'] = ent3.id
            nick_id = ent3.id
        except Exception:
            nick_id = None
            print(f"[Acc {acc_id}] ⚠️ Could not resolve {NICK_BOT}")

        try:
            ent4 = await tg.get_entity(ALEX_BOT)
            with accounts_lock:
                accounts[acc_id]['alex_bot_id'] = ent4.id
            alex_id = ent4.id
        except Exception:
            alex_id = None
            print(f"[Acc {acc_id}] ⚠️ Could not resolve {ALEX_BOT}")

        dzhq_h = make_dzhq_handler(acc_id)
        tg.add_event_handler(dzhq_h, events.NewMessage(chats=DZHQ_GROUP))
        tg.add_event_handler(dzhq_h, events.MessageEdited(chats=DZHQ_GROUP))

        alex_h = make_alex_dm_handler(acc_id)
        if alex_id:
            tg.add_event_handler(alex_h, events.NewMessage(from_users=alex_id, incoming=True, func=lambda e: e.is_private))
            tg.add_event_handler(alex_h, events.MessageEdited(from_users=alex_id, incoming=True, func=lambda e: e.is_private))
        else:
            tg.add_event_handler(alex_h, events.NewMessage(incoming=True, func=lambda e: e.is_private))
            tg.add_event_handler(alex_h, events.MessageEdited(incoming=True, func=lambda e: e.is_private))

        nick_h = make_nick_dm_handler(acc_id)
        if nick_id:
            tg.add_event_handler(nick_h, events.NewMessage(from_users=nick_id, incoming=True, func=lambda e: e.is_private))
            tg.add_event_handler(nick_h, events.MessageEdited(from_users=nick_id, incoming=True, func=lambda e: e.is_private))
        else:
            tg.add_event_handler(nick_h, events.NewMessage(incoming=True, func=lambda e: e.is_private))
            tg.add_event_handler(nick_h, events.MessageEdited(incoming=True, func=lambda e: e.is_private))

        me = await tg.get_me()
        with accounts_lock:
            accounts[acc_id].update({
                "status":        "active",
                "username":      getattr(me, 'username', None),
                "first_name":    getattr(me, 'first_name', None),
                "error_message": None,
            })
        print(f"[Acc {acc_id}] ✅ {me.first_name} (@{me.username})")
        await tg.run_until_disconnected()

    except Exception as e:
        err = str(e)
        print(f"[Acc {acc_id}] ❌ {err}")
        with accounts_lock:
            if acc_id in accounts:
                accounts[acc_id].update({"status": "error", "error_message": err})

def _thread_target(acc_id):
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        loop.run_until_complete(_run_account(acc_id))
    except Exception as e:
        print(f"[Acc {acc_id}] Thread crash: {e}")
        with accounts_lock:
            if acc_id in accounts:
                accounts[acc_id]['status'] = 'error'

def _start_account_thread(acc_id):
    t = threading.Thread(target=_thread_target, args=(acc_id,), daemon=True)
    t.start()
    with accounts_lock:
        if acc_id in accounts:
            accounts[acc_id]['thread'] = t

def _stop_account(acc_id):
    with accounts_lock:
        state = accounts.get(acc_id)
    if not state:
        return
    tg   = state.get("client")
    loop = state.get("loop")
    if tg and loop and loop.is_running():
        try:
            asyncio.run_coroutine_threadsafe(tg.disconnect(), loop).result(timeout=5)
        except Exception:
            pass


# ==================== ACCOUNT SELECTION ====================
def get_next_active():
    global round_robin_idx
    with accounts_lock:
        active = [(k, v) for k, v in accounts.items() if v.get("status") == "active"]
    if not active:
        return None, None
    with rr_lock:
        idx = round_robin_idx % len(active)
        round_robin_idx = (round_robin_idx + 1) % len(active)
    return active[idx]


# ==================== ALEX API + ALEX BOT RACE ====================
def alex_race(link):
    use_bot = bot_settings.get("alex_bot", True)

    race_event  = threading.Event()
    winner      = {}
    win_lock    = threading.Lock()
    errors      = {}
    errors_lock = threading.Lock()
    error_goal  = 1

    def _record_error(source, message):
        nonlocal error_goal
        with errors_lock:
            errors[source] = message
            should_stop = len(errors) >= error_goal
        if should_stop:
            race_event.set()

    def _declare(source, url, extra=None):
        with win_lock:
            if race_event.is_set():
                return
            winner['source'] = source
            winner['url']    = url
            winner['extra']  = extra or {}
            race_event.set()

    def _api_racer():
        res, err = alex_bypass(link)
        if res:
            _declare(
                "alex",
                res["bypassed"],
                {
                    "module": res.get("raw_type", "alex_api"),
                    "account": "alex_api",
                },
            )
        else:
            _record_error("api", err)

    threads = [threading.Thread(target=_api_racer, daemon=True)]

    acc_id = None
    req_id = None
    req_entry = None
    acc_state = None

    if use_bot:
        acc_id, acc_state = get_next_active()
        error_goal = 1 + int(bool(acc_state))
        if acc_state:
            req_id    = secrets.token_hex(8)
            req_entry = {
                "link":            link,
                "ts":              time.time(),
                "done":            False,
                "alex_sent_id":    None,
                "last_alex_ts":    None,
                "alex_bot_event":  threading.Event(),
                "alex_bot_result": None,
            }
            with accounts_lock:
                accounts[acc_id]["pending"][req_id] = req_entry
                alk = accounts[acc_id].get("alex_dm_lock")
                if alk:
                    with alk:
                        accounts[acc_id]["alex_dm_queue"].append(req_id)

            loop = acc_state.get("loop")

            async def _send_alex():
                sent = await acc_state["client"].send_message(ALEX_BOT, link)
                req_entry["alex_sent_id"] = getattr(sent, "id", None)
                req_entry["last_alex_ts"] = time.time()

            def _bot_racer():
                try:
                    asyncio.run_coroutine_threadsafe(_send_alex(), loop).result(timeout=12)
                except Exception as e:
                    _record_error("bot", f"Alex bot send error: {e}")
                    return
                ev = req_entry["alex_bot_event"]
                while not race_event.is_set():
                    idle_timeout = (
                        BYPASS_IDLE_TIMEOUT_SEC
                        if BYPASS_IDLE_TIMEOUT_SEC > 0
                        else ALEX_BOT_TIMEOUT_SEC
                    )
                    last_seen = req_entry.get("last_alex_ts") or time.time()
                    rem = None if idle_timeout <= 0 else last_seen + idle_timeout - time.time()
                    if rem is not None and rem <= 0:
                        _record_error("bot", "Alex bot idle timeout (no new message)")
                        break
                    if ev.wait(timeout=0.3 if rem is None else min(0.3, rem)):
                        r = req_entry.get("alex_bot_result")
                        if r and r.get("bypassed"):
                            _declare(
                                "alex_bot",
                                r["bypassed"],
                                {
                                    "module": "alex_bot",
                                    "account": acc_state.get("name") or acc_id,
                                },
                            )
                        else:
                            _record_error(
                                "bot",
                                (r or {}).get("error") or "Alex bot no result",
                            )
                        break

            threads.append(threading.Thread(target=_bot_racer, daemon=True))
        else:
            errors['bot'] = "No active Telegram account for Alex bot"

    for t in threads:
        t.start()

    configured = [
        value
        for value in (ALEX_TIMEOUT_SEC, ALEX_BOT_TIMEOUT_SEC, BYPASS_IDLE_TIMEOUT_SEC)
        if value > 0
    ]
    race_budget = min(
        ALEX_RACE_MAX_TIMEOUT_SEC,
        max(configured, default=30.0) + 5.0,
    )
    if not race_event.wait(timeout=race_budget):
        race_event.set()
        with errors_lock:
            errors.setdefault("race", "Alex resolver timed out")

    if acc_id and req_id:
        with accounts_lock:
            if acc_id in accounts:
                accounts[acc_id]["pending"].pop(req_id, None)
                alk = accounts[acc_id].get("alex_dm_lock")
                if alk:
                    with alk:
                        q = accounts[acc_id].get("alex_dm_queue", [])
                        if req_id in q:
                            q.remove(req_id)

    if winner.get('url'):
        return winner, None

    msg = " | ".join(f"{k}: {v}" for k, v in errors.items() if v) or "Alex API and Alex bot both failed"
    return None, msg


# ==================== FLASK APP ====================
app = Flask(__name__)
app.secret_key = SECRET_KEY
app.json.sort_keys = False


def require_auth(f):
    @wraps(f)
    def wrapper(*args, **kwargs):
        token = request.headers.get('X-Admin-Token') or flask_session.get('admin_token')
        if not token or token not in admin_tokens:
            if request.path.startswith('/admin/api/'):
                return jsonify({"error": "Unauthorized"}), 401
            return redirect('/admin/login')
        return f(*args, **kwargs)
    return wrapper


# ==================== ADMIN HTML ====================
ADMIN_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Rdx Admin & API Control Panel</title>
<link href="https://fonts.googleapis.com/css2?family=Inter:wght@300;400;500;600;700;900&family=JetBrains+Mono:wght@400;600&display=swap" rel="stylesheet">
<style>
  *, *::before, *::after { box-sizing: border-box; margin: 0; padding: 0; }
  :root {
    --bg: #030712; --bg2: #0d1117; --bg3: #111827;
    --violet: #8b5cf6; --cyan: #06b6d4; --pink: #ec4899;
    --green: #22c55e; --amber: #f59e0b; --red: #ef4444; --blue: #3b82f6;
    --text: #e2e8f0; --muted: #64748b; --border: #1e293b;
    --card: rgba(255,255,255,0.03); --card-border: rgba(255,255,255,0.07);
  }
  body { font-family: 'Inter', sans-serif; background: var(--bg); color: var(--text); min-height: 100vh; overflow-x: hidden; }
  .bubbles { position: fixed; inset: 0; overflow: hidden; pointer-events: none; z-index: 0; }
  .bubble { position: absolute; border-radius: 50%; opacity: 0.15; animation: float linear infinite; }
  @keyframes float { 0%{transform:translateY(100vh) scale(0);opacity:0} 10%{opacity:0.15} 90%{opacity:0.1} 100%{transform:translateY(-100px) scale(1);opacity:0} }
  .login-wrap { display: flex; align-items: center; justify-content: center; min-height: 100vh; position: relative; z-index: 10; padding: 1rem; }
  .login-card { background: rgba(255,255,255,0.04); border: 1px solid rgba(255,255,255,0.1); backdrop-filter: blur(24px); border-radius: 1.25rem; padding: 2.5rem; width: 100%; max-width: 400px; position: relative; overflow: hidden; box-shadow: 0 25px 50px rgba(0,0,0,0.8); animation: slideUp 0.5s ease; }
  @keyframes slideUp { from{opacity:0;transform:translateY(24px) scale(0.97)} to{opacity:1;transform:none} }
  .login-card::before { content:''; position:absolute; top:0; left:0; right:0; height:3px; background:linear-gradient(90deg,var(--violet),var(--cyan),var(--pink)); }
  .login-icon { width:64px; height:64px; background:rgba(255,255,255,0.05); border:1px solid rgba(255,255,255,0.1); border-radius:1rem; display:flex; align-items:center; justify-content:center; margin:0 auto 1.5rem; font-size:2rem; }
  .login-title { text-align:center; font-size:1.75rem; font-weight:900; text-transform:uppercase; letter-spacing:.1em; background:linear-gradient(90deg,var(--violet),var(--cyan),var(--pink)); background-size:200%; -webkit-background-clip:text; -webkit-text-fill-color:transparent; animation:grad 6s ease infinite; background-clip:text; margin-bottom:.25rem; }
  @keyframes grad { 0%,100%{background-position:0% 50%} 50%{background-position:100% 50%} }
  .login-sub { text-align:center; color:var(--muted); font-family:'JetBrains Mono',monospace; font-size:.75rem; letter-spacing:.15em; margin-bottom:2rem; }
  .form-group { margin-bottom:1rem; }
  .form-input { width:100%; background:rgba(0,0,0,0.4); border:1px solid rgba(255,255,255,0.1); border-radius:.75rem; padding:1rem; color:var(--text); font-family:'JetBrains Mono',monospace; font-size:.9rem; letter-spacing:.2em; text-align:center; outline:none; transition:border-color .2s; }
  .form-input:focus { border-color:var(--violet); box-shadow:0 0 0 2px rgba(139,92,246,0.2); }
  .btn-primary { width:100%; padding:1rem; background:linear-gradient(135deg,var(--violet),var(--cyan)); border:none; border-radius:.75rem; color:white; font-weight:700; font-size:.85rem; letter-spacing:.15em; text-transform:uppercase; cursor:pointer; transition:opacity .2s,transform .1s; box-shadow:0 0 20px rgba(139,92,246,0.4); }
  .btn-primary:hover { opacity:.9; }
  .btn-primary:active { transform:scale(.98); }
  .btn-primary:disabled { opacity:.5; cursor:not-allowed; }
  .err-msg { color:var(--red); font-size:.8rem; margin-top:.75rem; text-align:center; font-family:'JetBrains Mono',monospace; }
  .app { display:none; min-height:100vh; }
  .app.visible { display:flex; }
  .sidebar { width:240px; min-height:100vh; background:var(--bg2); border-right:1px solid var(--border); display:flex; flex-direction:column; position:sticky; top:0; height:100vh; overflow-y:auto; z-index:10; }
  .sidebar-logo { padding:1.5rem 1.25rem; border-bottom:1px solid var(--border); }
  .sidebar-logo-text { font-weight:900; font-size:1rem; text-transform:uppercase; letter-spacing:.1em; background:linear-gradient(90deg,var(--violet),var(--cyan)); -webkit-background-clip:text; -webkit-text-fill-color:transparent; background-clip:text; animation:grad 6s ease infinite; background-size:200%; }
  .sidebar-sub { font-size:.65rem; color:var(--muted); font-family:'JetBrains Mono',monospace; letter-spacing:.1em; margin-top:.2rem; }
  .sidebar-nav { flex:1; padding:.75rem; }
  .nav-item { display:flex; align-items:center; gap:.75rem; padding:.65rem .875rem; border-radius:.625rem; color:var(--muted); font-size:.85rem; font-weight:500; cursor:pointer; transition:all .15s; margin-bottom:.25rem; border:none; background:none; width:100%; text-align:left; }
  .nav-item:hover { background:rgba(255,255,255,0.04); color:var(--text); }
  .nav-item.active { background:rgba(139,92,246,0.15); color:var(--violet); border:1px solid rgba(139,92,246,0.2); }
  .nav-icon { font-size:1rem; width:1.25rem; text-align:center; }
  .sidebar-footer { padding:.75rem; border-top:1px solid var(--border); }
  .btn-logout { display:flex; align-items:center; gap:.75rem; padding:.65rem .875rem; border-radius:.625rem; color:var(--red); font-size:.85rem; font-weight:500; cursor:pointer; transition:all .15s; border:none; background:none; width:100%; }
  .btn-logout:hover { background:rgba(239,68,68,0.1); }
  .main { flex:1; overflow-y:auto; background:var(--bg); position:relative; z-index:5; }
  .page { display:none; padding:2rem; max-width:1280px; }
  .page.active { display:block; }
  .page-header { margin-bottom:2rem; }
  .page-title { font-size:1.75rem; font-weight:900; text-transform:uppercase; letter-spacing:.08em; background:linear-gradient(90deg,var(--violet),var(--cyan),var(--pink)); -webkit-background-clip:text; -webkit-text-fill-color:transparent; background-clip:text; animation:grad 6s ease infinite; background-size:200%; }
  .page-sub { color:var(--muted); font-family:'JetBrains Mono',monospace; font-size:.75rem; letter-spacing:.1em; margin-top:.25rem; }
  .glass { background:var(--card); border:1px solid var(--card-border); backdrop-filter:blur(12px); border-radius:1rem; }
  .stat-grid { display:grid; grid-template-columns:repeat(auto-fit,minmax(175px,1fr)); gap:1rem; margin-bottom:2rem; }
  .stat-card { padding:1.25rem; position:relative; overflow:hidden; }
  .stat-card-icon { font-size:1.5rem; margin-bottom:.75rem; }
  .stat-card-value { font-size:1.85rem; font-weight:900; margin-bottom:.25rem; }
  .stat-card-label { font-size:.7rem; color:var(--muted); font-family:'JetBrains Mono',monospace; text-transform:uppercase; letter-spacing:.1em; }
  .badge { display:inline-flex; align-items:center; gap:.35rem; padding:.25rem .625rem; border-radius:.375rem; font-size:.7rem; font-weight:700; font-family:'JetBrains Mono',monospace; text-transform:uppercase; letter-spacing:.08em; border:1px solid transparent; }
  .badge-active { background:rgba(34,197,94,.12); color:var(--green); border-color:rgba(34,197,94,.25); }
  .badge-paused { background:rgba(245,158,11,.12); color:var(--amber); border-color:rgba(245,158,11,.25); }
  .badge-error { background:rgba(239,68,68,.12); color:var(--red); border-color:rgba(239,68,68,.25); }
  .badge-connecting { background:rgba(59,130,246,.12); color:var(--blue); border-color:rgba(59,130,246,.25); }
  .dot { width:8px; height:8px; border-radius:50%; display:inline-block; }
  .dot-active { background:var(--green); box-shadow:0 0 6px var(--green); animation:pulse 2s infinite; }
  .dot-paused { background:var(--amber); }
  .dot-error { background:var(--red); box-shadow:0 0 6px var(--red); animation:pulse 1s infinite; }
  .dot-connecting { background:var(--blue); animation:spin 1s linear infinite; }
  @keyframes pulse { 0%,100%{opacity:1} 50%{opacity:.4} }
  @keyframes spin { to{transform:rotate(360deg)} }
  .table-wrap { overflow-x:auto; }
  table { width:100%; border-collapse:collapse; }
  th { padding:.875rem 1.05rem; text-align:left; font-size:.68rem; font-weight:600; color:var(--muted); text-transform:uppercase; letter-spacing:.1em; font-family:'JetBrains Mono',monospace; border-bottom:1px solid var(--border); background:rgba(255,255,255,.02); }
  td { padding:.875rem 1.05rem; font-size:.83rem; border-bottom:1px solid rgba(255,255,255,.04); vertical-align:middle; }
  tr:last-child td { border-bottom:none; }
  tr:hover td { background:rgba(255,255,255,.02); }
  .btn { display:inline-flex; align-items:center; gap:.4rem; padding:.42rem .78rem; border-radius:.5rem; font-size:.78rem; font-weight:600; cursor:pointer; transition:all .15s; border:1px solid transparent; font-family:inherit; }
  .btn-sm { padding:.28rem .55rem; font-size:.71rem; }
  .btn-violet { background:rgba(139,92,246,.15); color:var(--violet); border-color:rgba(139,92,246,.3); }
  .btn-violet:hover { background:rgba(139,92,246,.25); }
  .btn-cyan { background:rgba(6,182,212,.15); color:var(--cyan); border-color:rgba(6,182,212,.3); }
  .btn-cyan:hover { background:rgba(6,182,212,.25); }
  .btn-green { background:rgba(34,197,94,.15); color:var(--green); border-color:rgba(34,197,94,.3); }
  .btn-green:hover { background:rgba(34,197,94,.25); }
  .btn-amber { background:rgba(245,158,11,.15); color:var(--amber); border-color:rgba(245,158,11,.25); }
  .btn-amber:hover { background:rgba(245,158,11,.25); }
  .btn-red { background:rgba(239,68,68,.15); color:var(--red); border-color:rgba(239,68,68,.3); }
  .btn-red:hover { background:rgba(239,68,68,.25); }
  .modal-overlay { display:none; position:fixed; inset:0; background:rgba(0,0,0,.7); backdrop-filter:blur(8px); z-index:1000; align-items:center; justify-content:center; padding:1rem; }
  .modal-overlay.open { display:flex; }
  .modal { background:var(--bg2); border:1px solid rgba(255,255,255,.1); border-radius:1.25rem; width:100%; max-width:540px; overflow:hidden; box-shadow:0 25px 50px rgba(0,0,0,.8); animation:slideUp .3s ease; }
  .modal-header { padding:1.25rem 1.5rem; border-bottom:1px solid var(--border); background:rgba(255,255,255,.02); }
  .modal-title { font-weight:800; text-transform:uppercase; letter-spacing:.08em; font-size:1rem; background:linear-gradient(90deg,var(--violet),var(--cyan)); -webkit-background-clip:text; -webkit-text-fill-color:transparent; background-clip:text; }
  .modal-body { padding:1.5rem; }
  .modal-footer { padding:1rem 1.5rem; border-top:1px solid var(--border); display:flex; gap:.75rem; justify-content:flex-end; }
  .field { margin-bottom:1rem; }
  .field label { display:block; font-size:.7rem; color:var(--muted); font-family:'JetBrains Mono',monospace; text-transform:uppercase; letter-spacing:.1em; margin-bottom:.4rem; }
  .field input, .field textarea, .field select { width:100%; background:rgba(0,0,0,.4); border:1px solid rgba(255,255,255,.1); border-radius:.625rem; padding:.65rem .875rem; color:var(--text); font-family:'JetBrains Mono',monospace; font-size:.8rem; outline:none; transition:border-color .2s; resize:vertical; }
  .field input:focus, .field textarea:focus, .field select:focus { border-color:var(--violet); box-shadow:0 0 0 2px rgba(139,92,246,.15); }
  .field-row { display:grid; grid-template-columns:1fr 1fr; gap:.75rem; }
  .section-header { display:flex; align-items:center; justify-content:space-between; margin-bottom:1rem; flex-wrap:wrap; gap:.75rem; }
  .actions-bar { display:flex; gap:.5rem; flex-wrap:wrap; }
  .text-mono { font-family:'JetBrains Mono',monospace; }
  .text-muted { color:var(--muted); }
  .text-xs { font-size:.72rem; }
  .empty-state { padding:3rem; text-align:center; color:var(--muted); font-family:'JetBrains Mono',monospace; font-size:.75rem; text-transform:uppercase; letter-spacing:.1em; }
  .toast-container { position:fixed; bottom:1.5rem; right:1.5rem; z-index:9999; display:flex; flex-direction:column; gap:.5rem; }
  .toast { padding:.75rem 1.25rem; border-radius:.625rem; font-size:.82rem; font-weight:600; animation:slideUp .3s ease; max-width:340px; border:1px solid transparent; }
  .toast-success { background:rgba(34,197,94,.15); color:var(--green); border-color:rgba(34,197,94,.3); }
  .toast-error { background:rgba(239,68,68,.15); color:var(--red); border-color:rgba(239,68,68,.3); }
  .refresh-indicator { display:inline-block; width:8px; height:8px; border-radius:50%; background:var(--cyan); animation:pulse 1s infinite; margin-left:.5rem; }
  .toggle-switch { position:relative; width:44px; height:24px; flex-shrink:0; }
  .toggle-switch input { opacity:0; width:0; height:0; }
  .toggle-slider { position:absolute; cursor:pointer; inset:0; background:#374151; border-radius:24px; transition:.3s; }
  .toggle-slider::before { position:absolute; content:""; height:18px; width:18px; left:3px; bottom:3px; background:#fff; border-radius:50%; transition:.3s; }
  input:checked + .toggle-slider { background:var(--green); }
  input:checked + .toggle-slider::before { transform:translateX(20px); }
  pre.json-box { background:rgba(0,0,0,.55); border:1px solid var(--border); border-radius:.75rem; padding:1rem; font-family:'JetBrains Mono',monospace; font-size:.76rem; color:#a5f3fc; overflow-x:auto; max-height:420px; white-space:pre-wrap; word-break:break-word; }
  .key-pill { display:inline-flex; align-items:center; gap:.35rem; background:rgba(0,0,0,.45); border:1px solid var(--border); padding:.25rem .55rem; border-radius:.4rem; font-family:'JetBrains Mono',monospace; font-size:.74rem; color:#e9d5ff; }
  .quota-chip { display:inline-block; padding:.14rem .42rem; border-radius:.35rem; font-size:.69rem; font-family:'JetBrains Mono',monospace; background:rgba(6,182,212,.1); color:var(--cyan); border:1px solid rgba(6,182,212,.22); margin-bottom:.2rem; }
  .quota-chip.warn { background:rgba(245,158,11,.12); color:var(--amber); border-color:rgba(245,158,11,.25); }
  .quota-chip.full { background:rgba(239,68,68,.12); color:var(--red); border-color:rgba(239,68,68,.25); }
  .url-snippet { font-family:'JetBrains Mono',monospace; font-size:.74rem; word-break:break-all; max-width:260px; }
  @media (max-width:640px) { .sidebar{width:56px} .sidebar-logo-text,.sidebar-sub,.nav-item span{display:none} .nav-item{justify-content:center} .page{padding:1rem} .field-row{grid-template-columns:1fr} }
</style>
</head>
<body>
<div class="bubbles" id="bubbles"></div>

<!-- Login -->
<div class="login-wrap" id="loginScreen">
  <div class="login-card">
    <div class="login-icon">🔐</div>
    <div class="login-title">Rdx Admin</div>
    <div class="login-sub">SECURE TERMINAL ACCESS</div>
    <form id="loginForm">
      <div class="form-group">
        <input class="form-input" type="password" id="passwordInput" placeholder="Enter access code" autocomplete="off">
      </div>
      <button class="btn-primary" type="submit" id="loginBtn">INITIALIZE</button>
      <div class="err-msg" id="loginErr" style="display:none"></div>
    </form>
  </div>
</div>

<!-- Main App -->
<div class="app" id="mainApp">
  <nav class="sidebar">
    <div class="sidebar-logo">
      <div class="sidebar-logo-text">Rdx Admin</div>
      <div class="sidebar-sub">API & BYPASS CONTROL</div>
    </div>
    <div class="sidebar-nav">
      <button class="nav-item active" onclick="showPage('dashboard')" id="nav-dashboard"><span class="nav-icon">📊</span><span>Dashboard</span></button>
      <button class="nav-item" onclick="showPage('custom')" id="nav-custom"><span class="nav-icon">🔗</span><span>Custom URLs</span></button>
      <button class="nav-item" onclick="showPage('keys')" id="nav-keys"><span class="nav-icon">🔑</span><span>API Keys</span></button>
      <button class="nav-item" onclick="showPage('accounts')" id="nav-accounts"><span class="nav-icon">👤</span><span>Accounts</span></button>
      <button class="nav-item" onclick="showPage('bots')" id="nav-bots"><span class="nav-icon">⚡</span><span>Bots</span></button>
      <button class="nav-item" onclick="showPage('tester')" id="nav-tester"><span class="nav-icon">🧪</span><span>Live Test</span></button>
    </div>
    <div class="sidebar-footer">
      <button class="btn-logout" onclick="logout()"><span class="nav-icon">🚪</span><span>Logout</span></button>
    </div>
  </nav>

  <main class="main">
    <!-- Dashboard -->
    <div class="page active" id="page-dashboard">
      <div class="page-header">
        <div class="page-title">System Overview</div>
        <div class="page-sub">LIVE STATUS <span class="refresh-indicator"></span></div>
      </div>
      <div class="stat-grid" id="statGrid"></div>

      <!-- Maintenance Mode Switch Card -->
      <div class="glass" style="padding:1.25rem 1.5rem;margin-bottom:1.5rem;display:flex;align-items:center;justify-content:space-between;gap:1rem;flex-wrap:wrap;">
        <div style="flex:1;min-width:240px;">
          <div style="font-weight:700;font-size:.95rem;" id="maintStatusTitle">Maintenance Mode: OFF</div>
          <div class="text-xs text-muted text-mono" id="maintStatusSub" style="margin-top:.2rem;">When ON, /bypass and /bypass/async return HTTP 503 with your maintenance message.</div>
          <div style="margin-top:.65rem;display:flex;gap:.5rem;flex-wrap:wrap;">
            <input type="text" id="maintMsgInput" placeholder="Maintenance notice message..." style="flex:1;min-width:200px;background:rgba(0,0,0,.4);border:1px solid rgba(255,255,255,.1);border-radius:.5rem;padding:.45rem .7rem;color:var(--text);font-family:'JetBrains Mono',monospace;font-size:.76rem;">
            <button class="btn btn-sm btn-cyan" onclick="saveMaintenanceMessage()">Save Notice</button>
          </div>
        </div>
        <label class="toggle-switch">
          <input type="checkbox" id="maintToggle" onchange="toggleMaintenance(this.checked)">
          <span class="toggle-slider"></span>
        </label>
      </div>

      <div class="section-header">
        <div style="font-weight:700;font-size:.9rem;">Quick Actions</div>
        <div class="actions-bar">
          <button class="btn btn-violet" onclick="showPage('custom');loadCustomBypasses()">🔗 Add Custom URL</button>
          <button class="btn btn-cyan" onclick="showPage('keys');loadKeys()">🔑 Manage API Keys</button>
          <button class="btn btn-green" onclick="apiCall('POST','/admin/api/resume-all').then(()=>{toast('All resumed','success');refresh()})">▶ Resume All</button>
          <button class="btn btn-amber" onclick="apiCall('POST','/admin/api/pause-all').then(()=>{toast('All paused','success');refresh()})">⏸ Pause All</button>
        </div>
      </div>
      <div class="glass" style="margin-top:1rem">
        <table>
          <thead><tr><th>Account</th><th>Status</th><th>Bypasses</th><th>Win Rate</th><th>Last Used</th></tr></thead>
          <tbody id="dashTable"><tr><td colspan="5" class="empty-state">Loading...</td></tr></tbody>
        </table>
      </div>
    </div>

    <!-- Custom URL Bypass Rules -->
    <div class="page" id="page-custom">
      <div class="page-header">
        <div class="page-title">Custom URL Bypass Rules</div>
        <div class="page-sub">MANUAL OVERRIDES FOR UNSUPPORTED OR CUSTOM SHORT LINKS</div>
      </div>

      <div class="glass" style="padding:1.25rem 1.5rem;margin-bottom:1.5rem;display:flex;align-items:center;justify-content:space-between;gap:1rem;flex-wrap:wrap;">
        <div>
          <div style="font-weight:700;font-size:.92rem;">How Custom URL Bypass Works</div>
          <div class="text-xs text-muted text-mono" style="margin-top:.2rem;">If a link doesn't bypass automatically, add its Source URL and Bypassed URL here. Any request to /bypass or /bypass/async for that link will immediately return your custom bypassed URL.</div>
        </div>
        <div class="actions-bar">
          <button class="btn btn-cyan" onclick="loadCustomBypasses()">🔄 Refresh</button>
          <button class="btn btn-violet" onclick="openCustomModal()">➕ Add Custom URL</button>
        </div>
      </div>

      <div class="glass">
        <div class="table-wrap">
          <table>
            <thead>
              <tr>
                <th>Label</th>
                <th>Source Link</th>
                <th>Bypassed Link</th>
                <th>Status</th>
                <th>Hits</th>
                <th>Actions</th>
              </tr>
            </thead>
            <tbody id="customTable">
              <tr><td colspan="6" class="empty-state">Loading custom URLs...</td></tr>
            </tbody>
          </table>
        </div>
      </div>
    </div>

    <!-- API Keys Control Panel -->
    <div class="page" id="page-keys">
      <div class="page-header">
        <div class="page-title">API Key Control Panel</div>
        <div class="page-sub">MANUAL OR AUTO KEYS · VALIDITY DAYS · PER-MINUTE &amp; DAILY LIMITS</div>
      </div>

      <div class="glass" style="padding:1.25rem 1.5rem;margin-bottom:1.5rem;display:flex;align-items:center;justify-content:space-between;gap:1rem;flex-wrap:wrap;">
        <div>
          <div style="font-weight:700;font-size:.92rem;" id="requireKeyLabel">Require API Key on /bypass &amp; /bypass/async: OFF</div>
          <div class="text-xs text-muted text-mono" style="margin-top:.2rem;">When ON, every bypass call requires a valid, non-expired API key within its per-minute &amp; daily quota.</div>
        </div>
        <div style="display:flex;align-items:center;gap:.75rem;">
          <button class="btn btn-cyan" onclick="loadKeys()">🔄 Refresh</button>
          <button class="btn btn-violet" onclick="openKeyModal()">➕ Generate API Key</button>
          <label class="toggle-switch">
            <input type="checkbox" id="requireKeyToggle" onchange="toggleRequireApiKey(this.checked)">
            <span class="toggle-slider"></span>
          </label>
        </div>
      </div>

      <div class="glass">
        <div class="table-wrap">
          <table>
            <thead>
              <tr>
                <th>API Key</th>
                <th>Label &amp; Mode</th>
                <th>Status</th>
                <th>Rate Limits (Min / Day)</th>
                <th>Validity / Expiry</th>
                <th>Total Usage</th>
                <th>Actions</th>
              </tr>
            </thead>
            <tbody id="keysTable">
              <tr><td colspan="7" class="empty-state">Loading keys...</td></tr>
            </tbody>
          </table>
        </div>
      </div>
    </div>

    <!-- Accounts -->
    <div class="page" id="page-accounts">
      <div class="page-header">
        <div class="page-title">Accounts</div>
        <div class="page-sub">MANAGE TELEGRAM SESSIONS</div>
      </div>
      <div class="section-header">
        <div class="actions-bar">
          <button class="btn btn-violet" onclick="openAddModal()">➕ Add Account</button>
          <button class="btn btn-green" onclick="apiCall('POST','/admin/api/resume-all').then(()=>{toast('Resumed','success');refresh()})">▶ Resume All</button>
          <button class="btn btn-amber" onclick="apiCall('POST','/admin/api/pause-all').then(()=>{toast('Paused','success');refresh()})">⏸ Pause All</button>
        </div>
      </div>
      <div class="glass" style="margin-top:1rem">
        <div class="table-wrap">
          <table>
            <thead><tr><th>Account</th><th>Status</th><th>Stats</th><th>Error</th><th>Actions</th></tr></thead>
            <tbody id="accTable"><tr><td colspan="5" class="empty-state">Loading...</td></tr></tbody>
          </table>
        </div>
      </div>
    </div>

    <!-- Bot Toggles -->
    <div class="page" id="page-bots">
      <div class="page-header">
        <div class="page-title">Bot Control</div>
        <div class="page-sub">ENABLE / DISABLE RACE BOTS — AT LEAST ONE MUST STAY ON</div>
      </div>

      <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(280px,1fr));gap:1rem;margin-bottom:1.5rem;">
        <div class="glass" style="padding:1.5rem;">
          <div style="display:flex;align-items:center;gap:.875rem;margin-bottom:1rem;">
            <div style="width:44px;height:44px;border-radius:.75rem;background:rgba(139,92,246,.15);border:1px solid rgba(139,92,246,.3);display:flex;align-items:center;justify-content:center;font-size:1.25rem;">🏆</div>
            <div>
              <div style="font-weight:700;font-size:.95rem;">DZHQ Group Bot</div>
              <div class="text-xs text-muted text-mono">@DZHQ_BypassBot · Group chat</div>
            </div>
          </div>
          <div style="display:flex;align-items:center;justify-content:space-between;padding:.875rem 1rem;background:rgba(0,0,0,.25);border-radius:.625rem;border:1px solid rgba(255,255,255,.06);">
            <div>
              <div style="font-size:.82rem;font-weight:600;" id="dzhqLabel">Enabled</div>
              <div class="text-xs text-muted text-mono">Sends /b link to DZHQ group</div>
            </div>
            <label class="toggle-switch">
              <input type="checkbox" id="dzhqToggle" onchange="toggleBot('dzhq', this.checked)">
              <span class="toggle-slider"></span>
            </label>
          </div>
        </div>

        <div class="glass" style="padding:1.5rem;">
          <div style="display:flex;align-items:center;gap:.875rem;margin-bottom:1rem;">
            <div style="width:44px;height:44px;border-radius:.75rem;background:rgba(6,182,212,.15);border:1px solid rgba(6,182,212,.3);display:flex;align-items:center;justify-content:center;font-size:1.25rem;">⚡</div>
            <div>
              <div style="font-weight:700;font-size:.95rem;">Nick DM Bot</div>
              <div class="text-xs text-muted text-mono">@Nick_Bypass_Bot · Direct message</div>
            </div>
          </div>
          <div style="display:flex;align-items:center;justify-content:space-between;padding:.875rem 1rem;background:rgba(0,0,0,.25);border-radius:.625rem;border:1px solid rgba(255,255,255,.06);">
            <div>
              <div style="font-size:.82rem;font-weight:600;" id="nickLabel">Enabled</div>
              <div class="text-xs text-muted text-mono">Sends link via private DM</div>
            </div>
            <label class="toggle-switch">
              <input type="checkbox" id="nickToggle" onchange="toggleBot('nick', this.checked)">
              <span class="toggle-slider"></span>
            </label>
          </div>
        </div>

        <div class="glass" style="padding:1.5rem;">
          <div style="display:flex;align-items:center;gap:.875rem;margin-bottom:1rem;">
            <div style="width:44px;height:44px;border-radius:.75rem;background:rgba(236,72,153,.15);border:1px solid rgba(236,72,153,.3);display:flex;align-items:center;justify-content:center;font-size:1.25rem;">🅰️</div>
            <div>
              <div style="font-weight:700;font-size:.95rem;">Alex DM Bot</div>
              <div class="text-xs text-muted text-mono">@alexbypassbot · Direct message</div>
            </div>
          </div>
          <div style="display:flex;align-items:center;justify-content:space-between;padding:.875rem 1rem;background:rgba(0,0,0,.25);border-radius:.625rem;border:1px solid rgba(255,255,255,.06);">
            <div>
              <div style="font-size:.82rem;font-weight:600;" id="alexBotLabel">Enabled</div>
              <div class="text-xs text-muted text-mono">Races Alex API on URLKing / MonteOlympus</div>
            </div>
            <label class="toggle-switch">
              <input type="checkbox" id="alexBotToggle" onchange="toggleBot('alex_bot', this.checked)">
              <span class="toggle-slider"></span>
            </label>
          </div>
        </div>

        <div class="glass" style="padding:1.5rem;grid-column:1/-1;">
          <div style="display:flex;align-items:center;gap:.875rem;margin-bottom:1rem;">
            <div style="width:44px;height:44px;border-radius:.75rem;background:rgba(251,191,36,.12);border:1px solid rgba(251,191,36,.3);display:flex;align-items:center;justify-content:center;font-size:1.25rem;">⚙️</div>
            <div>
              <div style="font-weight:700;font-size:.95rem;">DZHQ First Mode</div>
              <div class="text-xs text-muted text-mono">DZHQ tries first; Nick runs as fallback if DZHQ fails</div>
            </div>
          </div>
          <div style="display:flex;align-items:center;justify-content:space-between;padding:.875rem 1rem;background:rgba(0,0,0,.25);border-radius:.625rem;border:1px solid rgba(255,255,255,.06);">
            <div>
              <div style="font-size:.82rem;font-weight:600;" id="dzhqFirstLabel">Disabled (Parallel Race)</div>
              <div class="text-xs text-muted text-mono">Off = Both run together | On = DZHQ first, Nick fallback</div>
            </div>
            <label class="toggle-switch">
              <input type="checkbox" id="dzhqFirstToggle" onchange="toggleBot('dzhq_first', this.checked)">
              <span class="toggle-slider"></span>
            </label>
          </div>
        </div>

        <div class="glass" style="padding:1.5rem;grid-column:1/-1;">
          <div style="display:flex;align-items:center;gap:.875rem;margin-bottom:1rem;">
            <div style="width:44px;height:44px;border-radius:.75rem;background:rgba(56,189,248,.12);border:1px solid rgba(56,189,248,.3);display:flex;align-items:center;justify-content:center;font-size:1.25rem;">⚡</div>
            <div>
              <div style="font-weight:700;font-size:.95rem;">Nick First Mode</div>
              <div class="text-xs text-muted text-mono">Nick tries first; DZHQ runs as fallback if Nick fails</div>
            </div>
          </div>
          <div style="display:flex;align-items:center;justify-content:space-between;padding:.875rem 1rem;background:rgba(0,0,0,.25);border-radius:.625rem;border:1px solid rgba(255,255,255,.06);">
            <div>
              <div style="font-size:.82rem;font-weight:600;" id="nickFirstLabel">Disabled (Parallel Race)</div>
              <div class="text-xs text-muted text-mono">Off = Both run together | On = Nick first, DZHQ fallback</div>
            </div>
            <label class="toggle-switch">
              <input type="checkbox" id="nickFirstToggle" onchange="toggleBot('nick_first', this.checked)">
              <span class="toggle-slider"></span>
            </label>
          </div>
        </div>

        <div class="glass" style="padding:1.5rem;grid-column:1/-1;">
          <div style="display:flex;align-items:center;gap:.875rem;margin-bottom:1rem;">
            <div style="width:44px;height:44px;border-radius:.75rem;background:rgba(139,92,246,.12);border:1px solid rgba(139,92,246,.3);display:flex;align-items:center;justify-content:center;font-size:1.25rem;">🎲</div>
            <div>
              <div style="font-weight:700;font-size:.95rem;">Random Mode</div>
              <div class="text-xs text-muted text-mono">Switches between DZHQ and Nick in random 3-10 link batches</div>
            </div>
          </div>
          <div style="display:flex;align-items:center;justify-content:space-between;padding:.875rem 1rem;background:rgba(0,0,0,.25);border-radius:.625rem;border:1px solid rgba(255,255,255,.06);">
            <div>
              <div style="font-size:.82rem;font-weight:600;" id="randomModeLabel">Disabled</div>
              <div class="text-xs text-muted text-mono" id="randomModeInfo">Random 3-10 link batch per switch</div>
            </div>
            <label class="toggle-switch">
              <input type="checkbox" id="randomModeToggle" onchange="toggleBot('random_mode', this.checked)">
              <span class="toggle-slider"></span>
            </label>
          </div>
        </div>
      </div>

      <div class="glass" style="padding:1.25rem 1.5rem;display:flex;align-items:center;gap:1rem;flex-wrap:wrap;">
        <div style="font-size:1.5rem;">🏁</div>
        <div>
          <div style="font-weight:700;font-size:.9rem;margin-bottom:.2rem;" id="raceModeText">2-Way Race Active</div>
          <div class="text-xs text-muted text-mono" id="raceModeDesc">Both bots receive the link simultaneously — first valid response wins.</div>
        </div>
        <div id="raceBadge" class="badge badge-active" style="margin-left:auto;">RACING</div>
      </div>
    </div>

    <!-- Live Status & Bypass Tester -->
    <div class="page" id="page-tester">
      <div class="page-header">
        <div class="page-title">Live Status &amp; Bypass Tester</div>
        <div class="page-sub">REAL-TIME HEALTH CHECK · SYNC &amp; ASYNC BYPASS RUNNER</div>
      </div>

      <div class="glass" style="padding:1.25rem 1.5rem;margin-bottom:1.5rem;">
        <div class="section-header" style="margin-bottom:.75rem;">
          <div style="font-weight:700;font-size:.92rem;">Live /status Snapshot</div>
          <button class="btn btn-sm btn-cyan" onclick="loadLiveStatus()">🔄 Refresh Now</button>
        </div>
        <pre class="json-box" id="liveStatusBox" style="max-height:220px;">Click Refresh Now or wait for load...</pre>
      </div>

      <div class="glass" style="padding:1.5rem;">
        <div style="font-weight:700;font-size:.95rem;margin-bottom:1rem;">Run Live Bypass Test</div>
        <div class="field">
          <label>Target Link to Bypass</label>
          <input type="text" id="testLinkInput" placeholder="https://sfl.gl/cus8U">
        </div>
        <div class="field-row">
          <div class="field">
            <label>API Key (Optional or Select Saved Key)</label>
            <select id="testKeySelect" onchange="document.getElementById('testKeyInput').value = this.value">
              <option value="">-- No key / Manual below --</option>
            </select>
          </div>
          <div class="field">
            <label>Custom API Key Value</label>
            <input type="text" id="testKeyInput" placeholder="rdx_... or custom key">
          </div>
        </div>
        <div class="actions-bar" style="margin-bottom:1rem;">
          <button class="btn btn-violet" onclick="runLiveBypass(false)" id="runSyncBtn">⚡ Test /bypass (Sync)</button>
          <button class="btn btn-cyan" onclick="runLiveBypass(true)" id="runAsyncBtn">⏳ Test /bypass/async (Poll)</button>
        </div>
        <div id="testMeta" class="text-xs text-mono text-muted" style="margin-bottom:.5rem;">Ready</div>
        <pre class="json-box" id="testOutputBox">{}</pre>
      </div>
    </div>
  </main>
</div>

<!-- Add Account Modal -->
<div class="modal-overlay" id="addModal">
  <div class="modal">
    <div class="modal-header"><div class="modal-title">Initialize Account</div></div>
    <div class="modal-body">
      <div class="field"><label>Account Name / Label</label><input type="text" id="newName" placeholder="e.g. Worker-01"></div>
      <div class="field-row">
        <div class="field"><label>API ID</label><input type="number" id="newApiId" placeholder="12345678"></div>
        <div class="field"><label>API Hash</label><input type="text" id="newApiHash" placeholder="abcdef..."></div>
      </div>
      <div class="field"><label>Session String</label><textarea id="newSession" rows="5" placeholder="Paste Telethon session string..."></textarea></div>
    </div>
    <div class="modal-footer">
      <button class="btn" onclick="closeModal('addModal')">Cancel</button>
      <button class="btn btn-violet" onclick="submitAddAccount()">Deploy</button>
    </div>
  </div>
</div>

<!-- Update Session Modal -->
<div class="modal-overlay" id="sessionModal">
  <div class="modal">
    <div class="modal-header"><div class="modal-title" id="sessionModalTitle">Update Session</div></div>
    <div class="modal-body">
      <div class="field"><label>New Session String</label><textarea id="newSessionStr" rows="6" placeholder="Paste new Telethon session string here..."></textarea></div>
    </div>
    <div class="modal-footer">
      <button class="btn" onclick="closeModal('sessionModal')">Cancel</button>
      <button class="btn btn-cyan" onclick="submitUpdateSession()">Update Session</button>
    </div>
  </div>
</div>

<!-- Custom URL Modal -->
<div class="modal-overlay" id="customModal">
  <div class="modal">
    <div class="modal-header"><div class="modal-title" id="customModalTitle">Add Custom Bypass URL</div></div>
    <div class="modal-body">
      <div class="field">
        <label>Label / Note</label>
        <input type="text" id="customLabelInput" placeholder="e.g. Special Link #1">
      </div>
      <div class="field">
        <label>Source Link (Original URL)</label>
        <input type="text" id="customSrcInput" placeholder="https://example.com/short-xyz">
      </div>
      <div class="field">
        <label>Bypassed Link (Final Destination URL)</label>
        <input type="text" id="customDstInput" placeholder="https://mediafire.com/file/...">
      </div>
    </div>
    <div class="modal-footer">
      <button class="btn" onclick="closeModal('customModal')">Cancel</button>
      <button class="btn btn-violet" onclick="submitCustomBypass()">Save Rule</button>
    </div>
  </div>
</div>

<!-- Generate API Key Modal -->
<div class="modal-overlay" id="keyModal">
  <div class="modal">
    <div class="modal-header"><div class="modal-title">Generate API Key</div></div>
    <div class="modal-body">
      <div class="field">
        <label>Generation Mode</label>
        <select id="keyGenMode" onchange="onKeyModeChange()">
          <option value="auto">Automatic (Random rdx_... key)</option>
          <option value="manual">Manual (Enter custom key)</option>
        </select>
      </div>
      <div class="field" id="manualKeyField" style="display:none;">
        <label>Custom Key String</label>
        <input type="text" id="manualKeyInput" placeholder="e.g. RDX-VIP-2026">
      </div>
      <div class="field-row">
        <div class="field">
          <label>Label / Client Name</label>
          <input type="text" id="keyLabelInput" placeholder="e.g. Customer A">
        </div>
        <div class="field">
          <label>Validity Days (0 = Unlimited)</label>
          <input type="number" id="keyDaysInput" value="30" min="0" max="3650">
        </div>
      </div>
      <div class="field-row">
        <div class="field">
          <label>Per-Minute Limit (0 = Unlimited)</label>
          <input type="number" id="keyRpmInput" value="0" min="0" max="100000" placeholder="e.g. 10">
        </div>
        <div class="field">
          <label>Daily Limit (0 = Unlimited)</label>
          <input type="number" id="keyDailyInput" value="0" min="0" max="10000000" placeholder="e.g. 500">
        </div>
      </div>
    </div>
    <div class="modal-footer">
      <button class="btn" onclick="closeModal('keyModal')">Cancel</button>
      <button class="btn btn-violet" onclick="submitCreateKey()">Create Key</button>
    </div>
  </div>
</div>

<!-- Edit Rate Limits Modal -->
<div class="modal-overlay" id="limitsModal">
  <div class="modal">
    <div class="modal-header"><div class="modal-title" id="limitsModalTitle">Edit Key Rate Limits</div></div>
    <div class="modal-body">
      <div class="field-row">
        <div class="field">
          <label>Requests / Minute (0 = Unlimited)</label>
          <input type="number" id="editRpmInput" value="0" min="0" max="100000">
        </div>
        <div class="field">
          <label>Requests / Day (0 = Unlimited)</label>
          <input type="number" id="editDailyInput" value="0" min="0" max="10000000">
        </div>
      </div>
      <label style="display:flex;align-items:center;gap:.5rem;font-size:.78rem;color:var(--muted);cursor:pointer;">
        <input type="checkbox" id="resetQuotaCheck"> Reset current minute &amp; today's counters to 0
      </label>
    </div>
    <div class="modal-footer">
      <button class="btn" onclick="closeModal('limitsModal')">Cancel</button>
      <button class="btn btn-cyan" onclick="submitEditLimits()">Save Limits</button>
    </div>
  </div>
</div>

<!-- Extend Key Days Modal -->
<div class="modal-overlay" id="extendModal">
  <div class="modal">
    <div class="modal-header"><div class="modal-title" id="extendModalTitle">Extend Key Validity</div></div>
    <div class="modal-body">
      <div class="field">
        <label>Set Validity Days From Now (0 = Unlimited)</label>
        <input type="number" id="extendDaysInput" value="30" min="0" max="3650">
      </div>
    </div>
    <div class="modal-footer">
      <button class="btn" onclick="closeModal('extendModal')">Cancel</button>
      <button class="btn btn-cyan" onclick="submitExtendKey()">Save Validity</button>
    </div>
  </div>
</div>

<div class="toast-container" id="toastContainer"></div>

<script>
const TOKEN_KEY = 'Rdx_admin_token';
let token = localStorage.getItem(TOKEN_KEY) || '';
let currentSessionAccId = null;
let currentExtendKey = null;
let currentLimitsKey = null;
let currentEditCustomId = null;
let refreshTimer = null;

(function() {
  const colors = ['#8b5cf6','#06b6d4','#ec4899','#3b82f6','#22c55e','#f59e0b'];
  const wrap = document.getElementById('bubbles');
  for (let i = 0; i < 24; i++) {
    const b = document.createElement('div');
    b.className = 'bubble';
    const size = Math.random()*60+20;
    b.style.cssText = `width:${size}px;height:${size}px;left:${Math.random()*100}%;background:${colors[Math.floor(Math.random()*colors.length)]};animation-duration:${Math.random()*15+10}s;animation-delay:${Math.random()*-20}s;filter:blur(${Math.random()*3+1}px);`;
    wrap.appendChild(b);
  }
})();

async function apiCall(method, path, body) {
  const opts = { method, headers: { 'X-Admin-Token': token, 'Content-Type': 'application/json' } };
  if (body) opts.body = JSON.stringify(body);
  const r = await fetch(path, opts);
  if (r.status === 401) { logout(); throw new Error('Unauthorized'); }
  return r.json();
}

function toast(msg, type='success') {
  const t = document.createElement('div');
  t.className = `toast toast-${type}`;
  t.textContent = msg;
  document.getElementById('toastContainer').appendChild(t);
  setTimeout(() => t.remove(), 3500);
}

if (token) showApp();

document.getElementById('loginForm').addEventListener('submit', async e => {
  e.preventDefault();
  const pw = document.getElementById('passwordInput').value;
  const btn = document.getElementById('loginBtn');
  btn.disabled = true; btn.textContent = 'AUTHENTICATING...';
  document.getElementById('loginErr').style.display = 'none';
  try {
    const r = await fetch('/admin/api/login', { method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({password:pw}) });
    const d = await r.json();
    if (!r.ok) throw new Error(d.error || 'Access denied');
    token = d.token;
    localStorage.setItem(TOKEN_KEY, token);
    showApp();
  } catch(e) {
    const el = document.getElementById('loginErr');
    el.textContent = e.message; el.style.display = 'block';
    document.getElementById('passwordInput').value = '';
  } finally { btn.disabled = false; btn.textContent = 'INITIALIZE'; }
});

function showApp() {
  document.getElementById('loginScreen').style.display = 'none';
  document.getElementById('mainApp').classList.add('visible');
  startRefresh();
  loadBotsStatus();
  loadMaintenance();
  loadCustomBypasses();
  loadKeys();
  loadLiveStatus();
}

function logout() {
  localStorage.removeItem(TOKEN_KEY); token = '';
  stopRefresh();
  document.getElementById('mainApp').classList.remove('visible');
  document.getElementById('loginScreen').style.display = 'flex';
}

function showPage(name) {
  document.querySelectorAll('.page').forEach(p => p.classList.remove('active'));
  document.querySelectorAll('.nav-item').forEach(n => n.classList.remove('active'));
  document.getElementById('page-'+name).classList.add('active');
  document.getElementById('nav-'+name).classList.add('active');
  if (name === 'dashboard') loadMaintenance();
  if (name === 'custom') loadCustomBypasses();
  if (name === 'keys') loadKeys();
  if (name === 'tester') { loadKeys(); loadLiveStatus(); }
}

function startRefresh() { refresh(); refreshTimer = setInterval(refresh, 5000); }
function stopRefresh() { if (refreshTimer) clearInterval(refreshTimer); }

async function refresh() {
  try {
    const data = await apiCall('GET', '/admin/api/accounts');
    renderDashboard(data);
    renderAccounts(data);
  } catch(e) {}
}

function renderDashboard(accs) {
  const total    = accs.length;
  const active   = accs.filter(a=>a.status==='active').length;
  const paused   = accs.filter(a=>a.status==='paused').length;
  const errored  = accs.filter(a=>a.status==='error').length;
  const bypasses = accs.reduce((s,a)=>s+a.bypass_count,0);
  const succ     = accs.reduce((s,a)=>s+a.success_count,0);
  const rate     = bypasses>0 ? ((succ/bypasses)*100).toFixed(1) : 0;
  const stats = [
    {label:'Total Accounts', value:total,    color:'var(--violet)', icon:'👥'},
    {label:'Active',         value:active,   color:'var(--green)',  icon:'✅'},
    {label:'Paused',         value:paused,   color:'var(--amber)',  icon:'⏸'},
    {label:'Error',          value:errored,  color:'var(--red)',    icon:'⚠️'},
    {label:'Total Bypasses', value:bypasses.toLocaleString(), color:'var(--cyan)', icon:'⚡'},
    {label:'Success Rate',   value:rate+'%', color:'var(--pink)',   icon:'🎯'},
  ];
  document.getElementById('statGrid').innerHTML = stats.map(s=>`<div class="glass stat-card"><div class="stat-card-icon">${s.icon}</div><div class="stat-card-value" style="color:${s.color}">${s.value}</div><div class="stat-card-label">${s.label}</div></div>`).join('');
  document.getElementById('dashTable').innerHTML = accs.length ? accs.map(a=>`<tr><td><b>${esc(a.name)}</b>${a.username?`<div class="text-xs text-muted text-mono">@${esc(a.username)}</div>`:''}</td><td>${statusBadge(a.status)}</td><td class="text-mono text-xs">${a.bypass_count.toLocaleString()}</td><td class="text-mono" style="color:var(--cyan)">${a.bypass_count>0?((a.success_count/a.bypass_count)*100).toFixed(1)+'%':'-'}</td><td class="text-xs text-muted">${a.last_used?timeAgo(a.last_used):'Never'}</td></tr>`).join('') : '<tr><td colspan="5" class="empty-state">No accounts</td></tr>';
}

function renderAccounts(accs) {
  document.getElementById('accTable').innerHTML = accs.length ? accs.map(a=>`<tr><td><b>${esc(a.name)}</b>${a.first_name||a.username?`<div class="text-xs text-muted text-mono">${a.first_name?esc(a.first_name):''}${a.username?' @'+esc(a.username):''}</div>`:''}<div class="text-xs text-muted text-mono">ID: ${a.api_id}</div></td><td>${statusBadge(a.status)}</td><td class="text-mono text-xs"><div>Bypasses: <b>${a.bypass_count}</b></div><div style="color:var(--green)">Success: ${a.success_count}</div><div style="color:var(--red)">Failed: ${a.fail_count}</div></td><td class="text-xs" style="color:var(--red);max-width:180px;word-break:break-word">${a.error_message?esc(a.error_message):'-'}</td><td><div style="display:flex;gap:.375rem;flex-wrap:wrap">${a.status==='paused'||a.status==='error'?`<button class="btn btn-sm btn-green" onclick="toggleAcc('${a.id}','resume')">▶ Resume</button>`:`<button class="btn btn-sm btn-amber" onclick="toggleAcc('${a.id}','pause')">⏸ Pause</button>`}<button class="btn btn-sm btn-cyan" onclick="openSessionModal('${a.id}','${esc(a.name)}')">🔑 Session</button><button class="btn btn-sm btn-red" onclick="deleteAcc('${a.id}')">🗑</button></div></td></tr>`).join('') : '<tr><td colspan="5" class="empty-state">No accounts. Click "Add Account" to start.</td></tr>';
}

function statusBadge(s) {
  const cls = {active:'badge-active',paused:'badge-paused',error:'badge-error',connecting:'badge-connecting',expired:'badge-error',disabled:'badge-paused'};
  const dotCls = {active:'dot-active',paused:'dot-paused',error:'dot-error',connecting:'dot-connecting',expired:'dot-error',disabled:'dot-paused'};
  return `<span class="badge ${cls[s]||'badge-connecting'}"><span class="dot ${dotCls[s]||'dot-connecting'}"></span>${s}</span>`;
}

function esc(s) { return String(s||'').replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;'); }
function timeAgo(iso) {
  const diff = Date.now() - new Date(iso).getTime();
  const m = Math.floor(diff/60000);
  if (m < 1)  return 'just now';
  if (m < 60) return m + 'm ago';
  const h = Math.floor(m/60);
  if (h < 24) return h + 'h ago';
  return Math.floor(h/24) + 'd ago';
}

// ── Maintenance Mode ─────────────────────────────────────────────────
async function loadMaintenance() {
  try {
    const d = await apiCall('GET', '/admin/api/maintenance');
    _applyMaintenance(d);
  } catch (e) {}
}

function _applyMaintenance(d) {
  const enab = !!d.enabled;
  const tgl = document.getElementById('maintToggle');
  const title = document.getElementById('maintStatusTitle');
  const inp = document.getElementById('maintMsgInput');
  if (tgl) tgl.checked = enab;
  if (title) {
    title.textContent = `Maintenance Mode: ${enab ? 'ON (Blocking Bypass)' : 'OFF (Normal)'}`;
    title.style.color = enab ? 'var(--amber)' : 'var(--green)';
  }
  if (inp && typeof d.message === 'string' && document.activeElement !== inp) {
    inp.value = d.message;
  }
}

async function toggleMaintenance(enabled) {
  try {
    const msg = (document.getElementById('maintMsgInput')?.value || '').trim();
    const d = await apiCall('POST', '/admin/api/maintenance', { enabled, message: msg || undefined });
    _applyMaintenance(d);
    toast(`Maintenance mode ${enabled ? 'ON' : 'OFF'}`, 'success');
  } catch (e) { toast(e.message, 'error'); loadMaintenance(); }
}

async function saveMaintenanceMessage() {
  try {
    const enabled = !!document.getElementById('maintToggle')?.checked;
    const msg = (document.getElementById('maintMsgInput')?.value || '').trim();
    const d = await apiCall('POST', '/admin/api/maintenance', { enabled, message: msg });
    _applyMaintenance(d);
    toast('Maintenance notice saved', 'success');
  } catch (e) { toast(e.message, 'error'); }
}

// ── Custom URL Bypass Rules ──────────────────────────────────────────
async function loadCustomBypasses() {
  try {
    const d = await apiCall('GET', '/admin/api/custom-bypasses');
    const list = d.rules || [];
    document.getElementById('customTable').innerHTML = list.length ? list.map(r => `<tr>
      <td><b>${esc(r.label)}</b><div class="text-xs text-muted text-mono">ID: ${esc(r.id)}</div></td>
      <td><div class="url-snippet">${esc(r.source_url)}</div></td>
      <td><div class="url-snippet" style="color:var(--green)">${esc(r.bypassed_url)}</div></td>
      <td>${statusBadge(r.enabled ? 'active' : 'disabled')}</td>
      <td class="text-mono text-xs"><b>${r.hit_count || 0}</b><div class="text-muted">${r.last_hit ? timeAgo(r.last_hit) : 'Never'}</div></td>
      <td>
        <div style="display:flex;gap:.3rem;flex-wrap:wrap;">
          <button class="btn btn-sm btn-cyan" onclick="openCustomModal('${esc(r.id)}','${esc(r.label)}','${esc(r.source_url)}','${esc(r.bypassed_url)}')">Edit</button>
          <button class="btn btn-sm ${r.enabled ? 'btn-amber' : 'btn-green'}" onclick="toggleCustomBypass('${esc(r.id)}', ${!r.enabled})">${r.enabled ? 'Disable' : 'Enable'}</button>
          <button class="btn btn-sm btn-red" onclick="deleteCustomBypass('${esc(r.id)}')">🗑</button>
        </div>
      </td>
    </tr>`).join('') : '<tr><td colspan="6" class="empty-state">No custom URL bypasses added yet. Click "Add Custom URL".</td></tr>';
  } catch (e) {}
}

function openCustomModal(id='', label='', src='', dst='') {
  currentEditCustomId = id || null;
  document.getElementById('customModalTitle').textContent = id ? 'Edit Custom Bypass URL' : 'Add Custom Bypass URL';
  document.getElementById('customLabelInput').value = label;
  document.getElementById('customSrcInput').value = src;
  document.getElementById('customDstInput').value = dst;
  document.getElementById('customModal').classList.add('open');
}

async function submitCustomBypass() {
  const label = document.getElementById('customLabelInput').value.trim();
  const source_url = document.getElementById('customSrcInput').value.trim();
  const bypassed_url = document.getElementById('customDstInput').value.trim();
  if (!source_url || !bypassed_url) { toast('Both Source Link and Bypassed Link are required', 'error'); return; }
  try {
    const r = await apiCall('POST', '/admin/api/custom-bypasses', {
      id: currentEditCustomId,
      label,
      source_url,
      bypassed_url,
    });
    if (r.error) { toast(r.error, 'error'); return; }
    toast('Custom bypass URL saved!', 'success');
    closeModal('customModal');
    loadCustomBypasses();
  } catch (e) { toast(e.message, 'error'); }
}

async function toggleCustomBypass(id, enabled) {
  try {
    await apiCall('POST', '/admin/api/custom-bypasses/toggle', { id, enabled });
    toast(`Custom URL ${enabled ? 'enabled' : 'disabled'}`, 'success');
    loadCustomBypasses();
  } catch (e) { toast(e.message, 'error'); }
}

async function deleteCustomBypass(id) {
  if (!confirm('Delete this custom URL rule?')) return;
  try {
    await apiCall('DELETE', '/admin/api/custom-bypasses/' + encodeURIComponent(id));
    toast('Custom URL deleted', 'success');
    loadCustomBypasses();
  } catch (e) { toast(e.message, 'error'); }
}

async function toggleAcc(id, action) {
  try { await apiCall('POST', `/admin/api/accounts/${id}/${action}`); toast(`Account ${action}d`,'success'); refresh(); }
  catch(e) { toast(e.message,'error'); }
}
async function deleteAcc(id) {
  if (!confirm('Delete this account?')) return;
  try { await apiCall('DELETE', `/admin/api/accounts/${id}`); toast('Account deleted','success'); refresh(); }
  catch(e) { toast(e.message,'error'); }
}

function openAddModal() {
  ['newName','newApiId','newApiHash','newSession'].forEach(id=>document.getElementById(id).value='');
  document.getElementById('addModal').classList.add('open');
}
async function submitAddAccount() {
  const name=document.getElementById('newName').value.trim();
  const apiId=document.getElementById('newApiId').value.trim();
  const apiHash=document.getElementById('newApiHash').value.trim();
  const sess=document.getElementById('newSession').value.trim();
  if (!name||!apiId||!apiHash||!sess){toast('All fields required','error');return;}
  try { await apiCall('POST','/admin/api/accounts',{name,api_id:parseInt(apiId),api_hash:apiHash,session_string:sess}); toast('Account added!','success'); closeModal('addModal'); refresh(); }
  catch(e){toast(e.message,'error');}
}

function openSessionModal(id,name) {
  currentSessionAccId=id;
  document.getElementById('sessionModalTitle').textContent=`Update Session: ${name}`;
  document.getElementById('newSessionStr').value='';
  document.getElementById('sessionModal').classList.add('open');
}
async function submitUpdateSession() {
  const sess=document.getElementById('newSessionStr').value.trim();
  if (!sess){toast('Session string required','error');return;}
  try { await apiCall('PUT',`/admin/api/accounts/${currentSessionAccId}/session`,{session_string:sess}); toast('Session updated! Reconnecting...','success'); closeModal('sessionModal'); refresh(); }
  catch(e){toast(e.message,'error');}
}

// ── API Keys Panel ───────────────────────────────────────────────────
function _quotaBadgeHtml(used, limit, suffix) {
  if (!limit || limit <= 0) {
    return `<div class="quota-chip">${used} / ∞ ${suffix}</div>`;
  }
  const pct = used / limit;
  const cls = pct >= 1 ? 'quota-chip full' : (pct >= 0.8 ? 'quota-chip warn' : 'quota-chip');
  return `<div class="${cls}">${used} / ${limit} ${suffix}</div>`;
}

async function loadKeys() {
  try {
    const d = await apiCall('GET', '/admin/api/keys');
    const reqToggle = document.getElementById('requireKeyToggle');
    const reqLabel = document.getElementById('requireKeyLabel');
    if (reqToggle) reqToggle.checked = !!d.require_api_key;
    if (reqLabel) {
      reqLabel.textContent = `Require API Key on /bypass & /bypass/async: ${d.require_api_key ? 'ON (Enforced)' : 'OFF (Optional)'}`;
      reqLabel.style.color = d.require_api_key ? 'var(--green)' : 'var(--amber)';
    }
    const list = d.keys || [];
    const sel = document.getElementById('testKeySelect');
    if (sel) {
      const prev = sel.value;
      sel.innerHTML = '<option value="">-- No key / Manual below --</option>' + list.map(k =>
        `<option value="${esc(k.key)}">${esc(k.label)} (${k.computed_status}) — ${esc(k.key.slice(0,12))}...</option>`
      ).join('');
      sel.value = prev;
    }

    document.getElementById('keysTable').innerHTML = list.length ? list.map(k => {
      const expText = k.expires_at
        ? `${k.remaining_days}d left (${new Date(k.expires_at).toLocaleDateString()})`
        : 'Unlimited (Never expires)';
      return `<tr>
        <td>
          <div class="key-pill"><span>${esc(k.key)}</span></div>
          <div style="margin-top:.25rem;">
            <button class="btn btn-sm btn-cyan" style="padding:.15rem .45rem;font-size:.68rem;" onclick="copyText('${esc(k.key)}')">Copy</button>
          </div>
        </td>
        <td>
          <b>${esc(k.label)}</b>
          <div class="text-xs text-muted text-mono">Mode: ${esc(k.mode)} · Days: ${k.days || 0}</div>
        </td>
        <td>${statusBadge(k.computed_status)}</td>
        <td>
          ${_quotaBadgeHtml(k.minute_used || 0, k.rpm_limit || 0, 'min')}<br>
          ${_quotaBadgeHtml(k.daily_used || 0, k.daily_limit || 0, 'day')}
        </td>
        <td class="text-xs text-mono">${esc(expText)}</td>
        <td class="text-xs text-mono">
          <div>Total: <b>${k.usage_count}</b></div>
          <div style="color:var(--green)">OK: ${k.success_count} · Fail: ${k.fail_count}</div>
          <div class="text-muted">${k.last_used ? timeAgo(k.last_used) : 'Never'}</div>
        </td>
        <td>
          <div style="display:flex;gap:.3rem;flex-wrap:wrap;">
            <button class="btn btn-sm btn-violet" onclick="openLimitsModal('${esc(k.key)}', ${k.rpm_limit||0}, ${k.daily_limit||0})">Limits</button>
            <button class="btn btn-sm ${k.enabled ? 'btn-amber' : 'btn-green'}" onclick="toggleKey('${esc(k.key)}', ${!k.enabled})">${k.enabled ? 'Disable' : 'Enable'}</button>
            <button class="btn btn-sm btn-cyan" onclick="openExtendModal('${esc(k.key)}')">+Days</button>
            <button class="btn btn-sm btn-red" onclick="deleteKey('${esc(k.key)}')">🗑</button>
          </div>
        </td>
      </tr>`;
    }).join('') : '<tr><td colspan="7" class="empty-state">No API keys created yet. Click "Generate API Key".</td></tr>';
  } catch (e) {}
}

function copyText(txt) {
  navigator.clipboard?.writeText(txt).then(() => toast('Copied to clipboard', 'success')).catch(() => toast(txt, 'success'));
}

function openKeyModal() {
  document.getElementById('keyGenMode').value = 'auto';
  document.getElementById('manualKeyInput').value = '';
  document.getElementById('keyLabelInput').value = '';
  document.getElementById('keyDaysInput').value = '30';
  document.getElementById('keyRpmInput').value = '0';
  document.getElementById('keyDailyInput').value = '0';
  onKeyModeChange();
  document.getElementById('keyModal').classList.add('open');
}

function onKeyModeChange() {
  const mode = document.getElementById('keyGenMode').value;
  document.getElementById('manualKeyField').style.display = mode === 'manual' ? 'block' : 'none';
}

async function submitCreateKey() {
  const mode = document.getElementById('keyGenMode').value;
  const customKey = mode === 'manual' ? document.getElementById('manualKeyInput').value.trim() : '';
  const label = document.getElementById('keyLabelInput').value.trim();
  const days = parseInt(document.getElementById('keyDaysInput').value || '0', 10);
  const rpm_limit = parseInt(document.getElementById('keyRpmInput').value || '0', 10);
  const daily_limit = parseInt(document.getElementById('keyDailyInput').value || '0', 10);
  if (mode === 'manual' && !customKey) { toast('Enter a manual key string', 'error'); return; }
  try {
    const r = await apiCall('POST', '/admin/api/keys', { custom_key: customKey, label, days, rpm_limit, daily_limit });
    if (r.error) { toast(r.error, 'error'); return; }
    toast('API key created!', 'success');
    closeModal('keyModal');
    loadKeys();
  } catch (e) { toast(e.message, 'error'); }
}

function openLimitsModal(keyStr, rpm, daily) {
  currentLimitsKey = keyStr;
  document.getElementById('limitsModalTitle').textContent = `Limits: ${keyStr.slice(0, 18)}...`;
  document.getElementById('editRpmInput').value = rpm || 0;
  document.getElementById('editDailyInput').value = daily || 0;
  document.getElementById('resetQuotaCheck').checked = false;
  document.getElementById('limitsModal').classList.add('open');
}

async function submitEditLimits() {
  const rpm_limit = parseInt(document.getElementById('editRpmInput').value || '0', 10);
  const daily_limit = parseInt(document.getElementById('editDailyInput').value || '0', 10);
  const reset_counters = document.getElementById('resetQuotaCheck').checked;
  try {
    await apiCall('POST', '/admin/api/keys/limits', {
      key: currentLimitsKey,
      rpm_limit,
      daily_limit,
      reset_counters,
    });
    toast('Rate limits updated', 'success');
    closeModal('limitsModal');
    loadKeys();
  } catch (e) { toast(e.message, 'error'); }
}

async function toggleKey(keyStr, enabled) {
  try {
    await apiCall('POST', '/admin/api/keys/toggle', { key: keyStr, enabled });
    toast(`Key ${enabled ? 'enabled' : 'disabled'}`, 'success');
    loadKeys();
  } catch (e) { toast(e.message, 'error'); }
}

function openExtendModal(keyStr) {
  currentExtendKey = keyStr;
  document.getElementById('extendModalTitle').textContent = `Extend Key: ${keyStr.slice(0, 16)}...`;
  document.getElementById('extendDaysInput').value = '30';
  document.getElementById('extendModal').classList.add('open');
}

async function submitExtendKey() {
  const days = parseInt(document.getElementById('extendDaysInput').value || '0', 10);
  try {
    await apiCall('POST', '/admin/api/keys/extend', { key: currentExtendKey, days });
    toast('Validity updated', 'success');
    closeModal('extendModal');
    loadKeys();
  } catch (e) { toast(e.message, 'error'); }
}

async function deleteKey(keyStr) {
  if (!confirm('Delete this API key?')) return;
  try {
    await apiCall('DELETE', '/admin/api/keys/' + encodeURIComponent(keyStr));
    toast('Key deleted', 'success');
    loadKeys();
  } catch (e) { toast(e.message, 'error'); }
}

async function toggleRequireApiKey(enabled) {
  try {
    await apiCall('POST', '/admin/api/keys/settings', { require_api_key: enabled });
    toast(`Require API Key: ${enabled ? 'ON' : 'OFF'}`, 'success');
    loadKeys();
  } catch (e) { toast(e.message, 'error'); loadKeys(); }
}

// ── Live Status & Bypass Tester ──────────────────────────────────────
async function loadLiveStatus() {
  try {
    const r = await fetch('/status');
    const d = await r.json();
    document.getElementById('liveStatusBox').textContent = JSON.stringify(d, null, 2);
  } catch (e) {
    document.getElementById('liveStatusBox').textContent = 'Failed to fetch /status: ' + e.message;
  }
}

async function runLiveBypass(useAsync) {
  const link = document.getElementById('testLinkInput').value.trim();
  const key = document.getElementById('testKeyInput').value.trim();
  if (!link) { toast('Enter a link to test', 'error'); return; }
  const meta = document.getElementById('testMeta');
  const out = document.getElementById('testOutputBox');
  const start = performance.now();
  meta.textContent = useAsync ? 'Starting /bypass/async job...' : 'Sending request to /bypass...';
  out.textContent = 'Running...';

  const qs = new URLSearchParams({ link });
  if (key) qs.set('api_key', key);

  try {
    if (!useAsync) {
      const r = await fetch('/bypass?' + qs.toString());
      const d = await r.json();
      const elapsed = Math.round(performance.now() - start);
      meta.textContent = `HTTP ${r.status} · Client elapsed: ${elapsed}ms`;
      out.textContent = JSON.stringify(d, null, 2);
      loadKeys();
      loadCustomBypasses();
    } else {
      const r = await fetch('/bypass/async?' + qs.toString());
      const d = await r.json();
      if (!d.job_id) {
        meta.textContent = `HTTP ${r.status}`;
        out.textContent = JSON.stringify(d, null, 2);
        loadKeys();
        return;
      }
      for (let i = 0; i < 60; i++) {
        await new Promise(res => setTimeout(res, 1500));
        const sr = await fetch(`/bypass/status/${encodeURIComponent(d.job_id)}`);
        const sd = await sr.json();
        const elapsed = Math.round(performance.now() - start);
        meta.textContent = `Job ${d.job_id} · Status: ${sd.status} · Elapsed: ${elapsed}ms`;
        out.textContent = JSON.stringify(sd, null, 2);
        if (sd.status === 'success' || sd.status === 'failed') break;
      }
      loadKeys();
      loadCustomBypasses();
    }
  } catch (e) {
    meta.textContent = 'Request failed';
    out.textContent = e.message;
  }
}

function closeModal(id) { document.getElementById(id).classList.remove('open'); }
document.querySelectorAll('.modal-overlay').forEach(el=>{ el.addEventListener('click',e=>{if(e.target===el)el.classList.remove('open');}); });

// ── Bot Toggles ───────────────────────────────────────────────────────
async function loadBotsStatus() {
  try {
    const d = await apiCall('GET', '/admin/api/bots/status');
    _applyBotState(d);
  } catch(e) {}
}

function _applyBotState(d) {
  const dEl    = document.getElementById('dzhqToggle');
  const nEl    = document.getElementById('nickToggle');
  const dfEl   = document.getElementById('dzhqFirstToggle');
  const nfEl   = document.getElementById('nickFirstToggle');
  const rmEl   = document.getElementById('randomModeToggle');
  const nfLbl  = document.getElementById('nickFirstLabel');
  const rmLbl  = document.getElementById('randomModeLabel');
  const rmInfo = document.getElementById('randomModeInfo');
  const abEl   = document.getElementById('alexBotToggle');
  const abLbl  = document.getElementById('alexBotLabel');
  const dLbl   = document.getElementById('dzhqLabel');
  const nLbl   = document.getElementById('nickLabel');
  const dfLbl  = document.getElementById('dzhqFirstLabel');
  const raceText  = document.getElementById('raceModeText');
  const raceDesc  = document.getElementById('raceModeDesc');
  const raceBadge = document.getElementById('raceBadge');

  if (dEl)  dEl.checked  = d.dzhq;
  if (nEl)  nEl.checked  = d.nick;
  if (dfEl) dfEl.checked = !!d.dzhq_first;
  if (nfEl) nfEl.checked = !!d.nick_first;
  if (rmEl) rmEl.checked = !!d.random_mode;
  if (nfLbl) { nfLbl.textContent = d.nick_first ? 'ON — Nick First Mode' : 'Disabled (Parallel Race)'; nfLbl.style.color = d.nick_first ? 'var(--cyan)' : 'var(--muted)'; }
  if (rmLbl) { rmLbl.textContent = d.random_mode ? 'ON — Random Switching' : 'Disabled'; rmLbl.style.color = d.random_mode ? 'var(--green)' : 'var(--muted)'; }
  if (rmInfo) {
    if (d.random_mode && d.random && d.random.current) {
      rmInfo.textContent = `Active: ${d.random.current.toUpperCase()} — ${d.random.remaining}/${d.random.batch} links left before switch`;
    } else {
      rmInfo.textContent = 'Random 3-10 link batch per switch';
    }
  }
  if (abEl) abEl.checked = (d.alex_bot !== false);
  if (abLbl) { const on = (d.alex_bot !== false); abLbl.textContent = on ? 'Enabled' : 'Disabled'; abLbl.style.color = on ? 'var(--green)' : 'var(--red)'; }

  if (dLbl)  { dLbl.textContent  = d.dzhq       ? 'Enabled'               : 'Disabled'; dLbl.style.color  = d.dzhq       ? 'var(--green)' : 'var(--red)'; }
  if (nLbl)  { nLbl.textContent  = d.nick       ? 'Enabled'               : 'Disabled'; nLbl.style.color  = d.nick       ? 'var(--green)' : 'var(--red)'; }
  if (dfLbl) { dfLbl.textContent = d.dzhq_first ? 'ON — DZHQ First Mode'  : 'Disabled (Parallel Race)'; dfLbl.style.color = d.dzhq_first ? 'var(--amber)' : 'var(--muted)'; }

  if (raceText && raceBadge) {
    if (d.dzhq && d.nick && d.random_mode) {
      raceText.textContent = 'Random Mode — Auto Switching';
      if (raceDesc) raceDesc.textContent = 'Sends random 3-10 link batches per bot, with fallback to the other bot on failure.';
      raceBadge.className = 'badge badge-active';
      raceBadge.textContent = 'RANDOM';
    } else if (d.dzhq && d.nick && d.nick_first) {
      raceText.textContent = 'Nick First Mode — DZHQ as Fallback';
      if (raceDesc) raceDesc.textContent = 'Nick tries first; DZHQ runs as fallback if Nick fails.';
      raceBadge.className = 'badge badge-active';
      raceBadge.textContent = 'NICK FIRST';
    } else if (d.dzhq && d.nick && d.dzhq_first) {
      raceText.textContent = 'DZHQ First Mode — Nick as Fallback';
      if (raceDesc) raceDesc.textContent = 'DZHQ tries first; Nick runs as fallback if DZHQ fails.';
      raceBadge.className = 'badge badge-amber';
      raceBadge.textContent = 'DZHQ FIRST';
    } else if (d.dzhq && d.nick) {
      raceText.textContent = '2-Way Race Active — DZHQ + Nick';
      if (raceDesc) raceDesc.textContent = 'Both bots receive the link simultaneously — first valid response wins.';
      raceBadge.className = 'badge badge-active';
      raceBadge.textContent = 'RACING';
    } else {
      raceText.textContent = d.dzhq ? 'Solo Mode — DZHQ Only' : 'Solo Mode — Nick Only';
      if (raceDesc) raceDesc.textContent = d.dzhq ? 'Only DZHQ group bot is active.' : 'Only Nick DM bot is active.';
      raceBadge.className = 'badge badge-paused';
      raceBadge.textContent = 'SOLO';
    }
  }
}

async function toggleBot(bot, enabled) {
  try {
    const d = await apiCall('POST', '/admin/api/bots/toggle', {bot, enabled});
    if (!d.success) { toast(d.error || 'Cannot disable both bots', 'error'); loadBotsStatus(); return; }
    _applyBotState(d);
    const labels = { dzhq: 'DZHQ', nick: 'Nick', dzhq_first: 'DZHQ First Mode', nick_first: 'Nick First Mode', random_mode: 'Random Mode', alex_bot: 'Alex DM Bot' };
    toast(`${labels[bot] || bot} ${enabled ? 'enabled' : 'disabled'}`, 'success');
  } catch(e) { toast(e.message, 'error'); loadBotsStatus(); }
}
</script>
</body>
</html>"""


# ==================== ADMIN API ROUTES ====================
@app.route('/admin')
@app.route('/admin/')
def admin_index():
    return render_template_string(ADMIN_HTML)

@app.route('/admin/login')
def admin_login_page():
    return render_template_string(ADMIN_HTML)

@app.route('/admin/api/login', methods=['POST'])
def admin_api_login():
    d = request.get_json(silent=True) or {}
    if d.get('password') != ADMIN_PASSWORD:
        return jsonify({"error": "Invalid password"}), 401
    token = secrets.token_hex(32)
    admin_tokens.add(token)
    threading.Timer(86400, lambda: admin_tokens.discard(token)).start()
    return jsonify({"token": token, "message": "Login successful"})


# ── Maintenance Admin Endpoints ────────────────────────────────────────────────
@app.route('/admin/api/maintenance', methods=['GET'])
@require_auth
def admin_get_maintenance():
    return jsonify(get_maintenance_snapshot())


@app.route('/admin/api/maintenance', methods=['POST'])
@require_auth
def admin_set_maintenance():
    d = request.get_json(silent=True) or {}
    with maintenance_lock:
        if "enabled" in d:
            maintenance_state["enabled"] = bool(d.get("enabled"))
        if "message" in d and str(d.get("message") or "").strip():
            maintenance_state["message"] = str(d.get("message")).strip()
        maintenance_state["updated_at"] = _utcnow().isoformat()
        snap = dict(maintenance_state)
    save_maintenance_to_file()
    return jsonify(snap)


# ── Custom URL Bypass Admin Endpoints ──────────────────────────────────────────
@app.route('/admin/api/custom-bypasses', methods=['GET'])
@require_auth
def admin_list_custom_bypasses():
    with custom_bypass_lock:
        items = list(custom_bypasses.values())
    return jsonify({"total": len(items), "rules": items})


@app.route('/admin/api/custom-bypasses', methods=['POST'])
@require_auth
def admin_save_custom_bypass():
    d = request.get_json(silent=True) or {}
    rec, err = add_or_update_custom_bypass(
        source_url=d.get("source_url", ""),
        bypassed_url=d.get("bypassed_url", ""),
        label=d.get("label", ""),
        rule_id=d.get("id"),
    )
    if err:
        return jsonify({"error": err}), 400
    return jsonify({"success": True, "rule": rec})


@app.route('/admin/api/custom-bypasses/toggle', methods=['POST'])
@require_auth
def admin_toggle_custom_bypass():
    d = request.get_json(silent=True) or {}
    rid = str(d.get("id", "")).strip()
    enab = bool(d.get("enabled", True))
    with custom_bypass_lock:
        if rid not in custom_bypasses:
            return jsonify({"error": "Custom rule not found"}), 404
        custom_bypasses[rid]["enabled"] = enab
        snap = dict(custom_bypasses[rid])
    save_custom_bypasses_to_file()
    return jsonify({"success": True, "rule": snap})


@app.route('/admin/api/custom-bypasses/<rule_id>', methods=['DELETE'])
@require_auth
def admin_delete_custom_bypass(rule_id):
    with custom_bypass_lock:
        if rule_id not in custom_bypasses:
            return jsonify({"error": "Custom rule not found"}), 404
        del custom_bypasses[rule_id]
    save_custom_bypasses_to_file()
    return jsonify({"success": True})


# ── API Key Admin Endpoints ────────────────────────────────────────────────────
@app.route('/admin/api/keys', methods=['GET'])
@require_auth
def admin_list_keys():
    with api_keys_lock:
        req_flag = bool(api_key_settings.get("require_api_key", False))
        items = [_decorate_key(v) for v in api_keys.values()]
    return jsonify({
        "require_api_key": req_flag,
        "total": len(items),
        "keys": items,
    })


@app.route('/admin/api/keys', methods=['POST'])
@require_auth
def admin_create_key():
    d = request.get_json(silent=True) or {}
    rec, err = create_api_key_record(
        custom_key=d.get("custom_key", ""),
        days=d.get("days", 30),
        label=d.get("label", ""),
        rpm_limit=d.get("rpm_limit", 0),
        daily_limit=d.get("daily_limit", 0),
    )
    if err:
        return jsonify({"error": err}), 400
    return jsonify({"success": True, "key_record": rec})


@app.route('/admin/api/keys/limits', methods=['POST'])
@require_auth
def admin_update_key_limits():
    d = request.get_json(silent=True) or {}
    k = str(d.get("key", "")).strip()
    rpm_val = _to_nonneg_int(d.get("rpm_limit"), default=0)
    daily_val = _to_nonneg_int(d.get("daily_limit"), default=0)
    reset_counters = bool(d.get("reset_counters", False))
    with api_keys_lock:
        if k not in api_keys:
            return jsonify({"error": "Key not found"}), 404
        api_keys[k]["rpm_limit"] = rpm_val
        api_keys[k]["daily_limit"] = daily_val
        if reset_counters:
            api_keys[k]["daily_date"] = _today_utc_str()
            api_keys[k]["daily_used"] = 0
            _key_minute_hits.pop(k, None)
        dec = _decorate_key(api_keys[k])
    save_api_keys_to_file()
    return jsonify({"success": True, "key_record": dec})


@app.route('/admin/api/keys/toggle', methods=['POST'])
@require_auth
def admin_toggle_key():
    d = request.get_json(silent=True) or {}
    k = str(d.get("key", "")).strip()
    enab = bool(d.get("enabled", True))
    with api_keys_lock:
        if k not in api_keys:
            return jsonify({"error": "Key not found"}), 404
        api_keys[k]["enabled"] = enab
        dec = _decorate_key(api_keys[k])
    save_api_keys_to_file()
    return jsonify({"success": True, "key_record": dec})


@app.route('/admin/api/keys/extend', methods=['POST'])
@require_auth
def admin_extend_key():
    d = request.get_json(silent=True) or {}
    k = str(d.get("key", "")).strip()
    days_val = _to_nonneg_int(d.get("days"), default=30)
    with api_keys_lock:
        if k not in api_keys:
            return jsonify({"error": "Key not found"}), 404
        api_keys[k]["days"] = days_val
        api_keys[k]["expires_at"] = (
            (_utcnow() + timedelta(days=days_val)).isoformat() if days_val > 0 else None
        )
        dec = _decorate_key(api_keys[k])
    save_api_keys_to_file()
    return jsonify({"success": True, "key_record": dec})


@app.route('/admin/api/keys/settings', methods=['POST'])
@require_auth
def admin_key_settings():
    d = request.get_json(silent=True) or {}
    with api_keys_lock:
        api_key_settings["require_api_key"] = bool(d.get("require_api_key", False))
        req_flag = api_key_settings["require_api_key"]
    save_api_keys_to_file()
    return jsonify({"success": True, "require_api_key": req_flag})


@app.route('/admin/api/keys/<path:key_str>', methods=['DELETE'])
@require_auth
def admin_delete_key(key_str):
    k = urllib.parse.unquote(key_str)
    with api_keys_lock:
        if k not in api_keys:
            return jsonify({"error": "Key not found"}), 404
        del api_keys[k]
        _key_minute_hits.pop(k, None)
    save_api_keys_to_file()
    return jsonify({"success": True})


@app.route('/admin/api/accounts', methods=['GET'])
@require_auth
def admin_list_accounts():
    with accounts_lock:
        result = [{
            "id":            a["id"],
            "name":          a["name"],
            "api_id":        a["api_id"],
            "status":        a["status"],
            "bypass_count":  a["bypass_count"],
            "success_count": a["success_count"],
            "fail_count":    a["fail_count"],
            "last_used":     a["last_used"],
            "error_message": a["error_message"],
            "username":      a["username"],
            "first_name":    a["first_name"],
        } for a in accounts.values()]
    return jsonify(result)

@app.route('/admin/api/accounts', methods=['POST'])
@require_auth
def admin_add_account():
    d = request.get_json(silent=True) or {}
    name    = d.get('name', '').strip()
    api_id  = d.get('api_id')
    api_hash= d.get('api_hash', '').strip()
    sess    = d.get('session_string', '').strip()
    if not (name and api_id and api_hash and sess):
        return jsonify({"error": "Missing required fields"}), 400
    acc_id = _add_account_record(name, api_id, api_hash, sess)
    save_accounts_to_file()
    return jsonify({"id": acc_id, "message": "Account added, connecting..."})

@app.route('/admin/api/accounts/<acc_id>', methods=['DELETE'])
@require_auth
def admin_delete_account(acc_id):
    _stop_account(acc_id)
    with accounts_lock:
        if acc_id not in accounts:
            return jsonify({"error": "Account not found"}), 404
        del accounts[acc_id]
    save_accounts_to_file()
    return jsonify({"success": True})

@app.route('/admin/api/accounts/<acc_id>/pause', methods=['POST'])
@require_auth
def admin_pause_account(acc_id):
    with accounts_lock:
        if acc_id not in accounts:
            return jsonify({"error": "Account not found"}), 404
        accounts[acc_id]['status'] = 'paused'
    return jsonify({"success": True})

@app.route('/admin/api/accounts/<acc_id>/resume', methods=['POST'])
@require_auth
def admin_resume_account(acc_id):
    with accounts_lock:
        if acc_id not in accounts:
            return jsonify({"error": "Account not found"}), 404
        acc = accounts[acc_id]
        if acc['status'] == 'paused':
            if acc.get('client') and acc.get('loop'):
                acc['status'] = 'active'
            else:
                acc['status'] = 'connecting'
                threading.Thread(target=_thread_target, args=(acc_id,), daemon=True).start()
        elif acc['status'] == 'error':
            acc['status'] = 'connecting'
            acc['error_message'] = None
            threading.Thread(target=_thread_target, args=(acc_id,), daemon=True).start()
    return jsonify({"success": True})

@app.route('/admin/api/accounts/<acc_id>/session', methods=['PUT'])
@require_auth
def admin_update_session(acc_id):
    d = request.get_json(silent=True) or {}
    new_sess = d.get('session_string', '').strip()
    if not new_sess:
        return jsonify({"error": "session_string required"}), 400
    with accounts_lock:
        if acc_id not in accounts:
            return jsonify({"error": "Account not found"}), 404
    _stop_account(acc_id)
    with accounts_lock:
        accounts[acc_id].update({
            'session_string': new_sess,
            'status': 'connecting',
            'error_message': None,
            'client': None,
            'loop': None,
            'dzhq_bot_id': None,
            'nick_bot_id': None,
            'alex_bot_id': None,
            'pending': {},
        })
    _start_account_thread(acc_id)
    save_accounts_to_file()
    return jsonify({"success": True, "message": "Session updated, reconnecting..."})

@app.route('/admin/api/pause-all', methods=['POST'])
@require_auth
def admin_pause_all():
    with accounts_lock:
        for a in accounts.values():
            a['status'] = 'paused'
    return jsonify({"success": True})

@app.route('/admin/api/resume-all', methods=['POST'])
@require_auth
def admin_resume_all():
    with accounts_lock:
        for acc_id, a in accounts.items():
            if a['status'] == 'paused':
                if a.get('client') and a.get('loop'):
                    a['status'] = 'active'
                else:
                    a['status'] = 'connecting'
    with accounts_lock:
        to_restart = [acc_id for acc_id, a in accounts.items() if a['status'] == 'connecting']
    for acc_id in to_restart:
        threading.Thread(target=_thread_target, args=(acc_id,), daemon=True).start()
    return jsonify({"success": True})

def _bots_state(extra=None):
    st = {
        "dzhq":        bot_settings["dzhq"],
        "nick":        bot_settings["nick"],
        "dzhq_first":  bot_settings.get("dzhq_first", False),
        "nick_first":  bot_settings.get("nick_first", False),
        "random_mode": bot_settings.get("random_mode", False),
        "alex_bot":    bot_settings.get("alex_bot", True),
        "random":      _random_status(),
    }
    if extra:
        st.update(extra)
    return st

@app.route('/admin/api/bots/status', methods=['GET'])
@require_auth
def admin_bots_status():
    return jsonify(_bots_state())

@app.route('/admin/api/bots/toggle', methods=['POST'])
@require_auth
def admin_bots_toggle():
    d = request.get_json(silent=True) or {}
    bot  = d.get("bot")
    enab = bool(d.get("enabled", True))
    if bot not in ("dzhq", "nick", "dzhq_first", "nick_first", "random_mode", "alex_bot"):
        return jsonify({"success": False, "error": "Invalid bot name"}), 400
    if bot == "alex_bot":
        bot_settings["alex_bot"] = enab
        return jsonify(_bots_state({"success": True, "bot": bot, "enabled": enab}))
    if bot in ("dzhq_first", "nick_first", "random_mode"):
        _set_exclusive_mode(bot if enab else None)
        if bot == "random_mode":
            with _random_lock:
                _random_state["bot"] = None
                _random_state["left"] = 0
                _random_state["batch"] = 0
        return jsonify(_bots_state({"success": True, "bot": bot, "enabled": enab}))
    other = "nick" if bot == "dzhq" else "dzhq"
    if not enab and not bot_settings[other]:
        return jsonify({"success": False,
                        "error": "Cannot disable both bots — keep at least one enabled"}), 400
    bot_settings[bot] = enab
    return jsonify(_bots_state({"success": True, "bot": bot, "enabled": enab}))


# ==================== PUBLIC HOME / STATUS ====================
def _public_status():
    with accounts_lock:
        accs = [{
            "name":       a["name"],
            "username":   ("@" + a["username"]) if a.get("username") else None,
            "first_name": a.get("first_name"),
            "status":     a["status"],
            "online":     a["status"] == "active",
            "bypasses":   a["bypass_count"],
            "success":    a["success_count"],
            "failed":     a["fail_count"],
            "last_used":  a["last_used"],
        } for a in accounts.values()]
    with api_keys_lock:
        req_key = bool(api_key_settings.get("require_api_key", False))
        active_keys = sum(1 for k in api_keys.values() if _decorate_key(k)["valid_now"])
    with custom_bypass_lock:
        active_custom = sum(1 for r in custom_bypasses.values() if r.get("enabled", True))
    maint = get_maintenance_snapshot()
    online = [a for a in accs if a["online"]]
    return {
        "status":           True,
        "developer":        DEVELOPER,
        "maintenance_mode": maint["enabled"],
        "maintenance_msg":  maint["message"] if maint["enabled"] else None,
        "api_online":       (not maint["enabled"]) and (bool(ALEX_BYPASS_API) or len(online) > 0 or active_custom > 0),
        "total_accounts":   len(accs),
        "online_accounts":  len(online),
        "alex_api":         bool(ALEX_BYPASS_API),
        "require_api_key":  req_key,
        "active_api_keys":  active_keys,
        "custom_urls":      active_custom,
        "bots": {
            "dzhq":        bot_settings.get("dzhq", True),
            "nick":        bot_settings.get("nick", True),
            "dzhq_first":  bot_settings.get("dzhq_first", False),
            "nick_first":  bot_settings.get("nick_first", False),
            "random_mode": bot_settings.get("random_mode", False),
            "alex_bot":    bot_settings.get("alex_bot", True),
        },
        "accounts": accs,
    }


@app.route('/status', methods=['GET'])
def public_status():
    return jsonify(_public_status())


HOME_HTML = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Rdx Bypass API — Status</title>
<style>
:root{--bg:#0b0f17;--card:#131a26;--line:#1f2a3a;--txt:#e6edf7;--mut:#8b9bb4;--grn:#22c55e;--red:#ef4444;--amb:#f59e0b;--cyn:#22d3ee}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--txt);font:15px/1.5 system-ui,-apple-system,Segoe UI,Roboto,sans-serif;padding:24px 16px}
.wrap{max-width:820px;margin:0 auto}h1{font-size:1.45rem;margin:0 0 4px}.mut{color:var(--mut);font-size:.85rem}
.mbanner{display:none;background:rgba(245,158,11,.14);border:1px solid rgba(245,158,11,.35);color:#fcd34d;padding:12px 14px;border-radius:12px;margin:14px 0;font-size:.9rem}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:12px;margin:20px 0}
.card{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:14px}
.big{font-size:1.6rem;font-weight:700}.dot{display:inline-block;width:9px;height:9px;border-radius:50%;margin-right:6px}
.on{background:var(--grn);box-shadow:0 0 8px var(--grn)}.off{background:var(--red)}.pau{background:var(--amb)}
.acc{display:flex;justify-content:space-between;align-items:center;gap:10px;padding:12px 14px;border-bottom:1px solid var(--line);flex-wrap:wrap}
.acc:last-child{border-bottom:0}.tag{font-size:.72rem;color:var(--mut);font-family:ui-monospace,monospace}
code{background:#0f1621;border:1px solid var(--line);padding:2px 6px;border-radius:6px;color:var(--cyn)}
</style></head><body><div class="wrap">
<h1>⚡ Rdx Bypass API</h1><div class="mut" id="sub">Loading status…</div>
<div class="mbanner" id="mbanner"></div>
<div class="grid">
 <div class="card"><div class="mut">API</div><div class="big" id="api">—</div></div>
 <div class="card"><div class="mut">Online accounts</div><div class="big" id="on">—</div></div>
 <div class="card"><div class="mut">Custom URLs</div><div class="big" id="cust">—</div></div>
 <div class="card"><div class="mut">Active API keys</div><div class="big" id="keys">—</div></div>
</div>
<div class="card" style="padding:0"><div id="list"></div></div>
<p class="mut" style="margin-top:18px">Usage: <code>/bypass?link=YOUR_LINK</code> · JSON: <code>/status</code> · Panel: <code>/admin</code></p>
</div><script>
const S=s=>document.getElementById(s);
async function load(){
 try{const d=await (await fetch('/status')).json();
  S('sub').textContent='Developer '+d.developer+' · updated '+new Date().toLocaleTimeString();
  const mb=S('mbanner');
  if(d.maintenance_mode){mb.style.display='block';mb.textContent='🛠️ Maintenance Mode ON: '+(d.maintenance_msg||'API under maintenance');}
  else{mb.style.display='none';}
  S('api').innerHTML='<span class="dot '+(d.maintenance_mode?'pau':(d.api_online?'on':'off'))+'"></span>'+(d.maintenance_mode?'Maintenance':(d.api_online?'Online':'Offline'));
  S('on').textContent=d.online_accounts;S('cust').textContent=d.custom_urls||0;
  S('keys').textContent=d.active_api_keys;
  S('list').innerHTML=d.accounts.length?d.accounts.map(a=>{
   const c=a.status==='active'?'on':(a.status==='paused'||a.status==='connecting'?'pau':'off');
   return '<div class="acc"><div><b><span class="dot '+c+'"></span>'+a.name+'</b>'+
    '<div class="tag">'+[a.first_name,a.username].filter(Boolean).join(' · ')+'</div></div>'+
    '<div class="tag">'+a.status.toUpperCase()+' · ✅'+a.success+' ❌'+a.failed+'</div></div>';
  }).join(''):'<div class="acc"><span class="mut">No accounts connected yet.</span></div>';
 }catch(e){S('sub').textContent='Status unavailable';}
}
load();setInterval(load,5000);
</script></body></html>"""


@app.route('/', methods=['GET'])
def home():
    return render_template_string(HOME_HTML)


# ==================== BYPASS ROUTE & CLEAN JSON SCHEMA ====================

def _clean_bypass_response(
    *,
    original,
    bypassed,
    source,
    response_ms,
    account,
    module,
    links=None,
    file_info=None,
    batch=None,
    custom_rule=None,
):
    """Consistent, clean JSON payload for every successful /bypass response."""
    clean_links = {"original": original, "bypassed": bypassed}
    if isinstance(links, dict):
        for k, v in links.items():
            if v is not None and k not in ("original", "bypassed"):
                clean_links[k] = v

    payload = {
        "status":      True,
        "developer":   DEVELOPER,
        "response_ms": f"{int(max(0, response_ms))}ms",
        "source":      source,
        "module":      module,
        "account":     account,
        "url":         bypassed,
        "links":       clean_links,
    }
    if file_info:
        payload["file"] = file_info
    if custom_rule:
        payload["custom_rule"] = {
            "id": custom_rule.get("id"),
            "label": custom_rule.get("label"),
        }
    if batch and len(batch) > 1:
        payload["batch"] = batch
    return payload


def _clean_error_response(message, http_status=400, response_ms=None, **extra):
    payload = {
        "status":    False,
        "developer": DEVELOPER,
        "message":   message,
    }
    if response_ms is not None:
        payload["response_ms"] = f"{int(max(0, response_ms))}ms"
    for k, v in extra.items():
        if v is not None:
            payload[k] = v
    return jsonify(payload), http_status


def _check_maintenance_block():
    maint = get_maintenance_snapshot()
    if maint.get("enabled"):
        return {
            "status": False,
            "developer": DEVELOPER,
            "maintenance_mode": True,
            "message": maint.get("message") or "API is currently under maintenance",
        }, 503
    return None, None


def _run_async_bypass(job_id, link, used_key=None):
    try:
        headers = {"X-Bypass-Job-Id": job_id}
        if used_key:
            headers["X-API-Key"] = used_key
        with app.test_request_context(
            "/bypass",
            method="GET",
            headers=headers,
        ):
            response = bypass(link_override=link, _skip_key_check=True, _key_for_stats=used_key)
            response_obj = app.make_response(response)
            payload = response_obj.get_json(silent=True)
            code = response_obj.status_code

        if isinstance(payload, dict):
            final_status = "success" if payload.get("status") is True else "failed"
        else:
            final_status = "failed"
            payload = {
                "status": False,
                "developer": DEVELOPER,
                "message": "Resolver returned an invalid response",
            }
        _flow_update(
            job_id,
            final_status,
            payload.get("message") or (
                "Bypass successful" if final_status == "success"
                else "Bypass failed"
            ),
            result=payload,
            http_status=code,
        )
    except Exception as exc:
        logging.exception("Async bypass job failed")
        if used_key:
            record_api_key_usage(used_key, False)
        _flow_update(
            job_id,
            "failed",
            f"Bypass flow crashed: {exc}",
            result={
                "status": False,
                "developer": DEVELOPER,
                "message": f"Bypass flow crashed: {exc}",
            },
            http_status=500,
        )


@app.route('/bypass/async', methods=['GET', 'POST'])
def bypass_async():
    m_payload, m_code = _check_maintenance_block()
    if m_payload:
        return jsonify(m_payload), m_code

    ok_key, provided_key, err_payload, err_code, extra_headers = validate_request_api_key(consume_quota=True)
    if not ok_key:
        resp = jsonify(err_payload)
        resp.status_code = err_code
        for hk, hv in extra_headers.items():
            resp.headers[hk] = hv
        return resp

    if request.method == 'GET':
        link = (request.args.get('link') or request.args.get('url') or '').strip()
    else:
        data = request.get_json(silent=True) or {}
        link = (data.get('link') or data.get('url') or '').strip()
    if not link:
        if provided_key:
            record_api_key_usage(provided_key, False)
        return _clean_error_response("Missing 'link' parameter", 400)
    if not link.startswith(("http://", "https://")):
        link = "https://" + link

    job_id = secrets.token_urlsafe(12)
    with _jobs_lock:
        if len(_jobs) >= _MAX_JOBS:
            finished = [
                (key, value.get("updated_at", 0))
                for key, value in _jobs.items()
                if value.get("status") in ("success", "failed")
            ]
            for key, _ in sorted(finished, key=lambda item: item[1])[:100]:
                _jobs.pop(key, None)
        _jobs[job_id] = {
            "status": "queued",
            "message": "Bypass queued",
            "link": link,
            "created_at": time.time(),
            "updated_at": time.time(),
            "flow": [{
                "status": "queued",
                "message": "Bypass queued",
                "at": time.time(),
            }],
        }

    threading.Thread(
        target=_run_async_bypass,
        args=(job_id, link, provided_key),
        daemon=True,
        name=f"bypass-{job_id}",
    ).start()
    return jsonify({
        "status": "processing",
        "developer": DEVELOPER,
        "job_id": job_id,
        "message": "Bypass started; poll /bypass/status/<job_id> for flow updates",
        "status_url": f"/bypass/status/{job_id}",
    }), 202


@app.route('/bypass/status/<job_id>', methods=['GET'])
def bypass_status(job_id):
    with _jobs_lock:
        job = _jobs.get(job_id)
        if not job:
            return jsonify({
                "status": False,
                "developer": DEVELOPER,
                "message": "Unknown or expired job id",
            }), 404
        snapshot = dict(job)
        snapshot["flow"] = list(job["flow"])
    snapshot["developer"] = DEVELOPER
    return jsonify(snapshot)


@app.route('/bypass', methods=['GET', 'POST'])
def bypass(link_override=None, _skip_key_check=False, _key_for_stats=None):
    t0 = time.time()

    if not _skip_key_check:
        m_payload, m_code = _check_maintenance_block()
        if m_payload:
            return jsonify(m_payload), m_code

    if _skip_key_check:
        provided_key = _key_for_stats
    else:
        ok_key, provided_key, err_payload, err_code, extra_headers = validate_request_api_key(consume_quota=True)
        if not ok_key:
            resp = jsonify(err_payload)
            resp.status_code = err_code
            for hk, hv in extra_headers.items():
                resp.headers[hk] = hv
            return resp

    if request.method == 'GET':
        link = (request.args.get('link') or request.args.get('url') or '').strip()
    else:
        d    = request.get_json(silent=True) or {}
        link = (d.get('link') or d.get('url') or '').strip()
    if link_override is not None:
        link = link_override.strip()

    if not link:
        if provided_key:
            record_api_key_usage(provided_key, False)
        return _clean_error_response("Missing 'link' parameter", 400)
    if not link.startswith(('http://', 'https://')):
        link = 'https://' + link

    job_id = request.headers.get("X-Bypass-Job-Id")
    _flow_update(job_id, "processing", "Link received; starting bypass flow", link=link)
    _trace("REQUEST", f"start {link}")

    # ── 1) Custom URL Override check ──────────────────────────────────
    custom_rule = match_custom_bypass(link)
    if custom_rule:
        dst_url = custom_rule["bypassed_url"]
        ms = (time.time() - t0) * 1000
        if provided_key:
            record_api_key_usage(provided_key, True)
        _flow_update(job_id, "success", "Bypassed using custom URL rule", source="custom_url", url=dst_url)
        return jsonify(_clean_bypass_response(
            original=link,
            bypassed=dst_url,
            source="custom_url",
            response_ms=ms,
            account="admin_custom",
            module="custom_url_override",
            custom_rule=custom_rule,
        ))

    # ── 2) Alex API + Alex Bot race for URLKing / MonteOlympus ────────
    if _should_use_alex(link):
        _flow_update(job_id, "processing", "Checking Alex resolver")
        alex_winner, alex_error = alex_race(link)
        if alex_winner:
            result_url = alex_winner["url"]
            extra = alex_winner.get("extra", {})
            ms = (time.time() - t0) * 1000
            if provided_key:
                record_api_key_usage(provided_key, True)
            _flow_update(job_id, "success", "Bypass successful", source=alex_winner["source"], url=result_url)
            return jsonify(_clean_bypass_response(
                original=link,
                bypassed=result_url,
                source=alex_winner["source"],
                response_ms=ms,
                account=extra.get("account", "alex_api"),
                module=extra.get("module", "alex_bot"),
            ))
        if alex_error:
            _flow_update(job_id, "processing", f"Alex resolver did not complete: {alex_error}; trying Telegram")

    # ── 3) Account selection ──────────────────────────────────────────
    acc_id, acc_state = get_next_active()
    if not acc_state:
        if provided_key:
            record_api_key_usage(provided_key, False)
        _flow_update(job_id, "failed", "No active Telegram account is available")
        return _clean_error_response(
            "No active Telegram accounts. Add via /admin.",
            503,
            response_ms=(time.time() - t0) * 1000,
        )

    req_id = secrets.token_hex(8)
    loop   = acc_state.get("loop")

    use_dzhq = bot_settings.get("dzhq", True)
    use_nick = bot_settings.get("nick", True)

    primary = None
    if use_dzhq and use_nick:
        if bot_settings.get("random_mode", False):
            primary = _random_pick_bot()
        elif bot_settings.get("dzhq_first", False):
            primary = "dzhq"
        elif bot_settings.get("nick_first", False):
            primary = "nick"
    seq_mode   = primary is not None
    dzhq_first = primary == "dzhq"
    nick_first = primary == "nick"

    if not use_dzhq and not use_nick:
        if provided_key:
            record_api_key_usage(provided_key, False)
        _flow_update(job_id, "failed", "All bypass bots are disabled")
        return _clean_error_response(
            "All bots are disabled — enable at least one in /admin",
            503,
            response_ms=(time.time() - t0) * 1000,
        )

    req_entry = {
        "link":         link,
        "ts":           t0,
        "done":         False,
        "dzhq_event":   threading.Event(),
        "dzhq_result":  None,
        "dzhq_sent_id": None,
        "last_dzhq_ts": None,
        "nick_event":   threading.Event(),
        "nick_result":  None,
        "last_nick_ts": None,
    }
    with accounts_lock:
        accounts[acc_id]["pending"][req_id] = req_entry
        if use_nick and primary != "dzhq":
            nick_lock = accounts[acc_id].get("nick_dm_lock")
            if nick_lock:
                with nick_lock:
                    accounts[acc_id]["nick_dm_queue"].append(req_id)

    TIMEOUT = BYPASS_IDLE_TIMEOUT_SEC

    async def _send_nick(tg):
        try:
            await tg.send_message(NICK_BOT, link)
            req_entry["last_nick_ts"] = time.time()
            _trace("NICK", f"sent {link}")
        except Exception as e:
            req_entry['nick_fail'] = f"Nick DM send error: {e}"
            with accounts_lock:
                nlk = accounts[acc_id].get("nick_dm_lock")
                if nlk:
                    with nlk:
                        q = accounts[acc_id].get("nick_dm_queue", [])
                        if req_id in q:
                            q.remove(req_id)

    async def _send_dzhq(tg):
        try:
            s1 = await tg.send_message(DZHQ_GROUP, f"/b {link}")
            req_entry['dzhq_sent_id'] = s1.id
            req_entry["last_dzhq_ts"] = time.time()
            _trace("DZHQ", f"sent /b for {link}, message_id={s1.id}")
        except Exception as e:
            req_entry['dzhq_fail'] = f"DZHQ send error: {e}"

    if seq_mode:
        _flow_update(job_id, "processing", f"Sent link to {primary.upper()}; waiting for its reply")
        async def _send_primary():
            if primary == "dzhq":
                await _send_dzhq(acc_state["client"])
            else:
                await _send_nick(acc_state["client"])
        try:
            asyncio.run_coroutine_threadsafe(_send_primary(), loop).result(timeout=12)
        except Exception as e:
            with accounts_lock:
                accounts[acc_id]["pending"].pop(req_id, None)
            if provided_key:
                record_api_key_usage(provided_key, False)
            return _clean_error_response(
                f"Failed to send to {primary}: {e}",
                500,
                response_ms=(time.time() - t0) * 1000,
            )
    else:
        _flow_update(job_id, "processing", "Sent link to enabled bypass bots; waiting for the first reply")
        async def _send_all():
            tg = acc_state["client"]
            sends = []
            if use_dzhq:
                sends.append(_send_dzhq(tg))
            if use_nick:
                sends.append(_send_nick(tg))
            if sends:
                await asyncio.gather(*sends)
        try:
            asyncio.run_coroutine_threadsafe(_send_all(), loop).result(timeout=12)
        except Exception as e:
            with accounts_lock:
                accounts[acc_id]["pending"].pop(req_id, None)
            if provided_key:
                record_api_key_usage(provided_key, False)
            return _clean_error_response(
                f"Failed to send: {e}",
                500,
                response_ms=(time.time() - t0) * 1000,
            )

    active_bots = sum([use_dzhq, use_nick])
    race_event  = threading.Event()
    race_winner = {}
    race_lock   = threading.Lock()
    done_count  = [0]
    done_lock   = threading.Lock()
    watcher_goal = 1 if seq_mode else active_bots

    def _declare_winner(source, data):
        with race_lock:
            if race_event.is_set():
                return False
            race_winner['source'] = source
            race_winner['data']   = data
            req_entry['race_done'] = True
            race_event.set()
            return True

    def _watcher_done():
        with done_lock:
            done_count[0] += 1
            if done_count[0] >= watcher_goal:
                race_event.set()

    request_budget = (
        TIMEOUT * (2 if seq_mode else 1)
        if TIMEOUT > 0
        else MAX_BYPASS_TIMEOUT_SEC
    )
    request_budget = min(MAX_BYPASS_TIMEOUT_SEC, max(1.0, request_budget))
    request_deadline = time.monotonic() + request_budget

    def _remaining(last_seen):
        hard_remaining = request_deadline - time.monotonic()
        if TIMEOUT <= 0:
            return hard_remaining
        idle_remaining = last_seen + TIMEOUT - time.time()
        return min(idle_remaining, hard_remaining)

    def _watch_dzhq():
        ev = req_entry['dzhq_event']
        while not race_event.is_set():
            last_seen = req_entry.get("last_dzhq_ts") or t0
            remaining = _remaining(last_seen)
            if remaining is not None and remaining <= 0:
                break
            if ev.wait(timeout=0.3 if remaining is None else min(0.3, remaining)):
                res = req_entry.get('dzhq_result')
                if res and res[0].get('status') == 'ok':
                    _declare_winner("dzhq", res)
                break

        if dzhq_first and not race_event.is_set():
            with accounts_lock:
                nlk = accounts[acc_id].get("nick_dm_lock")
                if nlk:
                    with nlk:
                        accounts[acc_id]["nick_dm_queue"].append(req_id)
            async def _fallback_nick():
                await _send_nick(acc_state["client"])
            try:
                asyncio.run_coroutine_threadsafe(_fallback_nick(), loop).result(timeout=10)
            except Exception:
                pass
            nick_ev = req_entry['nick_event']
            while not race_event.is_set():
                last_seen = req_entry.get("last_nick_ts") or time.time()
                rem = _remaining(last_seen)
                if rem is not None and rem <= 0:
                    break
                if nick_ev.wait(timeout=0.3 if rem is None else min(0.3, rem)):
                    r = req_entry.get('nick_result')
                    if r and r.get('status') == 'ok':
                        _declare_winner("nick", r)
                    break

        _watcher_done()

    def _watch_nick():
        ev = req_entry['nick_event']
        while not race_event.is_set():
            last_seen = req_entry.get("last_nick_ts") or t0
            remaining = _remaining(last_seen)
            if remaining is not None and remaining <= 0:
                break
            if ev.wait(timeout=0.3 if remaining is None else min(0.3, remaining)):
                r = req_entry.get('nick_result')
                if r and r.get('status') == 'ok':
                    _declare_winner("nick", r)
                break

        if nick_first and not race_event.is_set():
            async def _fallback_dzhq():
                await _send_dzhq(acc_state["client"])
            try:
                asyncio.run_coroutine_threadsafe(_fallback_dzhq(), loop).result(timeout=10)
            except Exception:
                pass
            dz_ev = req_entry['dzhq_event']
            while not race_event.is_set():
                last_seen = req_entry.get("last_dzhq_ts") or time.time()
                rem = _remaining(last_seen)
                if rem is not None and rem <= 0:
                    break
                if dz_ev.wait(timeout=0.3 if rem is None else min(0.3, rem)):
                    res = req_entry.get('dzhq_result')
                    if res and res[0].get('status') == 'ok':
                        _declare_winner("dzhq", res)
                    break

        _watcher_done()

    threads = []
    if (use_dzhq and not seq_mode) or dzhq_first:
        t1 = threading.Thread(target=_watch_dzhq, daemon=True)
        t1.start(); threads.append(t1)
    if (use_nick and not seq_mode) or nick_first:
        t3 = threading.Thread(target=_watch_nick, daemon=True)
        t3.start(); threads.append(t3)
    race_event.wait(timeout=max(0.0, request_deadline - time.monotonic()))

    async def _cleanup():
        tg = acc_state["client"]
        mid = req_entry.get('dzhq_sent_id')
        if mid:
            try:
                await tg.delete_messages(DZHQ_GROUP, [mid])
            except Exception:
                pass
    try:
        asyncio.run_coroutine_threadsafe(_cleanup(), loop)
    except Exception:
        pass

    with accounts_lock:
        accounts[acc_id]["pending"].pop(req_id, None)
        nlk = accounts[acc_id].get("nick_dm_lock")
        if nlk:
            with nlk:
                q = accounts[acc_id].get("nick_dm_queue", [])
                if req_id in q:
                    q.remove(req_id)

    ms  = (time.time() - t0) * 1000
    won = race_winner.get('source') is not None

    with accounts_lock:
        if acc_id in accounts:
            accounts[acc_id]['bypass_count'] += 1
            accounts[acc_id]['last_used'] = datetime.now(timezone.utc).isoformat()
            if won:
                accounts[acc_id]['success_count'] += 1
            else:
                accounts[acc_id]['fail_count'] += 1

    if provided_key:
        record_api_key_usage(provided_key, won)

    if not won:
        _flow_update(job_id, "failed", "All bypass bots failed or timed out", response_ms=f"{int(ms)}ms")
        return _clean_error_response(
            "All bots failed to bypass",
            422,
            response_ms=ms,
            bots={
                "dzhq": req_entry.get('dzhq_fail', 'no response'),
                "nick": req_entry.get('nick_fail', 'no response'),
            },
        )

    source = race_winner['source']
    data   = race_winner['data']
    acct   = acc_state.get("name", "unknown")
    _flow_update(job_id, "success", "Bypass successful", source=source)

    if source == "nick":
        byp = data.get("bypassed")
        if isinstance(byp, list):
            primary_url = byp[0] if byp else ""
        else:
            primary_url = byp or ""
        if not primary_url:
            return _clean_error_response("Nick bot returned empty link", 422, response_ms=ms)
        extra_links = {}
        if isinstance(byp, list) and len(byp) > 1:
            extra_links["all_bypassed"] = byp
        return jsonify(_clean_bypass_response(
            original=data.get("original") or link,
            bypassed=primary_url,
            source="nick",
            response_ms=ms,
            account=acct,
            module="nick_bot",
            links=extra_links,
        ))

    r = data[0]
    byp_field = r.get("bypassed")
    if isinstance(byp_field, list):
        primary_url = byp_field[0] if byp_field else ""
    else:
        primary_url = byp_field or ""

    extra_links = {}
    if r.get('instant_dl'):
        extra_links["instant_dl"] = r['instant_dl']
        if not primary_url and isinstance(r['instant_dl'], str):
            primary_url = r['instant_dl']
        elif not primary_url and isinstance(r['instant_dl'], list) and r['instant_dl']:
            primary_url = r['instant_dl'][0]
    if r.get('telegram'):
        extra_links["telegram"] = r['telegram']
        if not primary_url and isinstance(r['telegram'], str):
            primary_url = r['telegram']
        elif not primary_url and isinstance(r['telegram'], list) and r['telegram']:
            primary_url = r['telegram'][0]
    if r.get('direct'):
        extra_links["direct"] = r['direct']
        if not primary_url and isinstance(r['direct'], str):
            primary_url = r['direct']
        elif not primary_url and isinstance(r['direct'], list) and r['direct']:
            primary_url = r['direct'][0]
    if isinstance(byp_field, list) and len(byp_field) > 1:
        extra_links["all_bypassed"] = byp_field

    if not primary_url:
        return _clean_error_response("DZHQ bot returned no usable URL", 422, response_ms=ms)

    file_info = None
    if r.get('file_name') or r.get('file_size'):
        file_info = {}
        if r.get('file_name'):
            file_info["name"] = r['file_name']
        if r.get('file_size'):
            file_info["size"] = r['file_size']

    return jsonify(_clean_bypass_response(
        original=r.get("original") or link,
        bypassed=primary_url,
        source="dzhq",
        response_ms=ms,
        account=acct,
        module="dzhq_bot",
        links=extra_links,
        file_info=file_info,
        batch=data,
    ))


# ==================== FLASK SERVER ====================
def run_flask():
    app.run(host='0.0.0.0', port=PORT, debug=False, use_reloader=False, threaded=True)


# ==================== STARTUP ====================
if __name__ == '__main__':
    try:
        load_maintenance_from_file()
    except Exception as e:
        print(f"⚠️ Could not load maintenance state: {e}")

    try:
        load_custom_bypasses_from_file()
    except Exception as e:
        print(f"⚠️ Could not load custom bypasses: {e}")

    try:
        load_api_keys_from_file()
    except Exception as e:
        print(f"⚠️ Could not load saved API keys: {e}")

    try:
        load_accounts_from_file()
    except Exception as e:
        print(f"⚠️ Could not load saved accounts: {e}")

    if accounts:
        print(f"ℹ️ Saved accounts loaded: {len(accounts)}")
    else:
        print("ℹ️ No Telegram accounts configured. API/Admin Panel remain available; add one via /admin.")

    threading.Thread(target=run_flask, daemon=True).start()

    maint_now = get_maintenance_snapshot()
    print(f"""
{'='*58}
  ✅ RDX BYPASS API STARTED
  ⚡ Bypass:   http://localhost:{PORT}/bypass?link=URL
  📊 Admin:    http://localhost:{PORT}/admin
  🔑 Password: {ADMIN_PASSWORD}
  🛠️ Maint:    {'⚠️ ON' if maint_now.get('enabled') else '✅ OFF'}
  🔗 Custom:   {len(custom_bypasses)} rule(s)
  🤖 Bots:     DZHQ Group + Nick DM (2-way race)
  🅰️ Alex Bot: {'✅ ON — races Alex API' if bot_settings.get('alex_bot') else '❌ OFF'} ({ALEX_BOT})
  🔗 Alex API:  {'✅ Primary resolver enabled' if ALEX_BYPASS_API else '⚠️  Not configured'}
  💾 Accounts: {len(accounts)} total
{'='*58}
""")

    try:
        while True:
            time.sleep(60)
    except KeyboardInterrupt:
        print("\n🛑 Shutting down...")
