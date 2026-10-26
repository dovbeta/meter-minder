"""HTTP-шар керування освітленням: хто що може (сервісний ключ порталу, сесії viewer/admin)."""
import json
import threading
from urllib.parse import quote
import time
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

import lighting
import server
from test_lighting import FakeHA, wait

KEY = "k" * 40


@pytest.fixture
def http(tmp_path, monkeypatch):
    import store as store_mod
    cfg = lighting.load_config()
    ha = FakeHA(cfg)
    monkeypatch.setattr(store_mod, "DB_FILE", tmp_path / "h.db")
    st = store_mod.Store(max_gap_s=900)
    l = lighting.Lighting(st, ha=ha, config=cfg, sleep=ha.tick, clock=ha.clock)
    monkeypatch.setattr(server, "lights", l)
    monkeypatch.setattr(server, "store", st)
    monkeypatch.setattr(server, "auth", server.Auth(st))
    srv = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"

    def call(method, path, body=None, headers=None):
        req = urllib.request.Request(base + path, method=method, headers={"Content-Type": "application/json", **(headers or {})},
                                     data=None if body is None else json.dumps(body).encode())
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, json.load(r), r.headers
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"{}"), e.headers

    yield call, ha, l, server.auth
    srv.shutdown()


SVC = {"Authorization": "Bearer " + KEY, "X-Actor": quote("Олена")}


def login(call, auth, name, role):
    auth.set_password(name, "pass-" + name * 4, role)
    code, _, h = call("POST", "/api/login", {"login": name, "password": "pass-" + name * 4})
    assert code == 200
    return {"Cookie": h["Set-Cookie"].split(";")[0]}


def test_state_needs_a_login_or_the_service_key(http):
    call, ha, l, auth = http
    assert call("GET", "/api/lighting/state")[0] == 401
    assert call("GET", "/api/lighting/state", headers={"Authorization": "Bearer nope"})[0] == 401
    code, body, _ = call("GET", "/api/lighting/state", headers=SVC)
    assert code == 200 and set(body["nodes"]) >= {"hold", "main", "front"} and body["enabled"] is True


def test_service_key_is_scoped_to_lighting_only(http):
    call, ha, l, auth = http
    assert call("GET", "/api/meters", headers=SVC)[0] == 401
    assert call("GET", "/api/inverters", headers=SVC)[0] == 401
    assert call("POST", "/api/dah/submit", {"counter_ids": []}, headers=SVC)[0] == 401


def test_portal_can_switch_and_the_actor_is_logged(http):
    call, ha, l, auth = http
    code, body, _ = call("POST", "/api/lighting/switch", {"node": "front", "on": True}, SVC)
    assert code == 202 and body["job"]["actor"] == "портал:Олена"
    assert wait(l)["state"] == "done" and ha.sw["front"] is True
    assert l.store.lighting_log(1)[0]["actor"] == "портал:Олена"


def test_viewer_can_look_but_not_touch_admin_can_do_both(http):
    call, ha, l, auth = http
    viewer = login(call, auth, "vova", "viewer")
    assert call("GET", "/api/lighting/state", headers=viewer)[0] == 200
    assert call("POST", "/api/lighting/scene", {"scene": "alarm"}, viewer)[0] == 403
    assert not ha.calls
    admin = login(call, auth, "roma", "admin")
    code, body, _ = call("POST", "/api/lighting/scene", {"scene": "alarm"}, admin)
    assert code == 202 and body["job"]["actor"] == "roma"
    wait(l)


def test_bad_requests(http):
    call, ha, l, auth = http
    assert call("POST", "/api/lighting/switch", {"node": "rear", "on": True}, SVC)[0] == 400
    assert call("POST", "/api/lighting/switch", {"node": "front", "on": "yes"}, SVC)[0] == 400
    assert call("POST", "/api/lighting/scene", {"scene": "nope"}, SVC)[0] == 400
    assert call("POST", "/api/lighting/open-everything", {}, SVC)[0] == 404
    assert not ha.calls


def test_busy_returns_409(http):
    call, ha, l, auth = http
    gate = threading.Event()
    real = l.sleep
    l.sleep = lambda dt: (gate.wait(2), real(dt))
    assert call("POST", "/api/lighting/switch", {"node": "front", "on": True}, SVC)[0] == 202
    assert call("POST", "/api/lighting/switch", {"node": "left", "on": True}, SVC)[0] == 409
    gate.set(); wait(l)
