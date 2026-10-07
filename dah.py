"""DAH (dah-online.com) open API: counters dictionary, current indications, name matching.

plan() only reads; submit() sends a reading and is called only on an explicit user action.
"""
import json
import math
import os
import urllib.error
import urllib.request
from datetime import date, datetime
from pathlib import Path

from dotenv import load_dotenv

load_dotenv(Path(__file__).parent / ".env")

BASE = "https://open.api.dah-online.com"

# Cyrillic letters that look like Latin ones; DAH numbers mix both (e.g. "К412Р").
_LOOKALIKES = str.maketrans("АВЕКМНОРСТХаеокрсух", "ABEKMHOPCTXaeokpcyx")


def normalize(name):
    return "".join((name or "").translate(_LOOKALIKES).upper().split())


def _request(path, body=None):
    req = urllib.request.Request(BASE + path, method="POST" if body is not None else "GET", headers={
        "Authorization": f"Bearer {os.getenv('DAH_API_TOKEN')}", "Accept": "application/json",
        "Content-Type": "application/json"}, data=None if body is None else json.dumps(body).encode())
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            raw = r.read()
            return json.loads(raw) if raw.strip() else None
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"DAH {path}: HTTP {e.code} {e.read()[:200].decode('utf-8', 'replace')}")


_get = _request


def submit(counter_id, value):
    """Submit a single-zone reading. Outward-facing: callers must have explicit user approval."""
    return _request(f"/v1/counter/id/{counter_id}", {"valueZone1": value})


def counters(resource="ELECTRICITY", active_on=None):
    """Counters of one resource type that are not unmounted as of active_on (default today)."""
    day = (active_on or date.today()).isoformat()
    return [c for c in _get("/v1/dictionary/counters")
            if c.get("resourceType") == resource and not (c.get("dateUnmount") and c["dateUnmount"] <= day)]


def current_indications(resource="ELECTRICITY"):
    """counterId -> {'set': bool, 'start': float, 'end': float} for the current period.
    The API ignores the period path segment and always answers for the open period."""
    out = {}
    for x in _get(f"/v1/counter/indications/{resource}/current"):
        z1 = next((i for i in x.get("indications") or [] if str(i.get("zone")) == "1"), None)
        out[x["counterId"]] = {
            "set": x.get("indicationsSet"),
            "start": float(z1["startIndication"]) if z1 else None,
            "end": float(z1["endIndication"]) if z1 else None,
        }
    return out


def plan(store, devices):
    """Readings we would submit now for every matched counter (nothing is sent).

    reading = anchor value + kWh since anchor time, rounded down to whole kWh.
    Anchors are initialised once from DAH's current-period start indication, taken as the
    reading at the start of the current month (last DAH readings were submitted at month end).
    """
    cs = counters()
    ind = current_indications()
    anchors = store.dah_anchors()
    sent = store.last_dah_submissions()
    month_start = int(datetime.now().replace(day=1, hour=0, minute=0, second=0, microsecond=0).timestamp())
    rows = []
    for d, c in match(devices, cs):
        i = ind.get(c["id"], {})
        a = anchors.get(c["id"])
        if a is None and i.get("start") is not None:
            store.set_dah_anchor(c["id"], i["start"], month_start, "DAH start of period")
            a = {"value": i["start"], "ts": month_start}
        kwh, calc = store.energy_between(d["id"], a["ts"]) if a else (None, False)
        value = math.floor(a["value"] + kwh + 1e-9) if a else None
        problems = []
        if a is None:
            problems.append("немає базового показника")
        if calc:
            problems.append("частина кВт·год розрахована з потужності")
        if value is not None and i.get("end") is not None and value < i["end"]:
            problems.append(f"менше за вже поданий у Дах ({i['end']:g})")
        rows.append({
            "device_id": d["id"], "device": d["name"], "counter_id": c["id"], "counter": c["name"],
            "anchor": a and a["value"], "anchor_ts": a and a["ts"], "kwh": kwh, "value": value,
            "dah_start": i.get("start"), "dah_end": i.get("end"), "dah_set": i.get("set"),
            "last_sent": sent.get(c["id"]), "problems": problems,
        })
    unmatched = sorted(c["name"] for c in cs if c["id"] not in {r["counter_id"] for r in rows})
    return {"rows": sorted(rows, key=lambda r: normalize(r["counter"])), "unmatched": unmatched}


def match(devices, dah_counters):
    """[(device, counter)] where normalized Tuya name == normalized DAH counter name."""
    by_name = {}
    for c in dah_counters:
        by_name.setdefault(normalize(c["name"]), []).append(c)
    pairs = []
    for d in devices:
        found = by_name.get(normalize(d["name"]), [])
        if len(found) == 1:
            pairs.append((d, found[0]))
    return pairs
