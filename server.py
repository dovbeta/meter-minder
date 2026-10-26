"""Meter Minder web server: polls Tuya/Deye into SQLite, serves the pages and API.

Run: .venv\\Scripts\\python.exe server.py   (or the container, see Dockerfile)
Every page and API call needs a login (users: python auth.py add-user <login> --role admin).
"""
import json
import os
import sys
import threading
import time
import traceback
from datetime import datetime, timedelta
from http.cookies import SimpleCookie
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import analytics
import dah
from auth import Auth
import deye
import ha_source
import lighting
from store import Store, day_start, month_start
from tuya_meters import LOG_CODE, fetch_meters, log_increments, make_cloud, report_logs

HOST = os.getenv("HOST", "127.0.0.1")
PORT = int(os.getenv("PORT", "8765"))
# behind HTTPS (Caddy) the session cookie must be Secure
COOKIE_SECURE = os.getenv("AUTH_COOKIE_SECURE", "0") == "1"
COOKIE = "mm_session"
PUBLIC_PATHS = {"/health", "/login", "/login.html", "/app.css", "/favicon.svg", "/api/login"}
# Tuya IoT Core quota is limited: ~8 calls per poll + ~32 per relay-log sync. Defaults give
# ~450 calls/day (24 polls + 8 log syncs).
POLL_SECONDS = int(os.getenv("POLL_SECONDS", "3600"))
# Relay add_ele logs cost one Tuya call per relay, so they are synced less often than the
# status poll; Tuya keeps them ~7 days, so nothing is lost — "today" for relays just lags.
RELAY_LOG_SYNC_SECONDS = int(os.getenv("RELAY_LOG_SYNC_SECONDS", "10800"))
DAH_RETRY_SECONDS = 300  # poll interval inside the DAH auto-submission window
# Where Tuya device data comes from: "cloud" (Tuya IoT Core API, quota-limited) or "ha"
# (Home Assistant's Tuya integration, no quota; see ha_source.py). Deye stays on POLL_SECONDS.
TUYA_SOURCE = os.getenv("TUYA_SOURCE", "cloud")
HA_POLL_SECONDS = int(os.getenv("HA_POLL_SECONDS", "300"))
TUYA_INTERVAL = HA_POLL_SECONDS if TUYA_SOURCE == "ha" else POLL_SECONDS
# A relay seen in HA for the first time: its running total covers the time since HA started;
# count it only if no other source delivered this relay's energy recently.
HA_FIRST_COUNT_AFTER_S = 6 * 3600
LOG_MAX_BACK_S = 7 * 86400  # Tuya keeps report logs ~7 days
# Automatic DAH submission on the last day of the month, at the first poll after this time.
DAH_AUTO_SUBMIT = os.getenv("DAH_AUTO_SUBMIT", "1") == "1"
DAH_AUTO_AFTER = os.getenv("DAH_AUTO_AFTER", "23:40")
ROOT = Path(__file__).parent
WEB = ROOT / "web"
PAGES = {"inverters", "komory", "pidvaly"}
# Керування освітленням паркінгу (lighting.py) для порталу паркінга: сервісний ключ (Bearer) діє ЛИШЕ на
# /api/lighting/*; без ключа (або коротшого за 24 символи) цей доступ вимкнений, лишається сесія адміністратора.
LIGHTING_API_KEY = os.getenv("LIGHTING_API_KEY", "")
LIGHTING_WATCH_SECONDS = int(os.getenv("LIGHTING_WATCH_SECONDS", "20"))

store = Store(max_gap_s=int(TUYA_INTERVAL * 1.5))
auth = Auth(store)
lights = None
if TUYA_SOURCE == "ha" and os.getenv("HA_TOKEN"):
    try:
        lights = lighting.Lighting(store, sample_s=TUYA_INTERVAL)
    except Exception:  # noqa: BLE001 — без освітлення решта сервера працює
        traceback.print_exc()
_state = {"data": None, "error": None, "inverters": None, "deye_error": None}
_deye_hist = {"at": 0, "data": {}}
DEYE_HISTORY_TTL = 3600


