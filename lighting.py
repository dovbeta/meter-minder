"""Керування освітленням паркінгу через Home Assistant.

Схема живлення (див. lighting.json):

    [Реле проїздів  ∥  датчик руху]  →  контактор  →  Чергове освітлення
                                                   →  Проїзди  →  Лівий / Центральний / Правий / Передній

Реле «Чергове», «Проїзди» і проїздів стоять ПІСЛЯ контактора: коли він вимкнений, вони без живлення,
офлайн і команд не приймають. Тому будь-яка зміна їхнього стану виконується як невелика послідовність:
увімкнути «Реле проїздів» (контактор) → дочекатись, поки реле вийдуть на зв'язок → виставити стани →
за потреби відпустити «Реле проїздів» (тоді освітлення керується лише датчиком руху).

Керуємо ТІЛЬКИ реле з lighting.json (білий список): сервіси HA викликаються лише для їхніх switch-сутностей
й лише turn_on/turn_off. Кожна дія пишеться в журнал (хто, що, результат).
"""
import json
import threading
import time
import uuid
from pathlib import Path

import ha_source
from store import day_start

CONFIG = Path(__file__).parent / "lighting.json"
UNAVAILABLE = (None, "", "unavailable", "unknown")
SWITCH_CODES = ("switch", "switch_1")
_UNITS = {"power": {"w": 1, "kw": 1000}, "current": {"a": 1, "ma": 0.001}, "voltage": {"v": 1, "mv": 0.001}}


def service_actor(authorization, actor_header, api_key):
    """Автор запиту для сервісного ключа порталу (Authorization: Bearer ...) або None.
    Ключ коротший за 24 символи вважається не заданим: сервісний доступ тоді вимкнений."""
    import hmac
    from urllib.parse import unquote
    if not api_key or len(api_key) < 24 or not authorization or not authorization.startswith("Bearer "):
        return None
    if not hmac.compare_digest(authorization[7:].strip().encode(), api_key.encode()):
        return None
    # заголовок HTTP — лише latin-1, тож ім'я приходить у відсотковому кодуванні UTF-8 (%D0%9E…)
    name = "".join(c for c in unquote(actor_header or "") if c.isprintable())[:30].strip()
    return "портал:" + (name or "?")


class LightingError(Exception):
    """Помилка запиту (code — відповідний HTTP-статус)."""

    def __init__(self, message, code=400):
        super().__init__(message)
        self.code = code


def load_config(path=CONFIG):
    cfg = json.loads(Path(path).read_text(encoding="utf-8"))
    nodes = cfg["nodes"]
    if "hold" not in nodes or nodes["hold"]["role"] != "hold":
        raise ValueError("lighting.json: потрібен вузол hold (реле проїздів)")
    locked = set(cfg.get("locked_on", []))
    if not locked <= set(nodes):
        raise ValueError(f"lighting.json: locked_on посилається на невідомі вузли {locked - set(nodes)}")
    for s in cfg["scenes"]:
        bad = [k for k in s["set"] if k not in nodes or k == "hold"]
        if bad:
            raise ValueError(f"lighting.json: сцена {s['id']} посилається на невідомі вузли {bad}")
        off = [k for k in locked if s["set"].get(k) is False]
        if off:
            raise ValueError(f"lighting.json: сцена {s['id']} вимикає {off}, а їх вимикати не можна (locked_on)")
    return cfg


def _float(state, kind):
    if not state or state.get("state") in UNAVAILABLE:
        return None
    try:
        v = float(state["state"])
    except (TypeError, ValueError):
        return None
    unit = (state.get("attributes", {}).get("unit_of_measurement") or "").lower()
    return v * _UNITS[kind].get(unit, 1)


