"""SQLite storage of meter snapshots + per-reading energy increments."""
import json
import os
import sqlite3
import threading
import time
from datetime import datetime
from pathlib import Path

# Writable data (DB, caches) lives here; in the container this is the mounted /data volume.
DATA_DIR = Path(os.getenv("DATA_DIR") or Path(__file__).parent)
DB_FILE = DATA_DIR / "meter_minder.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS devices (
    id TEXT PRIMARY KEY,
    name TEXT, category TEXT, type TEXT, product TEXT, model TEXT,
    first_seen INTEGER, last_seen INTEGER
);
CREATE TABLE IF NOT EXISTS readings (
    device_id TEXT NOT NULL,
    ts INTEGER NOT NULL,
    online INTEGER,
    power_w REAL, voltage_v REAL, current_a REAL,
    energy_kwh REAL,          -- device's own cumulative counter, if it has one
    energy_inc_kwh REAL,      -- energy since previous reading (counter delta or integrated power)
    inc_source TEXT,          -- 'meter' | 'calc'
    switch INTEGER, temperature_c REAL, humidity REAL,
    phases TEXT, faults TEXT,
    PRIMARY KEY (device_id, ts)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS readings_ts ON readings(ts);
-- Energy from Tuya device report logs: history before our polling started (backfill.py)
-- and, for relays without own counter, all of their energy (add_ele reports).
CREATE TABLE IF NOT EXISTS energy_log (
    device_id TEXT NOT NULL,
    ts INTEGER NOT NULL,      -- seconds
    kwh REAL NOT NULL,
    PRIMARY KEY (device_id, ts)
) WITHOUT ROWID;

-- Up to which time (seconds) report logs were already imported per device.
CREATE TABLE IF NOT EXISTS log_cursor (device_id TEXT PRIMARY KEY, ts INTEGER NOT NULL);

-- Last Home Assistant add_ele running total seen per relay (TUYA_SOURCE=ha); the total
-- restarts from 0 when HA restarts, so increments are derived from consecutive values.
CREATE TABLE IF NOT EXISTS ha_energy (device_id TEXT PRIMARY KEY, total REAL NOT NULL, ts INTEGER NOT NULL);

-- DAH: known counter reading at a moment; later readings = value + kWh since ts.
-- Anchoring on one fixed point avoids drift from monthly rounding.
CREATE TABLE IF NOT EXISTS dah_anchor (
    counter_id TEXT PRIMARY KEY, value REAL NOT NULL, ts INTEGER NOT NULL, note TEXT
);
CREATE TABLE IF NOT EXISTS dah_submission (
    ts INTEGER NOT NULL, counter_id TEXT NOT NULL, counter_name TEXT, device_id TEXT,
    value REAL, ok INTEGER, response TEXT
);

-- Deye inverter snapshots (power in W; full raw data kept for later analysis).
CREATE TABLE IF NOT EXISTS inverter_readings (
    sn TEXT NOT NULL, ts INTEGER NOT NULL, station TEXT, online INTEGER,
    pv_w REAL, grid_w REAL, load_w REAL, battery_w REAL, soc REAL, temp_ac REAL, raw TEXT,
    PRIMARY KEY (sn, ts)
) WITHOUT ROWID;

-- Lighting (lighting.py): last known switch state of each relay (relays behind the contactor are
-- offline while the lights are off), and an audit log of every action taken from the portal.
CREATE TABLE IF NOT EXISTS lighting_state (
    node TEXT PRIMARY KEY, on_ INTEGER, seen_ts INTEGER, changed_ts INTEGER
);
CREATE TABLE IF NOT EXISTS lighting_meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS lighting_log (
    ts INTEGER NOT NULL, actor TEXT, action TEXT, detail TEXT, ok INTEGER
);

-- All energy increments in one place: our polling + backfilled history.
CREATE TEMP VIEW IF NOT EXISTS energy AS
    SELECT device_id, ts, energy_inc_kwh AS kwh, inc_source AS source
    FROM readings WHERE energy_inc_kwh IS NOT NULL
    UNION ALL
    SELECT device_id, ts, kwh, 'log' FROM energy_log;
"""


def connect():
    con = sqlite3.connect(DB_FILE, timeout=30, check_same_thread=False)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.executescript(SCHEMA)
    return con


def _increment(prev, m, ts, max_gap_s, from_logs):
    """Energy (kWh) between previous stored reading and this one, and how it was obtained."""
    if not prev or from_logs:  # energy of this device is imported from report logs
        return None, None
    if m["energy_kwh"] is not None and prev["energy_kwh"] is not None:
        d = m["energy_kwh"] - prev["energy_kwh"]
        return (d if d >= 0 else 0.0), "meter"  # negative = counter reset
    dt = ts - prev["ts"]
    if (0 < dt <= max_gap_s and m["online"] and prev["online"]
            and m["power_w"] is not None and prev["power_w"] is not None):
        return (m["power_w"] + prev["power_w"]) / 2 * dt / 3_600_000, "calc"
    return None, None


class Store:
    def __init__(self, max_gap_s):
        # Longer gaps between readings are not integrated (data was missing, not zero).
        self.max_gap_s = max_gap_s
        self.con = connect()
        # devices whose energy comes from add_ele report logs instead of power integration
        self._log_devices = {r[0] for r in self.con.execute("SELECT device_id FROM log_cursor")}
        self.lock = threading.Lock()  # one connection shared by collector + HTTP threads
        self._last = {
            r["device_id"]: dict(r) for r in self.con.execute(
                "SELECT device_id, ts, online, power_w, energy_kwh FROM readings r "
                "WHERE ts = (SELECT MAX(ts) FROM readings WHERE device_id = r.device_id)")
        }

    def save(self, snapshot):
        with self.lock:
            return self._save(snapshot)

    def _save(self, snapshot):
        ts = snapshot["fetched_at"]
        with self.con:
            for m in snapshot["meters"]:
                self.con.execute(
                    "INSERT INTO devices(id, name, category, type, product, model, first_seen, last_seen) "
                    "VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET name=excluded.name, "
                    "category=excluded.category, type=excluded.type, product=excluded.product, "
                    "model=excluded.model, last_seen=excluded.last_seen",
                    (m["id"], m["name"], m["category"], m["type"], m["product"], m["model"], ts, ts))
                if (m["power_w"] is None and m["energy_kwh"] is None and m["temperature_c"] is None
                        and m.get("ha_energy_total") is None):
                    continue  # not a measuring device
                inc, src = _increment(self._last.get(m["id"]), m, ts, self.max_gap_s, m["id"] in self._log_devices)
                self.con.execute(
                    "INSERT OR REPLACE INTO readings VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (m["id"], ts, int(bool(m["online"])), m["power_w"], m["voltage_v"], m["current_a"],
                     m["energy_kwh"], inc, src,
                     None if m["switch"] is None else int(m["switch"]),
                     m["temperature_c"], m["humidity"],
                     json.dumps(m["phases"]) if m["phases"] else None,
                     json.dumps(m["faults"]) if m["faults"] else None))
                self._last[m["id"]] = {"ts": ts, "online": m["online"],
                                       "power_w": m["power_w"], "energy_kwh": m["energy_kwh"]}

    def energy_since(self, since_ts):
        with self.lock:
            return self._energy_since(since_ts)

    def _energy_since(self, since_ts):
        """device_id -> (kWh, source) summed from since_ts."""
        rows = self.con.execute(
            "SELECT device_id, SUM(kwh) e, MAX(source = 'calc') calc FROM energy "
            "WHERE ts > ? GROUP BY device_id", (since_ts,))
        return {r["device_id"]: (r["e"], "calc" if r["calc"] else "meter") for r in rows}

    def history(self, device_id, hours=24, points=300):
        with self.lock:
            return self._history(device_id, hours, points)

    def _history(self, device_id, hours=24, points=300):
        since = int(time.time()) - hours * 3600
        rows = self.con.execute(
            "SELECT ts, power_w, online FROM readings WHERE device_id=? AND ts>=? ORDER BY ts",
            (device_id, since)).fetchall()
        step = max(1, len(rows) // points)
        return [[r["ts"], r["power_w"] if r["online"] else None] for r in rows[::step]]

    def log_cursor(self, device_id):
        with self.lock:
            r = self.con.execute("SELECT ts FROM log_cursor WHERE device_id=?", (device_id,)).fetchone()
            return r["ts"] if r else None

    def add_log_energy(self, device_id, incs, cursor_ts):
        """Store {ts: kWh} from report logs and advance the device's log cursor."""
        with self.lock, self.con:
            self.con.executemany("INSERT OR REPLACE INTO energy_log VALUES (?,?,?)",
                                 [(device_id, t, v) for t, v in incs.items()])
            self.con.execute("INSERT OR REPLACE INTO log_cursor VALUES (?,?)", (device_id, cursor_ts))
            self._log_devices.add(device_id)

    def save_inverters(self, ts, inverters):
        with self.lock, self.con:
            self.con.executemany(
                "INSERT OR REPLACE INTO inverter_readings VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                [(i["sn"], ts, i["station"], int(i["online"]), i["pv_w"], i["grid_w"], i["load_w"],
                  i["battery_w"], i["soc"], i["temp_ac"], json.dumps(i["raw"], ensure_ascii=False))
                 for i in inverters])

    def inverter_history(self, sn, hours=24, points=300):
        since = int(time.time()) - hours * 3600
        rows = self.query("SELECT ts, load_w, grid_w, soc, online FROM inverter_readings "
                          "WHERE sn = ? AND ts >= ? ORDER BY ts", (sn, since))
        step = max(1, len(rows) // points)
        return [[r["ts"], r["load_w"], r["grid_w"], r["soc"]] for r in rows[::step]]

    def execute(self, sql, args=()):
        with self.lock, self.con:
            self.con.execute(sql, args)

    def execute_script(self, sql):
        with self.lock:
            self.con.executescript(sql)

    def is_log_device(self, device_id):
        return device_id in self._log_devices

    def has_energy_history(self, device_id):
        """Any energy ever booked for the device (power integration, meter delta or logs)."""
        with self.lock:
            return self.con.execute(
                "SELECT 1 FROM readings WHERE device_id = ? AND energy_inc_kwh IS NOT NULL LIMIT 1",
                (device_id,)).fetchone() is not None or self.con.execute(
                "SELECT 1 FROM energy_log WHERE device_id = ? LIMIT 1", (device_id,)).fetchone() is not None

    def add_ha_energy(self, device_id, total, ts, count_first=True):
        """Book the energy since the previous HA running total as an energy_log increment.

        A lower total than last time means HA restarted (its total starts from 0), so the whole
        new total is the increment. The first total ever seen is counted only if count_first
        (i.e. no other source covered the time since HA started). Also moves the device's log
        cursor, marking it as log-based (no power integration) and keeping a later switch back
        to Tuya Cloud logs from re-importing the same period.
        """
        with self.lock:
            r = self.con.execute("SELECT total FROM ha_energy WHERE device_id = ?", (device_id,)).fetchone()
            if r is None:
                inc = total if count_first else 0.0
            else:
                inc = total - r["total"] if total >= r["total"] - 1e-9 else total
            with self.con:
                self.con.execute("INSERT OR REPLACE INTO ha_energy VALUES (?,?,?)", (device_id, total, ts))
                if inc > 1e-9:
                    self.con.execute(
                        "INSERT INTO energy_log VALUES (?,?,?) ON CONFLICT(device_id, ts) "
                        "DO UPDATE SET kwh = kwh + excluded.kwh", (device_id, ts, inc))
                self.con.execute("INSERT OR REPLACE INTO log_cursor VALUES (?,?)", (device_id, ts))
            self._log_devices.add(device_id)
            return max(inc, 0.0)

    def lighting_remember(self, node, on, ts):
        """Remember the switch state seen while the relay was online; track when it last changed."""
        with self.lock, self.con:
            r = self.con.execute("SELECT on_, changed_ts FROM lighting_state WHERE node = ?", (node,)).fetchone()
            changed = ts if r is None or r["on_"] != int(on) else r["changed_ts"]
            self.con.execute("INSERT OR REPLACE INTO lighting_state VALUES (?,?,?,?)", (node, int(on), ts, changed))

    def lighting_known(self, node):
        """(last known on/off or None, when it was seen, when it last changed)"""
        with self.lock:
            r = self.con.execute("SELECT on_, seen_ts, changed_ts FROM lighting_state WHERE node = ?", (node,)).fetchone()
        return (None, None, None) if r is None else (bool(r["on_"]), r["seen_ts"], r["changed_ts"])

    def lighting_on_minutes(self, device_id, sample_s, since=None):
        """Minutes the relay was seen online and on today (samples x polling interval)."""
        with self.lock:
            n = self.con.execute(
                "SELECT COUNT(*) FROM readings WHERE device_id = ? AND ts > ? AND online = 1 AND switch = 1",
                (device_id, since if since is not None else day_start())).fetchone()[0]
        return round(n * sample_s / 60)

    def lighting_meta_get(self, key, default=None):
        with self.lock:
            r = self.con.execute("SELECT value FROM lighting_meta WHERE key = ?", (key,)).fetchone()
        return json.loads(r["value"]) if r else default

    def lighting_meta_set(self, key, value):
        with self.lock, self.con:
            self.con.execute("INSERT OR REPLACE INTO lighting_meta VALUES (?,?)", (key, json.dumps(value)))

    def log_lighting(self, actor, action, detail, ok):
        with self.lock, self.con:
            self.con.execute("INSERT INTO lighting_log VALUES (?,?,?,?,?)",
                             (int(time.time()), actor, action, detail, int(bool(ok))))

    def lighting_log(self, limit=8):
        with self.lock:
            return [dict(r) for r in self.con.execute(
                "SELECT ts, actor, action, detail, ok FROM lighting_log ORDER BY ts DESC, rowid DESC LIMIT ?", (limit,))]

    def query(self, sql, args=()):
        with self.lock:
            return [dict(r) for r in self.con.execute(sql, args)]

    def energy_between(self, device_id, since_ts, until_ts=None):
        with self.lock:
            r = self.con.execute("SELECT SUM(kwh) e, MAX(source = 'calc') calc FROM energy "
                                 "WHERE device_id = ? AND ts > ? AND ts <= ?",
                                 (device_id, since_ts, until_ts or int(time.time()))).fetchone()
            return r["e"] or 0.0, bool(r["calc"])

    def dah_anchors(self):
        with self.lock:
            return {r["counter_id"]: dict(r) for r in self.con.execute("SELECT * FROM dah_anchor")}

    def set_dah_anchor(self, counter_id, value, ts, note):
        with self.lock, self.con:
            self.con.execute("INSERT OR REPLACE INTO dah_anchor VALUES (?,?,?,?)", (counter_id, value, ts, note))

    def log_dah_submission(self, counter_id, counter_name, device_id, value, ok, response):
        with self.lock, self.con:
            self.con.execute("INSERT INTO dah_submission VALUES (?,?,?,?,?,?,?)",
                             (int(time.time()), counter_id, counter_name, device_id, value, int(ok), response))

    def last_dah_submissions(self):
        with self.lock:
            return {r["counter_id"]: dict(r) for r in self.con.execute(
                "SELECT * FROM dah_submission s WHERE ts = "
                "(SELECT MAX(ts) FROM dah_submission WHERE counter_id = s.counter_id)")}

    def daily(self, month, device_id=None):
        with self.lock:
            return self._daily(month, device_id)

    def _daily(self, month, device_id=None):
        """kWh per local day of month 'YYYY-MM', for one device or summed over all."""
        y, m = map(int, month.split("-"))
        start = int(datetime(y, m, 1).timestamp())
        end = int(datetime(y + m // 12, m % 12 + 1, 1).timestamp())
        sql = ("SELECT date(ts, 'unixepoch', 'localtime') day, SUM(kwh) kwh, "
               "MAX(source = 'calc') calc FROM energy WHERE ts > ? AND ts <= ?")
        args = [start, end]
        if device_id:
            sql += " AND device_id = ?"
            args.append(device_id)
        rows = self.con.execute(sql + " GROUP BY day ORDER BY day", args)
        return [{"day": r["day"], "kwh": r["kwh"], "calc": bool(r["calc"])} for r in rows]

    def stats(self):
        with self.lock:
            return self._stats()

    def _stats(self):
        r = self.con.execute("SELECT COUNT(*) n, MIN(ts) a, MAX(ts) b FROM readings").fetchone()
        return {"readings": r["n"], "since": r["a"], "last": r["b"]}


def day_start():
    return int(datetime.now().replace(hour=0, minute=0, second=0, microsecond=0).timestamp())


def month_start():
    return int(datetime.now().replace(day=1, hour=0, minute=0, second=0, microsecond=0).timestamp())
