import asyncio

import pytest

from streemcam.app import (alert_text, build_imou, make_tg_bot, needs_internal_api, parse_listen,
                           recording_config_warnings, supervise, sync_forever)
from streemcam.catalog import Catalog
from streemcam.imou.service import ImouService


def test_make_tg_bot_returns_none_for_invalid_token(caplog):
    with caplog.at_level("ERROR"):
        bot = make_tg_bot("bad-token")
    assert bot is None
    assert "telegram" in caplog.text.lower()


def test_make_tg_bot_returns_bot_for_valid_token():
    bot = make_tg_bot("123456:TEST-TOKEN-abcdefghij")
    assert bot is not None


def test_alert_text(cfg):
    catalog = Catalog(cfg)
    assert alert_text(catalog, cfg, "yard", False) == "⚠️ Камера «Двор» офлайн больше 5 мин."
    assert alert_text(catalog, cfg, "yard", True) == "✅ Камера «Двор» снова онлайн."


async def test_supervise_restarts_after_crash():
    calls = []

    async def factory():
        calls.append(1)
        if len(calls) < 3:
            raise RuntimeError("boom")
        await asyncio.Event().wait()  # третий запуск «живёт»

    task = asyncio.create_task(supervise("x", factory, base_delay=0, max_delay=0))
    for _ in range(50):
        await asyncio.sleep(0)
        if len(calls) == 3:
            break
    assert len(calls) == 3
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


def test_recording_config_warnings_flags_relative_path_and_localhost_rtsp(make_cfg, tmp_path):
    cfg = make_cfg(recording={"enabled": True, "path": "recordings",
                              "rtsp_url": "rtsp://127.0.0.1:8554"})
    warnings = recording_config_warnings(cfg)
    assert any("recording.path" in w for w in warnings)
    assert any("rtsp_url" in w for w in warnings)

    cfg2 = make_cfg(recording={"enabled": True, "path": str(tmp_path), "rtsp_url": "rtsp://localhost:8554"})
    warnings2 = recording_config_warnings(cfg2)
    assert not any("recording.path" in w for w in warnings2)
    assert any("rtsp_url" in w for w in warnings2)


def test_recording_config_warnings_none_when_correct(make_cfg, tmp_path):
    cfg = make_cfg(recording={"enabled": True, "path": str(tmp_path), "rtsp_url": "rtsp://go2rtc:8554"})
    assert recording_config_warnings(cfg) == []


def test_parse_listen():
    assert parse_listen("127.0.0.1:8081") == ("127.0.0.1", 8081)
    assert parse_listen("0.0.0.0:8081") == ("0.0.0.0", 8081)
    assert parse_listen(":8081") == ("0.0.0.0", 8081)


async def test_sync_forever_repeats():
    class S:
        n = 0

        async def sync(self):
            S.n += 1

    task = asyncio.create_task(sync_forever(S(), 0))
    for _ in range(20):
        await asyncio.sleep(0)
    task.cancel()
    assert S.n >= 2


async def test_cleanup_forever_calls_cleanup(make_cfg, tmp_path):
    from datetime import datetime, timezone
    from streemcam.app import cleanup_forever

    cfg = make_cfg(recording={"enabled": True, "path": str(tmp_path), "retention_days": 3, "min_free_gb": 1})
    calls = []

    class A:
        def cleanup(self, today, retention_days, min_free_gb):
            calls.append((today.isoformat(), retention_days, min_free_gb))
            return []

    task = asyncio.create_task(cleanup_forever(
        A(), cfg, 0, now=lambda: datetime(2026, 9, 25, 22, 0, tzinfo=timezone.utc)))
    for _ in range(50):
        await asyncio.sleep(0)
        if len(calls) >= 2:
            break
    task.cancel()
    assert calls[0] == ("2026-09-26", 3, 1)   # 22:00 UTC = 01:00 MSK следующего дня


def test_build_imou_disabled(cfg):
    assert build_imou(cfg, Catalog(cfg), sync=None, on_alert=None) is None


def test_build_imou_enabled(make_cfg):
    c = make_cfg(imou={"enabled": True, "app_id": "APP", "app_secret": "SECRET",
                       "api_url": "https://openapi-fk.easy4ip.com/openapi"}, internal_key="k" * 20)
    svc = build_imou(c, Catalog(c), sync=None, on_alert=None)
    assert isinstance(svc, ImouService)
    assert svc.client.api_url == "https://openapi-fk.easy4ip.com/openapi"


def test_build_imou_extra_accounts(make_cfg):
    from streemcam.imou.multi import MultiImouClient
    c = make_cfg(imou={"enabled": True, "app_id": "APP", "app_secret": "SECRET", "accounts": [
        {"app_id": "", "app_secret": ""},  # ключи владельца ещё не заданы в .env
        {"app_id": "APP2", "app_secret": "S2", "home": "Дача"}]}, internal_key="k" * 20)
    client = build_imou(c, Catalog(c), sync=None, on_alert=None).client
    assert isinstance(client, MultiImouClient)
    assert [home for _, home in client._accounts] == [None, "Дача"]
    assert client._accounts[1][0].api_url == "https://openapi.easy4ip.com/openapi"


def test_build_imou_accounts_without_keys_are_ignored(make_cfg):
    c = make_cfg(imou={"enabled": True, "app_id": "APP", "app_secret": "SECRET",
                       "accounts": [{"app_id": "", "app_secret": ""}]}, internal_key="k" * 20)
    assert not hasattr(build_imou(c, Catalog(c), sync=None, on_alert=None).client, "_accounts")


def test_needs_internal_api(make_cfg):
    key = {"internal_key": "k" * 20}
    assert needs_internal_api(make_cfg()) is False
    assert needs_internal_api(make_cfg(tuya={"enabled": True}, **key)) is True
    assert needs_internal_api(make_cfg(imou={"enabled": True, "app_id": "a", "app_secret": "s"}, **key)) is True


def test_imou_account_names(cfg):
    from streemcam.app import imou_account_names
    from streemcam.config import ImouAccount
    imou = cfg.imou.model_copy(update={"home": "Город", "accounts": [
        ImouAccount(app_id="a", app_secret="b", home="Полт"), ImouAccount(), ImouAccount(app_id="c", app_secret="d")]})
    assert imou_account_names(cfg.model_copy(update={"imou": imou})) == ["Город", "Полт", "аккаунт 3"]
    assert imou_account_names(cfg) == ["основной"]
