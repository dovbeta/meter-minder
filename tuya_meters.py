"""Tuya Cloud access + normalisation of meter readings into one flat shape."""
import base64
import json
import os
import time
from pathlib import Path

import tinytuya
from dotenv import load_dotenv

ROOT = Path(__file__).parent
load_dotenv(ROOT / ".env")

SPECS_FILE = Path(os.getenv("DATA_DIR") or ROOT) / "specs.json"
BATCH = 20  # Tuya batch endpoints accept up to 20 ids
COUNTER_CODES = ("total_forward_energy", "forward_energy_total")
LOG_CODE = "add_ele"  # per-report energy increment of relays without own counter
RATE_LIMITED = 40000309

TYPE_LABELS = {
    "dlq": "Автомат / реле з лічильником",
    "cz": "Розетка-лічильник",
    "zndb": "Лічильник",
    "wsdcg": "Датчик температури",
}


def make_cloud():
    cloud = tinytuya.Cloud(
        apiRegion=os.getenv("TUYA_REGION", "eu"),
        apiKey=os.getenv("TUYA_ACCESS_ID"),
        apiSecret=os.getenv("TUYA_ACCESS_SECRET"),
    )
    if cloud.error:
        raise RuntimeError(f"Tuya auth error: {cloud.error}")
    return cloud


def _chunks(seq, n=BATCH):
    for i in range(0, len(seq), n):
        yield seq[i:i + n]


def _result_list(resp):
    if not resp.get("success"):
        raise RuntimeError(f"Tuya API error: {resp.get('code')} {resp.get('msg')}")
    res = resp.get("result")
    return res.get("list", []) if isinstance(res, dict) else (res or [])


def load_specs(cloud, ids):
    """code -> {unit, scale, labels} per device; cached on disk since specs never change."""
    specs = json.loads(SPECS_FILE.read_text(encoding="utf-8")) if SPECS_FILE.exists() else {}
    missing = [i for i in ids if i not in specs]
    for dev_id in missing:
        resp = cloud.cloudrequest(f"/v1.0/iot-03/devices/{dev_id}/specification")
        codes = {}
        for item in (resp.get("result") or {}).get("status", []):
            try:
                v = json.loads(item.get("values") or "{}")
            except ValueError:
                v = {}
            codes[item["code"]] = {
                "unit": (v.get("unit") or "").replace("�", "·").replace("kwh", "kW·h"),
                "scale": v.get("scale", 0),
                "labels": v.get("label"),
            }
        specs[dev_id] = codes
    if missing:
        SPECS_FILE.write_text(json.dumps(specs, ensure_ascii=False, indent=1), encoding="utf-8")
    return specs


def decode_phase(raw):
    """3-phase breaker phase_x: 8 bytes = voltage u16 /10 V, current u24 /1000 A, power u24 /1000 kW."""
    try:
        b = base64.b64decode(raw)
    except (ValueError, TypeError):
        return None
    if len(b) < 8:
        return None
    return {
        "voltage": int.from_bytes(b[0:2], "big") / 10,
        "current": int.from_bytes(b[2:5], "big") / 1000,
        "power": int.from_bytes(b[5:8], "big"),  # W
    }


def _fault_labels(value, labels):
    if not value or not labels:
        return []
    return [lbl for i, lbl in enumerate(labels) if value >> i & 1]