def collector():
    cloud = None
    last_log_sync = last_deye = 0.0
    while True:
        started = time.time()
        try:
            if TUYA_SOURCE == "ha":
                poll_ha()
            else:
                if cloud is None:  # network may not be up yet right after logon
                    cloud = make_cloud()
                data = fetch_meters(cloud)
                store.save(data)
                _state.update(data=data, error=None)
                # always fresh right before the DAH auto-submission, which uses relay energy
                win_start, win_end = dah_auto_window()
                if (started - last_log_sync >= RELAY_LOG_SYNC_SECONDS - 60
                        or win_start <= datetime.now() < win_end):
                    sync_relay_logs(cloud, data)
                    last_log_sync = started
            auto_submit_dah()
        except Exception as e:  # keep polling; show the error on the page
            traceback.print_exc()
            _state["error"] = str(e)
        if started - last_deye >= POLL_SECONDS - 60:
            poll_inverters()
            last_deye = started
        time.sleep(next_sleep(started))


def lighting_watcher():
    """Періодично читає стан реле освітлення: ловить ручні зміни й тримає «останній відомий стан» актуальним."""
    while True:
        try:
            lights.watch_tick()
        except Exception as e:  # noqa: BLE001
            print(time.strftime("%Y-%m-%d %H:%M:%S"), f"lighting watch: {e}", flush=True)
        time.sleep(LIGHTING_WATCH_SECONDS)


def poll_ha():
    """One snapshot of the Tuya devices through Home Assistant, plus relay energy."""
    known = {r["id"]: r for r in store.query("SELECT id, category, type, product, model FROM devices")}
    data = ha_source.fetch_meters(known)
    if not data["meters"]:
        raise RuntimeError("Home Assistant: no Tuya devices")
    store.save(data)
    _state.update(data=data, error=None)
    ts = data["fetched_at"]
    for m in data["meters"]:
        total = m.get("ha_energy_total")
        # counters use their own cumulative value. Relays count energy from HA's add_ele total
        # once they are log-based, and so do relays that are new (no energy stored yet), which
        # makes a newly added relay work with no manual step. Relays that were already
        # power-integrated and never reported add_ele (Brody XATA, K200 Emeter) stay as they are.
        if total is None or m["energy_kwh"] is not None:
            continue
        if not store.is_log_device(m["id"]) and store.has_energy_history(m["id"]):
            continue
        last = store.log_cursor(m["id"]) or 0
        store.add_ha_energy(m["id"], total, ts, count_first=ts - last > HA_FIRST_COUNT_AFTER_S)


def next_sleep(started, now=None):
    """Seconds until the next poll: every POLL_SECONDS, but the 20-minute DAH auto-submission
    window must not fall between two polls — wake at its start and poll often inside it."""
    now = now or time.time()
    nxt = started + TUYA_INTERVAL
    if DAH_AUTO_SUBMIT:
        ws, we = (d.timestamp() for d in dah_auto_window(datetime.fromtimestamp(now)))
        if now < ws < nxt:
            nxt = ws + 5
        elif ws <= now < we:
            nxt = min(nxt, now + DAH_RETRY_SECONDS)
    return max(5, nxt - now)


def sync_relay_logs(cloud, data):
    """Import new add_ele reports of relays without own counter (exact device-reported kWh).
    A relay switches from power integration to logs once its logs show up at all."""
    now = int(time.time())
    for m in data["meters"]:
        if not m.get("energy_from_logs"):
            continue
        start = max(store.log_cursor(m["id"]) or now - RELAY_LOG_SYNC_SECONDS, now - LOG_MAX_BACK_S)
        try:
            logs = report_logs(cloud, m["id"], LOG_CODE, start * 1000 + 1, now * 1000)
        except Exception as e:  # cursor stays put; next poll retries the same window
            print(f"logs {m['name']}: {e}")
            continue
        incs, _ = log_increments(logs, LOG_CODE, m["energy_scale"])
        if logs or store.log_cursor(m["id"]):
            store.add_log_energy(m["id"], incs, now)
        time.sleep(1)  # Tuya rejects too frequent log queries


