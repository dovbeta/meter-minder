"""Керування освітленням: послідовності вмикання на імітації щитка (без справжніх пристроїв)."""
import threading
import time

import pytest

import lighting
import store as store_mod


class FakeHA:
    """Імітація щитка: реле після контактора офлайн, поки він вимкнений, і стартують не одразу."""

    def __init__(self, cfg, boot_s=6, motion=False):
        self.cfg, self.boot_s, self.motion = cfg, boot_s, motion
        self.now = 1_000_000.0
        self.sw = {n: False for n in cfg["nodes"]}          # збережений стан реле (пам'ять між відключеннями)
        self.since = None
        self.calls = []                                    # (service, node) — усе, що ми «натиснули»
        self.by_entity = {f"switch.{n['tuya_id']}": k for k, n in cfg["nodes"].items()}

    def clock(self):
        return self.now

    def tick(self, dt):
        self.now += dt

    def _contactor(self):
        on = self.sw["hold"] or self.motion
        if on and self.since is None:
            self.since = self.now
        if not on:
            self.since = None
        return on

    def _online(self, node):
        if node != "standby":
            return True
        if node == "hold":
            return True
        return self._contactor() and self.now - self.since >= self.boot_s

    # --- інтерфейс, який очікує Lighting ---
    def device_entities(self, tuya_id):
        return {"switch": f"switch.{tuya_id}"}

    def states(self):
        out = {}
        for ent, node in self.by_entity.items():
            out[ent] = {"entity_id": ent, "attributes": {},
                        "state": ("on" if self.sw[node] else "off") if self._online(node) else "unavailable"}
        return out

    def call_service(self, domain, service, entity_id):
        assert domain == "switch" and service in ("turn_on", "turn_off")
        node = self.by_entity[entity_id]                    # KeyError = виклик поза білим списком
        if not self._online(node):
            raise RuntimeError("device offline")
        self.sw[node] = service == "turn_on"
        self.calls.append((service, node))


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(store_mod, "DB_FILE", tmp_path / "t.db")
    cfg = lighting.load_config()
    ha = FakeHA(cfg)
    st = store_mod.Store(max_gap_s=900)
    return cfg, ha, lighting.Lighting(st, ha=ha, config=cfg, sleep=ha.tick, clock=ha.clock)


def wait(l, timeout=5):
    end = time.time() + timeout
    while time.time() < end:
        j = l.job_info()
        if j and j["state"] != "running":
            return j
        time.sleep(0.005)
    raise AssertionError("job did not finish")


def test_normal_scene_energizes_then_releases(env):
    cfg, ha, l = env
    ha.sw.update(main=True, front=True, left=True)           # хтось залишив проїзди ввімкненими
    l.apply_scene("normal", "тест")
    j = wait(l)
    assert j["state"] == "done", j["error"]
    assert ha.calls[0] == ("turn_on", "hold")                # спершу живлення на контактор
    assert ha.calls[-1] == ("turn_off", "hold")              # наприкінці — лише датчик руху
    assert ha.sw["standby"] is True
    assert not any(ha.sw[n] for n in ("left", "center", "right", "front", "hold"))
    assert ha.sw["main"] is True                             # «Проїзди» лишаються ввімкненими завжди
    assert l.read_state(max_age=0)["scene"] == "normal"
    assert l.store.lighting_log(1)[0]["ok"] == 1


def test_alarm_keeps_front_and_holds_contactor(env):
    cfg, ha, l = env
    l.apply_scene("alarm", "охорона")
    assert wait(l)["state"] == "done"
    assert ha.sw["hold"] and ha.sw["main"] and ha.sw["front"] and ha.sw["standby"]
    assert not any(ha.sw[n] for n in ("left", "center", "right"))
    st = l.read_state(max_age=0)
    assert st["scene"] == "alarm" and st["supply"]["contactor"] == "on"
    assert st["nodes"]["front"]["lit"] and not st["nodes"]["left"]["lit"]


def test_passages_are_switched_without_the_contactor(env):
    cfg, ha, l = env
    l.switch("front", True, "охорона")
    assert wait(l)["state"] == "done"
    assert ha.sw["main"] and ha.sw["front"] and not ha.sw["hold"]       # проїзди живляться напряму: hold не чіпаємо
    l.switch("front", False, "охорона")
    assert wait(l)["state"] == "done"
    assert not ha.sw["front"] and not ha.sw["hold"] and ha.sw["main"]
    assert ("turn_on", "hold") not in ha.calls


def test_switching_one_of_two_passages_keeps_supply(env):
    cfg, ha, l = env
    l.switch("front", True, "a"); wait(l)
    l.switch("left", True, "a"); wait(l)
    l.switch("front", False, "a")
    assert wait(l)["state"] == "done"
    assert ha.sw["left"] and ha.sw["main"] and not ha.sw["front"]


def test_relays_that_never_boot_fail_and_restore_hold(env):
    cfg, ha, l = env
    ha.boot_s = 10_000
    l.apply_scene("alarm", "тест")
    j = wait(l)
    assert j["state"] == "failed" and "не вийшло на зв'язок" in j["error"]
    assert ha.sw["hold"] is False                           # не лишили світло ввімкненим «на невідомо скільки»
    assert l.store.lighting_log(1)[0]["ok"] == 0


def test_second_request_while_running_is_rejected(env):
    cfg, ha, l = env
    release = threading.Event()
    real_sleep = l.sleep
    l.sleep = lambda dt: (release.wait(1), real_sleep(dt))   # притримуємо перше завдання
    l.switch("front", True, "a")
    with pytest.raises(lighting.LightingError) as e:
        l.switch("left", True, "b")
    assert e.value.code == 409
    release.set(); wait(l)