def normalise(info, status, spec):
    raw = {}
    for s in status:
        code, val = s["code"], s["value"]
        sp = spec.get(code, {})
        if isinstance(val, (int, float)) and not isinstance(val, bool) and sp.get("scale"):
            val = round(val / 10 ** sp["scale"], 6)
        raw[code] = {"value": val, "unit": sp.get("unit", "")}

    def v(*codes):
        for c in codes:
            if c in raw and raw[c]["value"] not in ("", None):
                return raw[c]["value"], raw[c]["unit"]
        return None, ""

    m = {
        "id": info["id"],
        "name": info.get("name"),
        "category": info.get("category"),
        "type": TYPE_LABELS.get(info.get("category"), info.get("category_name") or info.get("category")),
        "product": info.get("product_name"),
        "model": info.get("model"),
        "online": info.get("online"),
        "ip": info.get("ip"),
        "update_time": info.get("update_time"),
        "power_w": None, "voltage_v": None, "current_a": None,
        "energy_kwh": None, "switch": None, "temperature_c": None, "humidity": None,
        "phases": None, "faults": [], "raw": raw,
    }

    phases = {p: decode_phase(raw[p]["value"]) for p in ("phase_a", "phase_b", "phase_c") if p in raw}
    phases = {k: x for k, x in phases.items() if x}
    if phases:
        m["phases"] = phases
        m["power_w"] = sum(x["power"] for x in phases.values())
        m["voltage_v"] = max(x["voltage"] for x in phases.values())
        m["current_a"] = round(sum(x["current"] for x in phases.values()), 3)

    val, unit = v("cur_power", "power_total")
    if val is not None:
        m["power_w"] = val * 1000 if unit.lower() == "kw" else val
    val, _ = v("cur_voltage")
    if val is not None:
        m["voltage_v"] = val
    val, unit = v("cur_current")
    if val is not None:
        m["current_a"] = val / 1000 if unit.lower() == "ma" else val

    m["energy_kwh"], _ = v(*COUNTER_CODES)
    # Relays without a cumulative counter: energy comes from their add_ele report logs.
    m["energy_from_logs"] = m["energy_kwh"] is None and LOG_CODE in spec
    m["energy_scale"] = spec.get(LOG_CODE, {}).get("scale", 0)
    m["switch"], _ = v("switch", "switch_1")
    m["temperature_c"], _ = v("temp_current", "va_temperature")
    m["humidity"], _ = v("va_humidity")
    if "fault" in raw:
        m["faults"] = _fault_labels(raw["fault"]["value"], spec.get("fault", {}).get("labels"))
    return m


def report_logs(cloud, dev_id, code, start_ms, end_ms):
    """All (event_time_ms, raw_value) reports of one code in [start, end], oldest first.
    Tuya keeps these logs ~7 days."""
    out, key = [], None
    while True:
        q = {"codes": code, "start_time": start_ms, "end_time": end_ms, "size": 100}
        if key:
            q["last_row_key"] = key
        r = cloud.cloudrequest(f"/v2.0/cloud/thing/{dev_id}/report-logs", query=q)
        if r.get("code") == RATE_LIMITED:
            time.sleep(10)
            continue
        if not r.get("success"):
            raise RuntimeError(f"{dev_id}: {r.get('code')} {r.get('msg')}")
        res = r["result"]
        out += [(int(x["event_time"]), x["value"]) for x in res.get("logs", [])]
        if not res.get("has_more"):
            break
        key = res["last_row_key"]
        time.sleep(1)
    return sorted(out)


def log_increments(logs, code, scale):
    """{ts_seconds: kWh} from report logs; returns (increments, last value)."""
    vals = [(t // 1000, int(v) / 10 ** scale) for t, v in logs if str(v).lstrip("-").isdigit()]
    if code in COUNTER_CODES:
        pairs = [(t, b - a) for (_, a), (t, b) in zip(vals, vals[1:]) if b > a]
    else:  # add_ele: each report is already an increment
        pairs = [(t, v) for t, v in vals if v > 0]
    incs = {}
    for t, v in pairs:  # several reports can share a second
        incs[t] = incs.get(t, 0) + v
    return incs, (vals[-1][1] if vals else None)


def fetch_meters(cloud, specs_cache={}):
    """One snapshot of all linked devices: ~2 batch calls per 20 devices."""
    # verbose=False hides API errors (e.g. "IoT Core trial quota is exhausted") behind an empty
    # list, which silently stopped polling on 2026-10-18 — always check the raw response.
    raw = cloud.getdevices(verbose=True)
    if not isinstance(raw, dict) or not raw.get("success"):
        err = raw if not isinstance(raw, dict) else f"{raw.get('code')} {raw.get('msg')}"
        raise RuntimeError(f"Tuya: {err}")
    devices = cloud.filter_devices(raw.get("result") or [])
    if not devices:
        raise RuntimeError("Tuya: no devices linked to the cloud project")
    ids = [d["id"] for d in devices]
    if set(ids) - specs_cache.keys():
        specs_cache.update(load_specs(cloud, ids))

    infos, statuses = {}, {}
    for chunk in _chunks(ids):
        q = {"device_ids": ",".join(chunk)}
        for d in _result_list(cloud.cloudrequest("/v1.0/iot-03/devices", query=q)):
            infos[d["id"]] = d
        for d in _result_list(cloud.cloudrequest("/v1.0/iot-03/devices/status", query=q)):
            statuses[d["id"]] = d.get("status", [])

    meters = []
    for d in devices:
        info = {**d, **infos.get(d["id"], {})}
        info.pop("local_key", None)
        info.pop("key", None)
        meters.append(normalise(info, statuses.get(d["id"], []), specs_cache.get(d["id"], {})))
    return {"fetched_at": int(time.time()), "meters": meters}
