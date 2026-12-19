import time

from fastapi.testclient import TestClient

from streemcam.identity import Identity
from tg_helpers import make_init_data

USER = Identity("tg", 42)


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


def test_tg_session_and_cameras(web):
    client = TestClient(web.app)
    r = client.post("/api/tg/session",
                    json={"init_data": make_init_data("123456:TEST", 42, int(time.time()))})
    assert r.status_code == 200
    token = r.json()["token"]

    r = client.get("/api/cameras", headers=bearer(token))
    assert r.status_code == 200
    body = r.json()
    assert body["player_mode"] == "mse"
    assert body["max_streams"] == 4
    assert body["max_transcodes"] == 2
    assert body["cameras"] == [
        {"id": "yard", "name": "Двор", "kind": "config", "online": True, "home": None},
        {"id": "gate", "name": "Ворота", "kind": "config", "online": False, "home": None},
        {"id": "room", "name": "Комната", "kind": "config", "online": None, "home": None},
    ]


def test_tg_session_not_allowed_returns_id(web):
    client = TestClient(web.app)
    r = client.post("/api/tg/session",
                    json={"init_data": make_init_data("123456:TEST", 999, int(time.time()))})
    assert r.status_code == 403
    assert r.json() == {"error": "not_allowed", "user_id": 999}


def test_tg_session_invalid(web):
    r = TestClient(web.app).post("/api/tg/session", json={"init_data": "garbage"})
    assert r.status_code == 401


def test_link_redeem_once(web):
    client = TestClient(web.app)
    t = web.access.issue_link_token(Identity("dc", 77))
    r = client.post("/api/link/redeem", json={"t": t})
    assert r.status_code == 200
    assert client.get("/api/cameras", headers=bearer(r.json()["token"])).status_code == 200
    assert client.post("/api/link/redeem", json={"t": t}).status_code == 401


async def test_link_redeem_denied_user(web):
    t = web.access.issue_link_token(USER)
    await web.access.deny(USER)
    r = TestClient(web.app).post("/api/link/redeem", json={"t": t})
    assert r.status_code == 403
    assert r.json()["user_id"] == 42


def test_cameras_requires_session(web):
    client = TestClient(web.app)
    assert client.get("/api/cameras").status_code == 401
    assert client.get("/api/cameras", headers=bearer("bad.token")).status_code == 401


def test_session_via_query_param(web):
    token = web.access.issue_session(USER)
    assert TestClient(web.app).get(f"/api/cameras?s={token}").status_code == 200


async def test_session_after_deny_is_forbidden(web):
    token = web.access.issue_session(USER)
    await web.access.deny(USER)
    assert TestClient(web.app).get("/api/cameras", headers=bearer(token)).status_code == 403


def test_snapshot(web):
    client = TestClient(web.app)
    h = bearer(web.access.issue_session(USER))
    r = client.get("/api/snapshot/yard", headers=h)
    assert r.status_code == 200
    assert r.headers["content-type"] == "image/jpeg"
    assert r.content == b"JPEG"
    assert client.get("/api/snapshot/gate", headers=h).status_code == 404
    assert client.get("/api/snapshot/nope", headers=h).status_code == 404
    assert client.get("/api/snapshot/yard").status_code == 401


def test_cameras_include_tuya(web):
    from streemcam.tuya.models import TuyaCamera
    web.catalog.set_tuya([TuyaCamera("bf1", "Прихожая", True, "Дача")])
    client = TestClient(web.app)
    h = bearer(web.access.issue_session(USER))
    cams = client.get("/api/cameras", headers=h).json()["cameras"]
    assert cams[-1] == {"id": "tuya_bf1", "name": "Прихожая", "kind": "tuya", "online": None,
                        "home": "Дача"}
    assert client.get("/api/snapshot/tuya_bf1", headers=h).status_code == 404  # снимка ещё нет


def test_go2rtc_js_proxy_whitelist(web):
    client = TestClient(web.app)
    r = client.get("/go2rtc/video-stream.js")
    assert r.status_code == 200
    assert r.text == "// video-stream"
    assert "javascript" in r.headers["content-type"]
    assert client.get("/go2rtc/api.js").status_code == 404