def test_only_configured_relays_and_values_are_accepted(env):
    cfg, ha, l = env
    for bad in (("rear", True), ("../x", True), ("front", "yes"), ("front", 1)):
        with pytest.raises(lighting.LightingError):
            l.switch(*bad, "a")
    with pytest.raises(lighting.LightingError):
        l.apply_scene("nope", "a")
    l.apply_scene("all", "a"); wait(l)
    assert {n for _, n in ha.calls} <= set(cfg["nodes"])
    assert "bfc66ba90f577d8033unl9" not in {n["tuya_id"] for n in cfg["nodes"].values()}   # задній проїзд ігноруємо


def test_motion_alone_lights_only_standby_in_normal_scene(env):
    cfg, ha, l = env
    l.apply_scene("normal", "a"); wait(l)
    ha.motion = True; ha._contactor(); ha.tick(10)           # спрацював датчик руху, реле встигли завантажитись
    st = l.read_state(max_age=0)
    assert st["supply"] == {"contactor": "on", "source": "motion"}
    assert st["nodes"]["standby"]["lit"]
    assert not any(st["nodes"][n]["lit"] for n in ("left", "center", "right", "front"))


def test_offline_relay_shows_last_known_state(env):
    cfg, ha, l = env
    l.apply_scene("alarm", "a"); wait(l)
    ha.sw["hold"] = False; ha.since = None                   # контактор відпустили вручну: чергове реле знову без живлення
    n = l.read_state(max_age=0)["nodes"]["standby"]
    assert n["online"] is False and n["on"] is None and n["known_on"] is True and n["armed"] is True
    assert l.read_state(max_age=0)["nodes"]["front"]["lit"]  # проїзди від контактора не залежать


def test_service_key_check():
    key = "k" * 32
    from urllib.parse import quote
    assert lighting.service_actor("Bearer " + key, quote("Олена") + "%0A", key) == "портал:Олена"   # ім'я в %-кодуванні
    assert lighting.service_actor("Bearer " + key, "ivan", key) == "портал:ivan"
    assert lighting.service_actor("Bearer wrong", "x", key) is None
    assert lighting.service_actor(None, "x", key) is None
    assert lighting.service_actor("Bearer short", "x", "short") is None     # короткий ключ = доступ вимкнено
    assert lighting.service_actor("Bearer " + key, "x", "") is None


def test_manual_change_is_logged_and_flagged_as_drift(env):
    cfg, ha, l = env
    l.apply_scene("alarm", "охорона"); wait(l)
    l.watch_tick()
    assert l.state()["expected_scene"] == "alarm" and l.state()["drift"] == []
    ha.tick(60)                                             # давно після команди
    ha.sw["front"] = False                                  # хтось вимкнув передній проїзд у застосунку
    l.watch_tick()
    log = l.store.lighting_log(1)[0]
    assert log["actor"] == "ззовні" and "Передній проїзд: вимкнено" in log["action"]
    drift = l.state()["drift"]
    assert [d["node"] for d in drift] == ["front"] and drift[0]["expected"] is True and drift[0]["actual"] is False


def test_changes_made_by_our_own_job_are_not_reported_as_manual(env):
    cfg, ha, l = env
    l.watch_tick()
    l.apply_scene("all", "a"); wait(l)
    l.watch_tick()
    assert all(r["actor"] != "ззовні" for r in l.store.lighting_log(20))


def test_restore_puts_back_the_expected_state(env):
    cfg, ha, l = env
    l.apply_scene("alarm", "a"); wait(l)
    ha.tick(60); ha.sw["front"] = False; ha.sw["left"] = True
    with pytest.raises(lighting.LightingError):
        # стан збігається — відновлювати нічого (перевіряємо спершу на чистому стані нижче)
        ha.sw["front"] = True; ha.sw["left"] = False; l.restore("a")
    ha.sw["front"] = False; ha.sw["left"] = True
    l.restore("охорона")
    assert wait(l)["state"] == "done"
    assert ha.sw["front"] is True and ha.sw["left"] is False and ha.sw["hold"] is True
    assert l.state()["drift"] == []


def test_dockerfile_ships_the_lighting_config():
    # lighting.json забули скопіювати в образ → на проді освітлення мовчки не вмикалось
    docker = open(lighting.Path(lighting.__file__).parent / "Dockerfile", encoding="utf-8").read()
    assert "lighting.json" in docker


def test_main_relay_is_never_switched_off(env):
    cfg, ha, l = env
    with pytest.raises(lighting.LightingError) as e:
        l.switch("main", False, "a")
    assert e.value.code == 400
    # жоден шлях — сцени, вимкнення проїздів, відновлення — не шле «вимкнути» на «Проїзди»
    for scene in ("all", "alarm", "normal", "all"):
        l.apply_scene(scene, "a"); wait(l)
    l.switch("front", True, "a"); wait(l)
    l.switch("front", False, "a"); wait(l)
    ha.tick(60); ha.sw["left"] = False                         # хтось вимкнув лівий проїзд: розбіжність зі сценою
    l.restore("a"); wait(l)
    assert ha.sw["left"] is True
    assert ("turn_off", "main") not in ha.calls and ha.sw["main"] is True
    l.switch("main", True, "a"); wait(l)                      # ввімкнути можна


def test_config_rejects_a_scene_that_switches_a_locked_relay_off(tmp_path):
    import json
    cfg = json.loads(open(lighting.CONFIG, encoding="utf-8").read())
    cfg["scenes"][0]["set"]["main"] = False
    p = tmp_path / "l.json"
    p.write_text(json.dumps(cfg), encoding="utf-8")
    with pytest.raises(ValueError):
        lighting.load_config(p)
