"""Tuya device data via Home Assistant (official Tuya / Smart Life integration).

Quota-free alternative to Tuya Cloud (TUYA_SOURCE=ha). Produces the same meter dicts as
tuya_meters.fetch_meters, so storage, pages and DAH work unchanged.

- Device and entity registries come over the HA WebSocket API (cached), current values from
  REST /api/states. Both work with a non-admin HA user's long-lived token.
- HA's Tuya integration accumulates add_ele reports (deltas) into a "total energy" sensor,
  but that running total starts from 0 again whenever HA restarts; Store.add_ha_energy() turns
  successive totals into kWh increments and treats a drop as such a restart.
- entity_state() / call_service() read and switch single entities (used by lighting.py).
"""
import json
import os
import time
import urllib.error
import urllib.request

from websocket import create_connection

from tuya_meters import COUNTER_CODES, LOG_CODE, TYPE_LABELS

HA_URL = os.getenv("HA_URL", "http://127.0.0.1:8123").rstrip("/")
REGISTRY_TTL = 3600
_registry = {"at": 0.0, "devices": {}}  # tuya_id -> {"name", "model", "entities": {dpcode: entity_id}}

_POWER = {"w": 1, "kw": 1000}
_CURRENT = {"a": 1, "ma": 0.001}
_ENERGY = {"kwh": 1, "wh": 0.001}
_PHASE_FIELDS = {"electriccurrent": "current", "power": "power", "voltage": "voltage"}


def _token():
    t = os.getenv("HA_TOKEN")
    if not t:
        raise RuntimeError("HA_TOKEN is not set")
    return t


def _ws(*commands):
    """Run WebSocket commands, return their results in order."""
    ws = create_connection(HA_URL.replace("http", "ws", 1) + "/api/websocket", timeout=30)
    try:
        json.loads(ws.recv())  # auth_required
        ws.send(json.dumps({"type": "auth", "access_token": _token()}))
        if json.loads(ws.recv()).get("type") != "auth_ok":
            raise RuntimeError("Home Assistant: authentication failed (check HA_TOKEN)")
        out = []
        for i, cmd in enumerate(commands, 1):
            ws.send(json.dumps({"id": i, "type": cmd}))
            while True:
                msg = json.loads(ws.recv())
                if msg.get("id") == i:
                    break
            if not msg.get("success"):
                raise RuntimeError(f"Home Assistant {cmd}: {msg.get('error')}")
            out.append(msg["result"])
        return out
    finally:
        ws.close()


