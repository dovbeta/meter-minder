"""Consumption dynamics and anomaly flags for a group of devices (e.g. basement storage rooms)."""
import calendar
import statistics
from datetime import date, datetime, timedelta

# A day is a spike when it exceeds both SPIKE_FACTOR x the device's usual day and usual + SPIKE_MIN_KWH.
SPIKE_FACTOR = 3
SPIKE_MIN_KWH = 0.3
BASELINE_DAYS = 14       # usual day = median of up to this many previous full days
BASELINE_MIN_DAYS = 3
NIGHT_HOURS = (0, 6)     # local hours [from, to)
NIGHT_W = 30             # average night load above this on each of the last NIGHT_NIGHTS nights
NIGHT_NIGHTS = 3
MONTH_FACTOR = 1.5       # month forecast vs previous month
MONTH_MIN_KWH = 3
MONTHS_BACK = 12
PEER_FACTOR = 3          # month forecast vs median forecast of the group
PEER_MIN_KWH = 10


def _month_key(d):
    return d.strftime("%Y-%m")


ALL_RULES = ("spike", "night", "month", "peer")


def group_report(store, prefix, exclude=(), rules=ALL_RULES):
    today = date.today()
    devices = [d for d in store.query("SELECT id, name FROM devices WHERE name LIKE ? ORDER BY name", (prefix + "%",))
               if not any(d["name"].startswith(x) for x in exclude)]
    ids = [d["id"] for d in devices]
    if not ids:
        return {"prefix": prefix, "devices": [], "months": [], "days": []}
    marks = ",".join("?" * len(ids))
    first_month = (today.replace(day=1) - timedelta(days=31 * (MONTHS_BACK - 1))).replace(day=1)
    since = int(datetime.combine(first_month, datetime.min.time()).timestamp())

    daily = {}  # id -> {date: kWh}
    for r in store.query(
            f"SELECT device_id, date(ts, 'unixepoch', 'localtime') day, SUM(kwh) k FROM energy "
            f"WHERE device_id IN ({marks}) AND ts > ? GROUP BY 1, 2", (*ids, since)):
        daily.setdefault(r["device_id"], {})[date.fromisoformat(r["day"])] = r["k"]

    night = {}  # id -> {date: kWh between NIGHT_HOURS}
    for r in store.query(
            f"SELECT device_id, date(ts, 'unixepoch', 'localtime') day, SUM(kwh) k FROM energy "
            f"WHERE device_id IN ({marks}) AND ts > ? "
            f"AND CAST(strftime('%H', ts, 'unixepoch', 'localtime') AS INT) >= ? "
            f"AND CAST(strftime('%H', ts, 'unixepoch', 'localtime') AS INT) < ? GROUP BY 1, 2",
            (*ids, int((datetime.now() - timedelta(days=NIGHT_NIGHTS + 1)).timestamp()), *NIGHT_HOURS)):
        night.setdefault(r["device_id"], {})[date.fromisoformat(r["day"])] = r["k"]

    data_start = min((min(v) for v in daily.values() if v), default=today)
    months = []
    m = first_month
    while m <= today:
        if m >= data_start.replace(day=1):
            months.append(_month_key(m))
        m = (m.replace(day=28) + timedelta(days=4)).replace(day=1)
    cur_month = _month_key(today)
    prev_month = _month_key(today.replace(day=1) - timedelta(days=1))
    days_in_month = calendar.monthrange(today.year, today.month)[1]
    # fraction of the month already elapsed (today counts partially)
    now = datetime.now()
    elapsed = (today.day - 1 + (now.hour * 3600 + now.minute * 60) / 86400) / days_in_month
    month_days = [today.replace(day=i) for i in range(1, days_in_month + 1)]

    out = []
    for d in devices:
        dd = daily.get(d["id"], {})
        first = min(dd) if dd else None
        by_month = {}
        for day, k in dd.items():
            by_month[_month_key(day)] = by_month.get(_month_key(day), 0) + k
        cur = by_month.get(cur_month, 0.0)
        # forecast only from the part of the month we actually have data for
        covered = elapsed if first is None or first <= today.replace(day=1) else \
            elapsed - (first - today.replace(day=1)).days / days_in_month
        forecast = cur / covered if covered > 0.05 else None
        flags, days = [], []

        for day in month_days:
            if day > today:
                days.append({"day": day.isoformat(), "kwh": None})
                continue
            k = dd.get(day, 0.0) if first and day >= first else None
            prev = [dd.get(day - timedelta(days=i), 0.0) for i in range(1, BASELINE_DAYS + 1)
                    if first and day - timedelta(days=i) > first]  # full days only
            base = statistics.median(prev) if len(prev) >= BASELINE_MIN_DAYS else None
            spike = (k is not None and base is not None
                     and k > SPIKE_FACTOR * base and k > base + SPIKE_MIN_KWH)
            days.append({"day": day.isoformat(), "kwh": k, "base": base, "spike": spike})
            if spike and "spike" in rules:
                flags.append({"kind": "spike", "day": day.isoformat(),
                              "text": f"{day:%d.%m}: {k:.2f} кВт·год при звичних {base:.2f}"})

        nights = [night.get(d["id"], {}).get(today - timedelta(days=i), 0.0) for i in range(NIGHT_NIGHTS)]
        night_w = [k * 1000 / (NIGHT_HOURS[1] - NIGHT_HOURS[0]) for k in nights]
        if "night" in rules and first and (today - first).days >= NIGHT_NIGHTS and min(night_w) > NIGHT_W:
            flags.append({"kind": "night",
                          "text": f"постійне навантаження вночі ≈{statistics.mean(night_w):.0f} Вт"})

        prev = by_month.get(prev_month)
        prev_full = first is not None and first <= date.fromisoformat(prev_month + "-01")
        if "month" in rules and forecast is not None and prev and prev_full \
                and forecast > prev * MONTH_FACTOR and forecast - prev > MONTH_MIN_KWH:
            flags.append({"kind": "month",
                          "text": f"прогноз {forecast:.1f} кВт·год проти {prev:.1f} минулого місяця"})

        out.append({"id": d["id"], "name": d["name"], "data_from": first and first.isoformat(),
                    "months": {k: by_month.get(k, 0.0) for k in months},
                    "month_kwh": cur, "forecast_kwh": forecast,
                    "prev_kwh": prev, "prev_full": prev_full, "days": days, "flags": flags})

    fcs = [x["forecast_kwh"] for x in out if x["forecast_kwh"] is not None]
    peer = statistics.median(fcs) if len(fcs) >= 3 else None
    for x in out:
        f = x["forecast_kwh"]
        if "peer" in rules and peer is not None and f is not None and f > PEER_FACTOR * max(peer, 0.1) and f > PEER_MIN_KWH:
            x["flags"].append({"kind": "peer",
                               "text": f"у {f / max(peer, 0.1):.0f}× більше за типовий ({peer:.1f} кВт·год/міс)"})

    return {"prefix": prefix, "months": months, "peer_median_kwh": peer, "current_month": cur_month, "prev_month": prev_month,
            "data_from": data_start.isoformat(), "devices": out,
            "rules": {"spike_factor": SPIKE_FACTOR, "spike_min_kwh": SPIKE_MIN_KWH,
                      "night_w": NIGHT_W, "night_nights": NIGHT_NIGHTS, "month_factor": MONTH_FACTOR,
                      "peer_factor": PEER_FACTOR, "enabled": list(rules)}}
