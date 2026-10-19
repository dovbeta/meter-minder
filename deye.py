"""DeyeCloud OpenAPI: inverter snapshots and station energy history."""
import hashlib
import json
import os
import time
import urllib.error
import urllib.request
from datetime import date
from pathlib import Path

from dotenv import load_dotenv

load_dotenv(Path(__file__).parent / ".env")

BASE = os.getenv("DEYE_BASE", "https://eu1-developer.deyecloud.com") + "/v1.0"
# Stations in the account that don't belong to this building.
EXCLUDE = {s.strip() for s in os.getenv("DEYE_EXCLUDE_STATIONS", "Boratyn").split(",") if s.strip()}
OFFLINE_AFTER_S = 30 * 60
# Deye Cloud occasionally answers 500 "Service Currently Unavailable" or a gateway 504;
# one retry shortly after usually succeeds instead of losing the whole poll.
RETRY_DELAY_S = 30

_token = {"value": None, "exp": 0}


def _post(path, body, auth=True, query="", retry=True):
    headers = {"Content-Type": "application/json"}
    if auth:
        headers["Authorization"] = "bearer " + _access_token()
    req = urllib.request.Request(BASE + path + query, data=json.dumps(body).encode(), headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            res = json.load(r)
    except urllib.error.HTTPError as e:
        if e.code == 401:
            _token["value"] = None
        msg = f"Deye {path}: HTTP {e.code} {e.read()[:200].decode('utf-8', 'replace')}"
        if e.code >= 500 and retry:
            print(time.strftime("%Y-%m-%d %H:%M:%S"), f"{msg[:120]} — retrying in {RETRY_DELAY_S}s", flush=True)
            time.sleep(RETRY_DELAY_S)
            return _post(path, body, auth, query, retry=False)
        raise RuntimeError(msg)
    except (urllib.error.URLError, TimeoutError) as e:  # network error / read timeout
        if retry:
            print(time.strftime("%Y-%m-%d %H:%M:%S"), f"Deye {path}: {e} — retrying in {RETRY_DELAY_S}s", flush=True)
            time.sleep(RETRY_DELAY_S)
            return _post(path, body, auth, query, retry=False)
        raise RuntimeError(f"Deye {path}: {e}")
    if not res.get("success"):
        raise RuntimeError(f"Deye {path}: {res.get('code')} {res.get('msg')}")
    return res


def _access_token():
    if not _token["value"] or time.time() > _token["exp"] - 3600:
        res = _post("/account/token", {
            "appSecret": os.getenv("DEYE_APP_SECRET"), "email": os.getenv("DEYE_EMAIL"),
            "password": hashlib.sha256(os.getenv("DEYE_PASSWORD", "").encode()).hexdigest(),
        }, auth=False, query=f"?appId={os.getenv('DEYE_APP_ID')}")
        _token.update(value=res["accessToken"], exp=time.time() + float(res.get("expiresIn", 3600)))
    return _token["value"]


def stations():
    return [s for s in _post("/station/list", {"page": 1, "size": 100})["stationList"]
            if s["name"] not in EXCLUDE]


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def normalise(station, device, collector, data):
    """Flat view of one inverter's latest data (W, kWh, %, °C)."""
    g = lambda k: _num(data.get(k))
    pv = g("TotalSolarPower")
    if pv is None:
        pv = sum(g(f"DCPowerPV{i}") or 0 for i in range(1, 5))
    seen = (collector or device).get("collectionTime") or 0
    return {
        "sn": device["deviceSn"], "station_id": station["id"], "station": station["name"],
        "rated_w": g("RatedPower"),
        "online": bool(device.get("connectStatus") == 1 and time.time() - seen < OFFLINE_AFTER_S),
        "collected_at": int(seen),
        "pv_w": pv, "grid_w": g("TotalGridPower"), "load_w": g("TotalConsumptionPower"),
        "battery_w": g("BatteryPower"),  # > 0 discharging, < 0 charging
        "soc": g("SOC"), "battery_v": g("BatteryVoltage"),
        "temp_ac": g("AC Temperature"), "temp_battery": g("Temperature- Battery"),
        "load_phases": [g(f"LoadPowerL{i}") for i in (1, 2, 3)],
        "grid_voltage": [g(f"GridVoltageL{i}") for i in (1, 2, 3)],
        "today": {"bought": g("DailyEnergyPurchased"), "consumed": g("DailyConsumption"),
                  "charged": g("DailyChargingEnergy"), "discharged": g("DailyDischargingEnergy"),
                  "pv": g("DailyActiveProduction"), "sold": g("DailyGridFeedIn")},
        "total": {"bought": g("TotalEnergyBuy"), "consumed": g("TotalConsumption"),
                  "charged": g("TotalChargeEnergy"), "discharged": g("TotalDischargeEnergy"),
                  "pv": g("TotalActiveProduction")},
        "raw": data,
    }


def snapshot():
    """Latest data of all inverters of the building's stations (3 API calls)."""
    st = {s["id"]: s for s in stations()}
    if not st:
        return []
    items = _post("/station/device", {"page": 1, "size": 100, "stationIds": list(st)})["deviceListItems"]
    inverters = [d for d in items if d["deviceType"] == "INVERTER"]
    collectors = {d["stationId"]: d for d in items if d["deviceType"] == "COLLECTOR"}
    if not inverters:
        return []
    latest = _post("/device/latest", {"deviceList": [d["deviceSn"] for d in inverters]})["deviceDataList"]
    by_sn = {x["deviceSn"]: {i["key"]: i["value"] for i in x.get("dataList", [])} for x in latest}
    return [normalise(st[d["stationId"]], d, collectors.get(d["stationId"]), by_sn.get(d["deviceSn"], {}))
            for d in inverters]


def _history_row(x):
    return {"consumed": x.get("consumptionValue"), "bought": x.get("purchaseValue"),
            "pv": x.get("generationValue"), "sold": x.get("gridValue"),
            "charged": x.get("chargeValue"), "discharged": x.get("dischargeValue")}


def months(station_id, year=None):
    """{'YYYY-MM': energy dict} for a year (station history, granularity=month)."""
    year = year or date.today().year
    res = _post("/station/history", {"stationId": station_id, "granularity": 3,
                                     "startAt": f"{year}-01", "endAt": f"{year}-12"})
    return {f"{x['year']}-{x['month']:02d}": _history_row(x) for x in res.get("stationDataItems") or []}


def days(station_id, start, end):
    """{'YYYY-MM-DD': energy dict}; Deye allows at most 31 days per request."""
    res = _post("/station/history", {"stationId": station_id, "granularity": 2,
                                     "startAt": start.isoformat(), "endAt": end.isoformat()})
    return {f"{x['year']}-{x['month']:02d}-{x['day']:02d}": _history_row(x)
            for x in res.get("stationDataItems") or []}
