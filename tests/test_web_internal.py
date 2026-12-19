from fastapi.testclient import TestClient

from streemcam.catalog import Catalog
from streemcam.imou.models import ImouCamera, ImouError
from streemcam.tuya.models import TuyaCamera, TuyaError
from streemcam.web.internal import create_internal_app

KEY = "k" * 20


class FakeTuya:
    def __init__(self):
        self.logged_in = True
        self.fail = False

    async def stream_url(self, device_id):
        if self.fail:
            raise TuyaError("boom")
        return f"rtsps://tuya/{device_id}?sig=1"


def make(cfg, key=KEY):
    catalog = Catalog(cfg)
    catalog.set_tuya([TuyaCamera("bf1", "Прихожая", True)])
    tuya = FakeTuya()
    return TestClient(create_internal_app(catalog, tuya, key)), tuya


def test_ok(cfg):
    client, _ = make(cfg)
    r = client.get(f"/tuya/bf1?key={KEY}")
    assert r.status_code == 200
    assert r.text == "rtsps://tuya/bf1?sig=1"
    assert r.headers["content-type"].startswith("text/plain")


def test_bad_or_missing_key(cfg):
    client, _ = make(cfg)
    assert client.get("/tuya/bf1?key=wrong").status_code == 403
    assert client.get("/tuya/bf1").status_code == 403


def test_no_key_configured_rejects_everything(cfg):
    client, _ = make(cfg, key=None)
    assert client.get("/tuya/bf1?key=").status_code == 403


def test_unknown_device(cfg):
    client, _ = make(cfg)
    assert client.get(f"/tuya/zz9?key={KEY}").status_code == 404


def test_not_logged_in(cfg):
    client, tuya = make(cfg)
    tuya.logged_in = False
    assert client.get(f"/tuya/bf1?key={KEY}").status_code == 503


def test_cloud_error(cfg):
    client, tuya = make(cfg)
    tuya.fail = True
    assert client.get(f"/tuya/bf1?key={KEY}").status_code == 502


class FakeImou:
    def __init__(self):
        self.fail = False
        self.asked = []

    async def stream_url(self, device_id, sd=False):
        self.asked.append((device_id, sd))
        if self.fail:
            raise ImouError("boom")
        return f"https://h/{device_id}{'-sd' if sd else ''}.m3u8"


def make_imou(cfg, imou="fake", tuya=None):
    catalog = Catalog(cfg)
    catalog.set_imou([ImouCamera("AB12CD", "Улица", True)])
    fake = FakeImou() if imou == "fake" else imou
    return TestClient(create_internal_app(catalog, tuya, KEY, imou=fake)), fake


def test_imou_ok(cfg):
    client, imou = make_imou(cfg)
    r = client.get(f"/imou/AB12CD?key={KEY}")
    assert r.status_code == 200
    assert r.text == "ffmpeg:https://h/AB12CD.m3u8#input=imou_hls#video=copy#audio=aac"
    assert r.headers["content-type"].startswith("text/plain")
    assert imou.asked == [("AB12CD", False)]
    r = client.get(f"/imou/AB12CD?key={KEY}&sd=1")
    assert r.text == "ffmpeg:https://h/AB12CD-sd.m3u8#input=imou_hls#video=copy#audio=aac"
    assert imou.asked[-1] == ("AB12CD", True)


def test_imou_bad_key(cfg):
    client, _ = make_imou(cfg)
    assert client.get("/imou/AB12CD?key=wrong").status_code == 403
    assert client.get("/imou/AB12CD").status_code == 403


def test_imou_unknown(cfg):
    client, _ = make_imou(cfg)
    assert client.get(f"/imou/ZZZ?key={KEY}").status_code == 404
    assert client.get(f"/imou/ab12cd?key={KEY}").status_code == 404


def test_imou_disabled(cfg):
    client, _ = make_imou(cfg, imou=None)
    assert client.get(f"/imou/AB12CD?key={KEY}").status_code == 404


def test_imou_cloud_error(cfg):
    client, imou = make_imou(cfg)
    imou.fail = True
    r = client.get(f"/imou/AB12CD?key={KEY}")
    assert r.status_code == 502
    assert "boom" not in r.text


def test_tuya_disabled_imou_enabled(cfg):
    catalog = Catalog(cfg)
    catalog.set_tuya([TuyaCamera("bf1", "Прихожая", True)])
    client = TestClient(create_internal_app(catalog, None, KEY, imou=FakeImou()))
    assert client.get(f"/tuya/bf1?key={KEY}").status_code == 404


def test_offline_cameras_not_asked(cfg):
    catalog = Catalog(cfg)
    catalog.set_imou([ImouCamera("AB12CD", "Улица", False)])
    catalog.set_tuya([TuyaCamera("bf1", "Прихожая", False)])
    imou, tuya = FakeImou(), FakeTuya()
    client = TestClient(create_internal_app(catalog, tuya, KEY, imou=imou))
    assert client.get(f"/imou/AB12CD?key={KEY}").status_code == 503
    assert client.get(f"/tuya/bf1?key={KEY}").status_code == 503
    assert imou.asked == []


def test_imou_cloud_rtsp_without_hls_input(cfg):
    class RtspImou(FakeImou):
        async def stream_url(self, device_id, sd=False):
            return f"rtsp://cloud/{device_id}"
    client, _ = make_imou(cfg, imou=RtspImou())
    r = client.get(f"/imou/AB12CD?key={KEY}")
    assert r.text == "ffmpeg:rtsp://cloud/AB12CD#video=copy#audio=aac"


def test_imou_traffic_report_without_names(cfg):
    from streemcam.imou.usage import GB, TrafficMeter, UsageStore
    meter = TrafficMeter(UsageStore(":memory:"), ["Город", "Полт"], lambda d: 1, lambda c: None, 0.25, 1.0)
    meter.set_balance("Полт", 5.0)
    meter.add("X", 2 * GB)
    client = TestClient(create_internal_app(Catalog(cfg), None, KEY, traffic=meter))
    assert client.get("/imou-traffic?key=wrong").status_code == 403
    d = client.get(f"/imou-traffic?key={KEY}").json()
    assert d["price_per_gb"] == 0.25
    assert d["accounts"][1] == {"n": 2, "today_gb": 2.0, "month_gb": 2.0, "usd": 4.5, "day_usd": 0.5}
    assert d["accounts"][0]["usd"] is None
    assert "Полт" not in str(d)
    assert TestClient(create_internal_app(Catalog(cfg), None, KEY)).get(f"/imou-traffic?key={KEY}").status_code == 404