def poll_inverters():
    try:
        inv = deye.snapshot()
        store.save_inverters(int(time.time()), inv)
        _state.update(inverters={"fetched_at": int(time.time()), "list": inv}, deye_error=None)
    except Exception as e:
        traceback.print_exc()
        _state["deye_error"] = str(e)


def deye_history(stations):
    """Monthly (this + last year) and daily (this month) energy per station, cached for an hour."""
    if time.time() - _deye_hist["at"] < DEYE_HISTORY_TTL and set(_deye_hist["data"]) >= set(stations):
        return _deye_hist["data"]
    today = datetime.now().date()
    out = {}
    for sid in stations:
        m = {**deye.months(sid, today.year - 1), **deye.months(sid, today.year)}
        d = deye.days(sid, today.replace(day=1), today) if today.day > 1 else {}
        out[sid] = {"months": dict(sorted(m.items())[-12:]), "days": d}
        time.sleep(0.5)
    _deye_hist.update(at=time.time(), data=out)
    return out


def inverters_payload():
    inv = _state["inverters"]
    if inv is None:
        if _state["deye_error"]:
            raise RuntimeError(_state["deye_error"])
        raise NotReady("Збираю перші дані з Deye…")
    try:
        hist = deye_history(sorted({i["station_id"] for i in inv["list"]}))
        hist_error = None
    except Exception as e:
        hist, hist_error = _deye_hist["data"], str(e)
    return {**inv, "history": hist, "error": _state["deye_error"] or hist_error}


def dah_auto_window(now=None):
    """(start, end) of this month's auto-submission window: last day, DAH_AUTO_AFTER..midnight."""
    now = now or datetime.now()
    next_month = (now.replace(day=28) + timedelta(days=4)).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    h, m = map(int, DAH_AUTO_AFTER.split(":"))
    return (next_month - timedelta(days=1)).replace(hour=h, minute=m), next_month


def auto_submit_dah():
    """Submit all problem-free readings once in the window; failed ones are retried on later polls
    inside the window. Missed windows (PC off) are not caught up: after midnight DAH would book
    the reading into the next period."""
    start, end = dah_auto_window()
    if not DAH_AUTO_SUBMIT or not (start <= datetime.now() < end):
        return
    sent = store.last_dah_submissions()
    todo = {r["counter_id"] for r in dah.plan(store, current_devices())["rows"]
            if not r["problems"] and r["value"] is not None
            and not (sent.get(r["counter_id"], {}).get("ok") and sent[r["counter_id"]]["ts"] >= start.timestamp())}
    if todo:
        print(time.strftime("%Y-%m-%d %H:%M:%S"), f"DAH auto-submit: {len(todo)} counters")
        submit_to_dah(todo)


class NotReady(RuntimeError):
    """First poll after start hasn't finished yet."""


def auth_session_age():
    from auth import SESSION_DAYS
    return SESSION_DAYS * 86400


def current_devices():
    if _state["data"] is None:
        raise NotReady("Збираю перші дані з Tuya…")
    return [{"id": m["id"], "name": m["name"]} for m in _state["data"]["meters"]]


def submit_to_dah(counter_ids):
    """Send the planned readings of the selected counters; rows with problems are skipped."""
    results = []
    for r in dah.plan(store, current_devices())["rows"]:
        if r["counter_id"] not in counter_ids:
            continue
        if r["problems"] or r["value"] is None:
            results.append({"counter": r["counter"], "ok": False, "message": "; ".join(r["problems"]) or "немає значення"})
            continue
        try:
            resp = dah.submit(r["counter_id"], r["value"])
            ok, msg = True, json.dumps(resp, ensure_ascii=False) if resp else "OK"
        except Exception as e:
            ok, msg = False, str(e)
        store.log_dah_submission(r["counter_id"], r["counter"], r["device_id"], r["value"], ok, msg)
        print(time.strftime("%Y-%m-%d %H:%M:%S"), f"DAH {r['counter']} = {r['value']}: {msg}")
        results.append({"counter": r["counter"], "value": r["value"], "ok": ok, "message": msg})
    return {"results": results}