class Lighting:
    def __init__(self, store, ha=ha_source, config=None, sample_s=300, sleep=time.sleep, clock=time.time):
        cfg = config or load_config()
        self.nodes = cfg["nodes"]
        self.locked_on = set(cfg.get("locked_on", []))   # ці реле ніколи не вимикаємо
        self.scenes = {s["id"]: s for s in cfg["scenes"]}
        self.scene_list = cfg["scenes"]
        self.timing = cfg["timing"]
        self.store, self.ha, self.sample_s, self.sleep, self.clock = store, ha, sample_s, sleep, clock
        self.job = None
        self._lock = threading.Lock()
        self._cache = (0.0, None)
        self._quiet_until = 0.0     # після власних команд кілька секунд не вважаємо зміни «ззовні»
        # останній відомий стан кожного реле — щоб помітити, що його перемкнули руками чи в застосунку
        self._seen = {n: self.store.lighting_known(n)[0] for n in self.nodes}

    # ---------- читання стану ----------
    def _entities(self, node):
        ents = self.ha.device_entities(self.nodes[node]["tuya_id"])
        sw = next((ents[c] for c in SWITCH_CODES if c in ents), None)
        return sw, ents

    def read_state(self, max_age=1.5):
        """Поточний стан усіх вузлів (кеш на кілька секунд, щоб не навантажувати HA кількома сторінками)."""
        with self._lock:
            at, cached = self._cache
            if cached and self.clock() - at < max_age:
                return cached
        states = self.ha.states()
        now = self.clock()
        energy = self.store.energy_since(day_start())
        nodes = {}
        for nid, n in self.nodes.items():
            sw_id, ents = self._entities(nid)
            sw = states.get(sw_id) if sw_id else None
            online = bool(sw) and sw["state"] not in UNAVAILABLE
            on = (sw["state"] == "on") if online else None
            if online:
                self.store.lighting_remember(nid, on, int(now))
            known_on, known_at, changed_at = self.store.lighting_known(nid)
            nodes[nid] = {
                "id": nid, "label": n["label"], "role": n["role"], "note": n.get("note"), "locked_on": nid in self.locked_on,
                "online": online, "on": on, "known_on": known_on, "known_at": known_at, "changed_at": changed_at,
                "effective_on": on if online else known_on,
                "power_w": _float(states.get(ents.get("cur_power")), "power"),
                "voltage_v": _float(states.get(ents.get("cur_voltage")), "voltage"),
                "current_a": _float(states.get(ents.get("cur_current")), "current"),
                "energy_today_kwh": (energy.get(n["tuya_id"]) or (None,))[0],
                "on_minutes_today": self.store.lighting_on_minutes(n["tuya_id"], self.sample_s),
            }
        down = [v for k, v in nodes.items() if k != "hold"]
        any_online = any(v["online"] for v in down)
        hold_on = nodes["hold"]["on"]
        contactor = "on" if any_online else ("starting" if hold_on else "off")
        main_ok = nodes["main"]["online"] and nodes["main"]["on"] is True
        for nid, v in nodes.items():
            if v["role"] == "hold":
                continue
            powered = contactor == "on" and v["online"]
            # «горить»: є живлення й реле ввімкнене; проїзд додатково потребує ввімкненого «Проїзди»
            v["lit"] = bool(powered and v["on"] and (main_ok if v["role"] == "passage" else True))
            v["armed"] = bool(v["effective_on"] and not v["lit"])   # ввімкнене, але без живлення (чекає датчика/реле)
        result = {
            "enabled": True, "ts": int(now), "sample_s": self.sample_s,
            "supply": {"contactor": contactor,
                       "source": "relay" if hold_on else ("motion" if any_online else None)},
            "nodes": nodes, "scene": self._detect_scene(nodes),
            "scenes": [{"id": s["id"], "label": s["label"], "desc": s["desc"]} for s in self.scene_list],
        }
        with self._lock:
            self._cache = (now, result)
        return result

    def _detect_scene(self, nodes):
        hold = nodes["hold"]["effective_on"]
        for s in self.scene_list:
            if hold is bool(s["hold"]) and all(nodes[k]["effective_on"] is v for k, v in s["set"].items()):
                return s["id"]
        return None

    def state(self):
        st = dict(self.read_state())
        st["job"] = self.job_info()
        st["log"] = self.store.lighting_log(8)
        exp = self.expected()
        st["expected_scene"] = self._scene_of(exp)
        st["drift"] = [{"node": k, "label": st["nodes"][k]["label"], "expected": want, "actual": st["nodes"][k]["effective_on"]}
                       for k, want in exp.items()
                       if k in st["nodes"] and st["nodes"][k]["effective_on"] is not None
                       and st["nodes"][k]["effective_on"] is not want]
        return st

    # ---------- очікуваний стан і нагляд за ручними змінами ----------
    def expected(self):
        """Стан, який виставила остання вдала команда (реле → bool). Його порівнюємо з фактичним."""
        return dict(self.store.lighting_meta_get("expected", {}))

    def _scene_of(self, exp):
        for s in self.scene_list:
            if exp.get("hold") is bool(s["hold"]) and all(exp.get(k) is v for k, v in s["set"].items()):
                return s["id"]
        return None

    def watch_tick(self):
        """Періодична перевірка (фоновий потік сервера). Читає стан реле, тож «останній відомий стан» актуальний, навіть
        коли ніхто не дивиться на сторінку; зміну, якої не робили ми, записує в журнал як зроблену ззовні."""
        st = self.read_state(max_age=0)
        with self._lock:
            quiet = (self.job and self.job["state"] == "running") or self.clock() < self._quiet_until
        for nid, n in st["nodes"].items():
            if not n["online"]:
                continue
            if self._seen.get(nid) is not None and self._seen[nid] is not n["on"] and not quiet:
                self.store.log_lighting("ззовні", f"{n['label']}: {'увімкнено' if n['on'] else 'вимкнено'} "
                                        "вручну (на щитку чи в застосунку Smart Life)", "", True)
            self._seen[nid] = n["on"]
        return st

    def restore(self, actor):
        """Повернути стан, який виставила остання вдала команда (відмінити ручні зміни)."""
        exp = self.expected()
        st = self.read_state(max_age=0)["nodes"]
        diff = {k: v for k, v in exp.items() if k != "hold" and k in st and st[k]["effective_on"] is not None
                and st[k]["effective_on"] is not v}
        hold_diff = "hold" in exp and st["hold"]["effective_on"] is not exp["hold"]
        if not diff and not hold_diff:
            raise LightingError("Стан збігається з очікуваним, відновлювати нічого")
        return self._start("Відновлення очікуваного стану", actor, diff, exp.get("hold"))

    def job_info(self):
        with self._lock:
            return json.loads(json.dumps(self.job)) if self.job else None

    # ---------- запити на зміну ----------
    def switch(self, node, on, actor):
        """Увімкнути/вимкнути один вузол. Вмикання проїзду подає живлення й вмикає «Проїзди»;
        вимкнення останнього проїзду відпускає все, і лишається лише датчик руху."""
        if node not in self.nodes:
            raise LightingError(f"невідомий вузол: {node}")
        if not isinstance(on, bool):
            raise LightingError("on має бути true або false")
        n = self.nodes[node]
        if node in self.locked_on and not on:
            raise LightingError(f"«{n['label']}» не вимикаємо: це реле має лишатись увімкненим", 400)
        label = f"{n['label']}: {'увімкнути' if on else 'вимкнути'}"
        if n["role"] == "hold":
            return self._start(label, actor, {}, on)
        if n["role"] == "passage" and on:
            return self._start(label, actor, {node: True, "main": True}, True)
        if n["role"] == "passage":
            st = self.read_state(max_age=0)
            others = [k for k, v in st["nodes"].items() if v["role"] == "passage" and k != node and v["effective_on"]]
            if not others:
                return self._start(label + " (останній — відпускаю живлення)", actor, {node: False}, False)
            return self._start(label, actor, {node: False}, None)
        return self._start(label, actor, {node: on}, None)

    def apply_scene(self, scene_id, actor):
        s = self.scenes.get(scene_id)
        if not s:
            raise LightingError(f"невідома сцена: {scene_id}")
        return self._start(f"Сцена «{s['label']}»", actor, dict(s["set"]), bool(s["hold"]))

    def _start(self, label, actor, desired, hold):
        actor = (actor or "?")[:40]
        # остання лінія захисту: ніякий шлях (сцена, відновлення, помилка в конфігурації) не вимикає заблоковані реле
        desired = {k: v for k, v in desired.items() if not (k in self.locked_on and v is False)}
        with self._lock:
            if self.job and self.job["state"] == "running":
                raise LightingError(f"Зачекайте: ще виконується «{self.job['label']}»", 409)
            job = {"id": uuid.uuid4().hex[:8], "label": label, "actor": actor, "state": "running",
                   "started_at": int(self.clock()), "finished_at": None, "steps": [], "error": None}
            self.job = job
            self._cache = (0.0, None)
        threading.Thread(target=self._run, args=(job, desired, hold), daemon=True).start()
        return self.job_info()

    # ---------- виконання ----------
    def _step(self, job, text, state="run"):
        with self._lock:
            if job["steps"] and job["steps"][-1]["state"] == "run":
                job["steps"][-1]["state"] = "ok"
            job["steps"].append({"text": text, "state": state, "at": int(self.clock())})

    def _set(self, node, on):
        sw_id, _ = self._entities(node)
        if not sw_id:
            raise LightingError(f"немає switch-сутності для {self.nodes[node]['label']} у Home Assistant", 502)
        self.ha.call_service("switch", "turn_on" if on else "turn_off", sw_id)
        self._cache = (0.0, None)

    def _wait(self, nodes, pred, timeout):
        """Чекає, поки всі вузли задовольнять pred(стан вузла); повертає ті, що не встигли."""
        end = self.clock() + timeout
        pending = list(nodes)
        while pending:
            st = self.read_state(max_age=0)["nodes"]
            pending = [n for n in pending if not pred(n, st[n])]
            if not pending or self.clock() >= end:
                break
            self.sleep(self.timing["poll_s"])
        return pending

    def _run(self, job, desired, hold):
        t = self.timing
        failed, ok_all = [], False
        hold_before = None
        try:
            st = self.read_state(max_age=0)["nodes"]
            hold_before = bool(st["hold"]["on"])
            targets = [n for n, want in desired.items() if st[n]["effective_on"] is not want]
            offline = [n for n in targets if not st[n]["online"]]
            if (hold is True or offline) and not hold_before:
                self._step(job, "Вмикаю «Реле проїздів» — подаю живлення на контактор")
                self._set("hold", True)
            if offline:
                self._step(job, f"Чекаю, поки реле вийдуть на зв'язок (до {t['online_wait_s']} с)")
                late = self._wait(offline, lambda n, s: s["online"], t["online_wait_s"])
                failed += [f"{self.nodes[n]['label']}: не вийшло на зв'язок" for n in late]
                targets = [n for n in targets if n not in late]
            for n in targets:
                self._step(job, f"{self.nodes[n]['label']}: {'вмикаю' if desired[n] else 'вимикаю'}")
                try:
                    self._set(n, desired[n])
                except Exception as e:  # noqa: BLE001 — показуємо користувачу, продовжуємо з рештою
                    failed.append(f"{self.nodes[n]['label']}: {e}")
            sent = [n for n in targets if not any(f.startswith(self.nodes[n]["label"] + ":") for f in failed)]
            if sent:
                self._step(job, "Перевіряю, що реле виконали команди")
                bad = self._wait(sent, lambda n, s: s["online"] and s["on"] is desired[n], t["confirm_wait_s"])
                failed += [f"{self.nodes[n]['label']}: не підтвердило стан" for n in bad]
            ok_all = not failed
        except Exception as e:  # noqa: BLE001
            failed.append(str(e))
        finally:
            # куди поставити «Реле проїздів» наприкінці: явно задане, інакше — як було до нас
            want_hold = hold_before if (hold is None or failed) else hold
            if want_hold is not None:
                try:
                    cur = self.read_state(max_age=0)["nodes"]["hold"]["on"]
                    if cur is not want_hold:
                        self._step(job, "Вмикаю «Реле проїздів»" if want_hold else
                                   "Відпускаю «Реле проїздів» — далі світло лише від датчика руху")
                        self._set("hold", want_hold)
                except Exception as e:  # noqa: BLE001
                    failed.append(f"Реле проїздів: {e}")
            if ok_all and not failed:
                try:
                    exp = self.expected()
                    exp.update(desired)
                    exp["hold"] = bool(self.read_state(max_age=0)["nodes"]["hold"]["on"])
                    self.store.lighting_meta_set("expected", exp)
                except Exception as e:  # noqa: BLE001
                    failed.append(f"не вдалося зберегти очікуваний стан: {e}")
            self._quiet_until = self.clock() + 30
            with self._lock:
                if job["steps"] and job["steps"][-1]["state"] == "run":
                    job["steps"][-1]["state"] = "ok" if not failed else "fail"
                job["state"] = "done" if ok_all and not failed else "failed"
                job["error"] = "; ".join(failed) or None
                job["finished_at"] = int(self.clock())
                self._cache = (0.0, None)
            self.store.log_lighting(job["actor"], job["label"], job["error"] or "ok", job["state"] == "done")
