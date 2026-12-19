from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram.filters import CommandObject

from streemcam.access import Access
from streemcam.db import Store
from streemcam.imou.usage import GB, TrafficMeter, UsageStore
from streemcam.streams import StreamRegistry
from streemcam.tg.bot import TgHandlers


def make_msg(user_id=1):
    msg = MagicMock()
    msg.from_user.id = user_id
    msg.answer = AsyncMock()
    return msg


def texts(msg):
    return [c.args[0] for c in msg.answer.call_args_list]


def cmd(args=None):
    return CommandObject(prefix="/", command="balance", args=args)


@pytest.fixture
def access(cfg):
    return Access(cfg, Store(":memory:"), StreamRegistry(4))


@pytest.fixture
def meter():
    m = TrafficMeter(UsageStore(":memory:"), ["Город", "Полт"], lambda d: 1, lambda c: None, 0.25, 1.0)
    m.add("X", 2 * GB)
    return m


async def test_balance_report_and_set(cfg, access, meter):
    h = TgHandlers(cfg, access, "https://t.me/bot/cams", traffic=meter)
    msg = make_msg()
    await h.balance(msg, cmd())
    assert "2. Полт: сегодня 2.00 ГБ" in texts(msg)[0] and "баланс не задан" in texts(msg)[0]
    msg = make_msg()
    await h.balance(msg, cmd("Полт 5,34"))
    assert texts(msg)[0] == "Баланс аккаунта «Полт»: $5.34. Дальше он уменьшается на трафик."
    meter.add("X", 1 * GB)
    msg = make_msg()
    await h.balance(msg, cmd())
    assert "баланс ≈ $5.09" in texts(msg)[0]


@pytest.mark.parametrize("args", ["5.34", "Дача 5", "Полт много", "Полт -1"])
async def test_balance_bad_args(cfg, access, meter, args):
    h = TgHandlers(cfg, access, "https://t.me/bot/cams", traffic=meter)
    msg = make_msg()
    await h.balance(msg, cmd(args))
    assert texts(msg)[0].startswith("Использование: /balance")
    assert meter.store.balance("Полт") is None


async def test_balance_non_admin_and_disabled(cfg, access, meter):
    msg = make_msg(user_id=999)
    await TgHandlers(cfg, access, "https://t.me/bot/cams", traffic=meter).balance(msg, cmd("Полт 5"))
    assert meter.store.balance("Полт") is None
    msg = make_msg()
    await TgHandlers(cfg, access, "https://t.me/bot/cams").balance(msg, cmd())
    assert "не считается" in texts(msg)[0]


async def test_balances_button_for_allowed_users_without_admin_hint(cfg, access, meter):
    from streemcam.identity import Identity
    h = TgHandlers(cfg, access, "https://t.me/bot/cams", traffic=meter)
    access.allow(Identity("tg", 555), by=Identity("tg", 1))
    msg = make_msg(user_id=555)
    await h.balances(msg)
    assert "2. Полт: сегодня 2.00 ГБ" in texts(msg)[0] and "/balance" not in texts(msg)[0]
    msg = make_msg(user_id=555)
    await h.balance(msg, cmd())  # /balance без суммы — тоже можно
    assert "Полт" in texts(msg)[0]
    msg = make_msg(user_id=777)
    await h.balances(msg)
    assert texts(msg)[0].startswith("Нет доступа")
