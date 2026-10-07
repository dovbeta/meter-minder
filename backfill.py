"""Rebuild energy history from Tuya device report logs (Tuya keeps ~7 days).

- Devices with own kWh counter: fills the time before our polling started.
- Relays without counter that log add_ele: rebuilds all their energy up to now and drops
  power-integrated estimates; the server then continues from the stored log cursor.

Safe to re-run. Stop the MeterMinder task first so both don't write at once.
Run: .venv\\Scripts\\python.exe backfill.py [days]
"""
import json
import sys
import time

from store import connect
from tuya_meters import COUNTER_CODES, LOG_CODE, SPECS_FILE, log_increments, make_cloud, report_logs


def main(days=7):
    cloud = make_cloud()
    con = connect()
    specs = json.loads(SPECS_FILE.read_text(encoding="utf-8"))
    names = dict(con.execute("SELECT id, name FROM devices"))
    first = {r["device_id"]: r for r in con.execute(
        "SELECT device_id, ts, energy_kwh FROM readings r "
        "WHERE ts = (SELECT MIN(ts) FROM readings WHERE device_id = r.device_id)")}
    now = int(time.time())

    for dev_id, spec in specs.items():
        code = next((c for c in (*COUNTER_CODES, LOG_CODE) if c in spec), None)
        if not code:
            continue
        relay = code == LOG_CODE
        f = first.get(dev_id)
        end = now if relay or not f else f["ts"]
        logs = report_logs(cloud, dev_id, code, (now - days * 86400) * 1000, end * 1000)
        if relay and not logs:  # device doesn't log add_ele: keep power integration
            print(f"{names.get(dev_id, dev_id):<24} {code:<22} no logs, stays on power integration")
            time.sleep(1)
            continue
        incs, last_val = log_increments(logs, code, spec[code].get("scale", 0))
        # Bridge from the last logged counter value to our first stored reading.
        if not relay and f and f["energy_kwh"] is not None and last_val is not None \
                and f["energy_kwh"] > last_val:
            incs[f["ts"] - 1] = incs.get(f["ts"] - 1, 0) + f["energy_kwh"] - last_val
        with con:
            con.execute("DELETE FROM energy_log WHERE device_id = ?", (dev_id,))
            con.executemany("INSERT INTO energy_log VALUES (?,?,?)",
                            [(dev_id, t, v) for t, v in incs.items() if t <= end])
            if relay:
                con.execute("UPDATE readings SET energy_inc_kwh = NULL, inc_source = NULL "
                            "WHERE device_id = ? AND inc_source = 'calc'", (dev_id,))
                con.execute("INSERT OR REPLACE INTO log_cursor VALUES (?,?)", (dev_id, end))
        print(f"{names.get(dev_id, dev_id):<24} {code:<22} logs={len(logs):<5} "
              f"kWh={sum(incs.values()):.2f}", flush=True)
        time.sleep(1)


if __name__ == "__main__":
    main(int(sys.argv[1]) if len(sys.argv) > 1 else 7)