def test_cameras_refresh_throttled(web, monkeypatch):
    from streemcam.web import server
    calls = []

    async def refresh_status():
        calls.append(1)
    now = [1000.0]
    monkeypatch.setattr(server.time, "monotonic", lambda: now[0])
    client = TestClient(web.make_app(refresh_status=refresh_status))
    h = bearer(web.access.issue_session(USER))
    assert client.post("/api/cameras/refresh").status_code == 401
    r = client.post("/api/cameras/refresh", headers=h)
    assert r.status_code == 200 and "cameras" in r.json()
    client.post("/api/cameras/refresh", headers=h)
    assert len(calls) == 1
    now[0] += server.REFRESH_MIN_SECONDS
    client.post("/api/cameras/refresh", headers=h)
    assert len(calls) == 2


def test_cameras_refresh_without_cloud(web):
    client = TestClient(web.app)
    h = bearer(web.access.issue_session(USER))
    assert client.post("/api/cameras/refresh", headers=h).status_code == 200


def test_live_direct_gives_imou_cloud_hls(web):
    from streemcam.imou.models import ImouCamera
    web.catalog.set_imou([ImouCamera("AB12CD", "Улица", True)])
    calls = []

    async def imou_live(device_id):
        calls.append(device_id)
        return "https://cloud.example/live.m3u8"

    client = TestClient(web.make_app(imou_live=imou_live))
    token = web.access.issue_session(USER)
    r = client.get("/api/live/imou_ab12cd", headers=bearer(token))
    assert r.status_code == 200
    assert r.json() == {"hls": "https://cloud.example/live.m3u8"}
    assert calls == ["AB12CD"]
    assert client.get("/api/live/yard", headers=bearer(token)).status_code == 404  # не облачная
    assert client.get("/api/live/imou_ab12cd").status_code == 401


def test_live_direct_falls_back_when_cloud_fails(web):
    from streemcam.imou.models import ImouCamera
    web.catalog.set_imou([ImouCamera("AB12CD", "Улица", True)])

    async def broken(device_id):
        raise RuntimeError("cloud down")

    async def rtsp(device_id):
        return "rtsp://cloud.example/live"

    token = web.access.issue_session(USER)
    assert TestClient(web.make_app(imou_live=broken)).get(
        "/api/live/imou_ab12cd", headers=bearer(token)).status_code == 404
    assert TestClient(web.make_app(imou_live=rtsp)).get(
        "/api/live/imou_ab12cd", headers=bearer(token)).status_code == 404
    assert TestClient(web.make_app()).get("/api/live/imou_ab12cd", headers=bearer(token)).status_code == 404


def test_live_traffic_report_counts_browser_bytes(web):
    from streemcam.imou.models import ImouCamera
    web.catalog.set_imou([ImouCamera("AB12CD", "Улица", True)])
    added = []

    class Meter:
        def add(self, device_id, n):
            added.append((device_id, n))

    client = TestClient(web.make_app(imou_traffic=Meter()))
    h = bearer(web.access.issue_session(USER))
    assert client.post("/api/live/imou_ab12cd", json={"bytes": 12345}, headers=h).status_code == 204
    assert added == [("AB12CD", 12345)]
    assert client.post("/api/live/imou_ab12cd", json={"bytes": 12345}).status_code == 401
    assert client.post("/api/live/yard", json={"bytes": 1}, headers=h).status_code == 404
    assert client.post("/api/live/imou_ab12cd", json={"bytes": -1}, headers=h).status_code == 422
    assert client.post("/api/live/imou_ab12cd", json={"bytes": 10**12}, headers=h).status_code == 422
    assert added == [("AB12CD", 12345)]


def test_cameras_payload_balance_under_home_for_everyone(web):
    from streemcam.identity import Identity
    from streemcam.imou.usage import GB, TrafficMeter, UsageStore
    meter = TrafficMeter(UsageStore(":memory:"), ["основной"], lambda d: 0, lambda c: None, 0.25, 1.0,
                         cameras=lambda: [("AB12CD", "Полт")])
    meter.set_balance("основной", 5.34)
    meter.add("AB12CD", 2 * GB)
    client = TestClient(web.make_app(imou_traffic=meter))
    admin = Identity("tg", web.access.cfg.admins.telegram[0])
    r = client.get("/api/cameras", headers=bearer(web.access.issue_session(admin))).json()
    assert r["balances"] == {"Полт": {"usd": 4.84, "low": False}}
    web.access.allow(USER, by=admin)
    r = client.get("/api/cameras", headers=bearer(web.access.issue_session(USER))).json()
    assert r["balances"] == {"Полт": {"usd": 4.84, "low": False}}