def meters_payload():
    data = _state["data"]
    if data is None:
        if _state["error"]:
            raise RuntimeError(_state["error"])
        raise NotReady("Збираю перші дані з Tuya…")
    today, month = store.energy_since(day_start()), store.energy_since(month_start())
    meters = []
    for m in data["meters"]:
        m = dict(m)
        m["today_kwh"], m["energy_source"] = today.get(m["id"], (None, None))
        m["month_kwh"], src = month.get(m["id"], (None, None))
        m["energy_source"] = m["energy_source"] or src
        meters.append(m)
    return {**data, "meters": meters, "poll_seconds": POLL_SECONDS,
            "error": _state["error"], "db": store.stats()}


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *a, **kw):
        super().__init__(*a, directory=str(WEB), **kw)

    def _json(self, obj, code=200, cookie=None):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        if cookie is not None:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()
        self.wfile.write(body)

    def _token(self):
        c = SimpleCookie(self.headers.get("Cookie", ""))
        return c[COOKIE].value if COOKIE in c else None

    def _cookie(self, token, max_age):
        return (f"{COOKIE}={token}; Path=/; Max-Age={max_age}; HttpOnly; SameSite=Strict"
                + ("; Secure" if COOKIE_SECURE else ""))

    def _client(self):
        return self.headers.get("X-Forwarded-For", self.client_address[0]).split(",")[0].strip()

    def _service_user(self, path):
        """Портал паркінга: сервісний ключ, чинний лише для /api/lighting/*."""
        if not path.startswith("/api/lighting/"):
            return None
        actor = lighting.service_actor(self.headers.get("Authorization"), self.headers.get("X-Actor"), LIGHTING_API_KEY)
        return {"login": actor, "role": "lighting"} if actor else None

    def _lighting(self, method, path, q, body, user):
        """(відповідь, код) для /api/lighting/*. Перегляд — будь-який вхід; керування — лише admin і сервісний ключ."""
        if lights is None:
            return {"enabled": False, "error": "Керування освітленням не налаштоване на сервері"}, 200 if path == "/api/lighting/state" else 503
        control = user["role"] in ("admin", "lighting")
        try:
            if method == "GET" and path == "/api/lighting/state":
                return lights.state(), 200
            if method == "GET" and path == "/api/lighting/log":
                return store.lighting_log(min(int(q.get("limit", ["20"])[0]), 100)), 200
            if method == "POST" and path.split("/")[-1] in ("switch", "scene", "restore"):
                if not control:
                    return {"error": "Керувати освітленням може лише адміністратор"}, 403
                actor, what = user["login"], path.split("/")[-1]
                print(time.strftime("%Y-%m-%d %H:%M:%S"), f"lighting {what} by {actor}: {body}", flush=True)
                if what == "switch":
                    return {"job": lights.switch(body.get("node"), body.get("on"), actor)}, 202
                if what == "scene":
                    return {"job": lights.apply_scene(body.get("scene"), actor)}, 202
                return {"job": lights.restore(actor)}, 202
        except lighting.LightingError as e:
            return {"error": str(e)}, e.code
        except Exception as e:  # noqa: BLE001 — HA недоступний тощо
            traceback.print_exc()
            return {"error": f"Home Assistant: {e}"}, 502
        return {"error": "not found"}, 404

    def do_POST(self):
        # JSON-only: browsers can't send it cross-site without a CORS preflight we never allow.
        if self.headers.get("Content-Type") != "application/json":
            return self._json({"error": "expected application/json"}, 415)
        try:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        except ValueError:
            return self._json({"error": "bad json"}, 400)
        if self.path == "/api/login":
            token = auth.login(str(body.get("login", "")).strip(), str(body.get("password", "")))
            if not token:
                print(time.strftime("%Y-%m-%d %H:%M:%S"), f"login failed: {body.get('login')!r} from {self._client()}")
                time.sleep(1)  # slows down password guessing
                return self._json({"error": "Невірний логін або пароль"}, 401)
            return self._json({"ok": True}, cookie=self._cookie(token, auth_session_age()))
        user = auth.user(self._token()) or self._service_user(self.path)
        if not user:
            return self._json({"error": "Потрібен вхід"}, 401)
        if self.path.startswith("/api/lighting/"):
            obj, code = self._lighting("POST", self.path, {}, body if isinstance(body, dict) else {}, user)
            return self._json(obj, code)
        if self.path == "/api/logout":
            auth.logout(self._token())
            return self._json({"ok": True}, cookie=self._cookie("", 0))
        if self.path == "/api/dah/submit":
            if user["role"] != "admin":
                return self._json({"error": "Подавати показники може лише адміністратор"}, 403)
            try:
                print(time.strftime("%Y-%m-%d %H:%M:%S"), f"DAH submit by {user['login']}")
                return self._json(submit_to_dah(set(body.get("counter_ids") or [])))
            except Exception as e:
                return self._json({"error": str(e)}, 502)
        return self._json({"error": "not found"}, 404)

    def do_GET(self):
        url = urlparse(self.path)
        q = parse_qs(url.query)
        if url.path == "/health":
            return self._json({"ok": True, "tuya": _state["data"] is not None and not _state["error"],
                               "deye": _state["inverters"] is not None and not _state["deye_error"],
                               "lighting": lights is not None})
        user = None if url.path in PUBLIC_PATHS else (auth.user(self._token()) or self._service_user(url.path))
        if url.path not in PUBLIC_PATHS and not user:
            if url.path.startswith("/api/"):
                return self._json({"error": "Потрібен вхід"}, 401)
            self.send_response(302)
            self.send_header("Location", "/login?next=" + url.path)
            self.end_headers()
            return
        if url.path == "/login":
            self.path = "/login.html"
        try:
            if url.path.startswith("/api/lighting/"):
                obj, code = self._lighting("GET", url.path, q, {}, user)
                return self._json(obj, code)
            if url.path == "/api/me":
                return self._json(user)
            if url.path == "/api/meters":
                return self._json(meters_payload())
            if url.path == "/api/history":
                hours = min(int(q.get("hours", ["24"])[0]), 24 * 31)
                return self._json(store.history(q["id"][0], hours))
            if url.path == "/api/inverters":
                return self._json(inverters_payload())
            if url.path == "/api/inverter-history":
                return self._json(store.inverter_history(q["sn"][0], min(int(q.get("hours", ["24"])[0]), 24 * 31)))
            if url.path == "/api/group":
                exclude = [x for x in q.get("exclude", [""])[0].split(",") if x]
                rules = [x for x in q.get("rules", [""])[0].split(",") if x] or analytics.ALL_RULES
                return self._json(analytics.group_report(store, q.get("prefix", ["Pidval"])[0], exclude, rules))
            if url.path == "/api/dah/plan":
                start, _ = dah_auto_window()
                return self._json({**dah.plan(store, current_devices()),
                                   "auto": {"enabled": DAH_AUTO_SUBMIT, "next": int(start.timestamp())}})
            if url.path == "/api/daily":
                month = q.get("month", [time.strftime("%Y-%m")])[0]
                return self._json(store.daily(month, q.get("id", [None])[0]))
        except NotReady as e:  # first poll still running: not an error, the page retries soon
            return self._json({"error": str(e), "loading": True}, 503)
        except Exception as e:
            return self._json({"error": str(e)}, 502)
        if url.path.strip("/") in PAGES:  # pretty URLs: /komory -> komory.html
            self.path = "/" + url.path.strip("/") + ".html"
        return super().do_GET()

    def log_message(self, fmt, *args):
        pass


if __name__ == "__main__":
    if sys.stdout is None:  # pythonw: no console
        sys.stdout = sys.stderr = open(ROOT / "server.log", "a", encoding="utf-8", buffering=1)
    threading.Thread(target=collector, daemon=True).start()
    if lights:
        threading.Thread(target=lighting_watcher, daemon=True).start()
    print(time.strftime("%Y-%m-%d %H:%M:%S %Z"), f"Meter Minder: http://{HOST}:{PORT}  "
          f"(Tuya via {TUYA_SOURCE} every {TUYA_INTERVAL}s, Deye every {POLL_SECONDS}s)", flush=True)
    ThreadingHTTPServer((HOST, PORT), Handler).serve_forever()