def _states():
    req = urllib.request.Request(HA_URL + "/api/states", headers={"Authorization": f"Bearer {_token()}"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return {s["entity_id"]: s for s in json.load(r)}


def states():
    """Усі стани Home Assistant одним запитом: {entity_id: state dict}."""
    return _states()


def entity_state(entity_id):
    """Current state dict of one entity, or None if Home Assistant does not know it."""
    req = urllib.request.Request(f"{HA_URL}/api/states/{entity_id}", headers={"Authorization": f"Bearer {_token()}"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise RuntimeError(f"Home Assistant /api/states/{entity_id}: HTTP {e.code}")


def call_service(domain, service, entity_id):
    """POST /api/services/<domain>/<service> for one entity. Real-world side effect: callers
    must whitelist what they pass here (lighting.py only ever switches its own relays)."""
    req = urllib.request.Request(
        f"{HA_URL}/api/services/{domain}/{service}", data=json.dumps({"entity_id": entity_id}).encode(),
        headers={"Authorization": f"Bearer {_token()}", "Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"Home Assistant {domain}.{service}: HTTP {e.code} {e.read()[:160].decode('utf-8', 'replace')}")


def device_entities(tuya_id):
    """{dpcode: entity_id} of one Tuya device from the (cached) registry; {} if unknown."""
    dev = _load_registry().get(tuya_id)
    return dict(dev["entities"]) if dev else {}


def _load_registry():
    if time.time() - _registry["at"] < REGISTRY_TTL:
        return _registry["devices"]
    devices, entities = _ws("config/device_registry/list", "config/entity_registry/list")
    by_ha = {}
    for d in devices:
        tuya_id = next((i[1] for i in d.get("identifiers", []) if i[0] == "tuya"), None)
        if tuya_id:
            by_ha[d["id"]] = {"tuya_id": tuya_id, "name": d.get("name_by_user") or d.get("name"),
                              "model": d.get("model"), "entities": {}}
    for e in entities:
        dev = by_ha.get(e.get("device_id"))
        uid = e.get("unique_id") or ""
        if e.get("platform") != "tuya" or not dev or not uid.startswith("tuya." + dev["tuya_id"]):
            continue
        dev["entities"][uid[len("tuya." + dev["tuya_id"]):]] = e["entity_id"]
    _registry.update(at=time.time(), devices={d["tuya_id"]: d for d in by_ha.values()})
    return _registry["devices"]


def _num(state, scale=None):
    """Numeric state value converted with a {unit: factor} table, or None."""
    if not state or state["state"] in ("unknown", "unavailable", ""):
        return None
    try:
        v = float(state["state"])
    except ValueError:
        return None
    if scale:
        unit = (state["attributes"].get("unit_of_measurement") or "").lower()
        v *= scale.get(unit, 1)
    return v


def fetch_meters(known):
    """Snapshot of all Tuya devices in HA. `known` maps tuya_id -> stored device row
    (category, product, model) so types and labels stay as with Tuya Cloud."""
    reg = _load_registry()
    states = _states()
    meters = []
    for tuya_id, dev in reg.items():
        ents = {code: states.get(eid) for code, eid in dev["entities"].items()}
        g = lambda *codes, scale=None: next((v for c in codes if (v := _num(ents.get(c), scale)) is not None), None)
        row = known.get(tuya_id, {})
        # a device added after the last Tuya Cloud snapshot has no stored category: an add_ele
        # entity is what marks the metering relays ("dlq")
        category = row.get("category") or ("dlq" if "add_ele" in dev["entities"] else None)
        raw = {code: {"value": s["state"], "unit": s["attributes"].get("unit_of_measurement", "")}
               for code, s in ents.items() if s}
        phases = {}
        for code, s in ents.items():
            if code.startswith("phase_") and code[7:] in _PHASE_FIELDS and s:
                scale = {"power": _POWER, "electriccurrent": _CURRENT}.get(code[7:])
                v = _num(s, scale)
                if v is not None:
                    phases.setdefault(code[:7], {})[_PHASE_FIELDS[code[7:]]] = v
        phases = {p: x for p, x in phases.items() if len(x) == 3} or None
        switch_state = next((s["state"] for c in ("switch", "switch_1") if (s := ents.get(c))), None)
        online = any(s and s["state"] != "unavailable" for s in ents.values())
        m = {
            "id": tuya_id, "name": (dev["name"] or "").strip(), "category": category,
            "type": TYPE_LABELS.get(category, row.get("type") or category),
            "product": row.get("product"), "model": row.get("model") or dev["model"],
            "online": online, "ip": None, "update_time": None,
            "power_w": g("cur_power", "power_total", scale=_POWER),
            "voltage_v": g("cur_voltage"),
            "current_a": g("cur_current", scale=_CURRENT),
            "energy_kwh": g(*COUNTER_CODES, scale=_ENERGY),
            "switch": None if switch_state in (None, "unavailable", "unknown") else switch_state == "on",
            "temperature_c": g("temp_current", "va_temperature"),
            "humidity": g("va_humidity"),
            "phases": phases, "faults": [], "raw": raw,
            # HA's running add_ele total (resets when HA restarts), see energy_increment()
            "ha_energy_total": g(LOG_CODE, scale=_ENERGY),
            "energy_from_logs": False, "energy_scale": 0,
        }
        if phases:
            m["power_w"] = sum(x["power"] for x in phases.values())
            m["voltage_v"] = max(x["voltage"] for x in phases.values())
            m["current_a"] = round(sum(x["current"] for x in phases.values()), 3)
        meters.append(m)
    return {"fetched_at": int(time.time()), "meters": meters}
