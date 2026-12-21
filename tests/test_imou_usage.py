import asyncio

from streemcam.imou.usage import GB, TrafficMeter, UsageStore, format_report

DAY = 86400
T0 = 1_766_000_000.0  # 2025-12-17 ~21:33 Kyiv


class Clock:
    def __init__(self, t=T0):
        self.t = t

    def __call__(self):
        return self.t


def make(alerts=None, clock=None):
    devices = {"imou_aaa": "AAA", "imou_bbb": "BBB"}
    accounts = {"AAA": 0, "BBB": 1}

    async def on_alert(text):
        alerts.append(text)

    return TrafficMeter(UsageStore(":memory:"), ["Город", "Полт"], lambda d: accounts.get(d, 0), devices.get,
                        price_per_gb=0.25, low_usd=1.0, on_alert=on_alert if alerts is not None else None,
                        clock=clock or Clock())


def streams(**recv):
    """recv: имя_потока=байты (в имени ~ заменена на __)."""
    return {name.replace("__", "~"): {"producers": [{"id": 1, "bytes_recv": n}]} for name, n in recv.items()}


def by_account(meter):
    return {it["account"]: it for it in meter.report()}


def test_go2rtc_deltas_counted_per_account():
    m = make()
    m.add_go2rtc(streams(imou_aaa=100, imou_aaa__rec=50, imou_bbb=10))
    m.add_go2rtc(streams(imou_aaa=300, imou_aaa__rec=50, imou_bbb=40))
    m.flush()
    r = by_account(m)
    assert r["Город"]["today_gb"] * GB == 350
    assert r["Полт"]["today_gb"] * GB == 40


def test_counter_reset_counts_new_value_whole():
    m = make()
    m.add_go2rtc(streams(imou_aaa=1000))
    m.add_go2rtc(streams(imou_aaa=200))  # источник переподключился
    m.flush()
    assert by_account(m)["Город"]["today_gb"] * GB == 1200


def test_ignores_compat_unknown_and_other_streams():
    m = make()
    m.add_go2rtc(streams(imou_aaa__h264=500, imou_zzz=500, tuya_x=500, cam1=500))
    m.add_go2rtc({"imou_aaa": {"producers": [{"url": "x"}]}, "imou_bbb": None})
    m.flush()
    assert all(it["today_gb"] == 0 for it in m.report())


def test_browser_reports_and_pending_in_report():
    m = make()
    m.add("BBB", 2 * GB)
    m.add("BBB", -5)
    assert by_account(m)["Полт"]["today_gb"] == 2  # ещё не записано в базу, но уже в отчёте


def test_balance_estimate_decreases_with_traffic():
    m = make()
    m.add("BBB", 4 * GB)  # трафик до того, как задан баланс, не вычитается
    m.set_balance("Полт", 5.34)
    m.add("BBB", 2 * GB)
    r = by_account(m)["Полт"]
    assert abs(r["usd"] - (5.34 - 0.5)) < 1e-9
    assert by_account(m)["Город"]["usd"] is None


def test_day_usd_uses_days_with_data():
    clock = Clock()
    m = make(clock=clock)
    m.add("AAA", 4 * GB)
    m.flush()
    clock.t += DAY
    m.add("AAA", 8 * GB)
    m.flush()
    assert abs(by_account(m)["Город"]["day_usd"] - 6 * 0.25) < 1e-9


def test_low_balance_alert_once_until_reset():
    alerts = []
    m = make(alerts)
    m.set_balance("Полт", 1.5)
    m.add("BBB", 1 * GB)
    m.flush()
    asyncio.run(m.check_low())  # $1.25, но расход $0.25/день: хватит на 5 дней — рано
    assert alerts == []
    m.add("BBB", 2 * GB)
    m.flush()
    asyncio.run(m.check_low())  # $0.75 < $1
    asyncio.run(m.check_low())
    assert len(alerts) == 1 and "Полт" in alerts[0] and "$0.75" in alerts[0]
    m.set_balance("Полт", 10)
    m.add("BBB", 37 * GB)
    m.flush()
    asyncio.run(m.check_low())  # $0.75 снова мало после пополнения — предупреждаем опять
    assert len(alerts) == 2


def test_find_account():
    m = make()
    assert m.find_account("2") == "Полт"
    assert m.find_account("полт") == "Полт"
    assert m.find_account("3") is None
    assert m.find_account("Дача") is None


def test_format_report():
    m = make()
    m.set_balance("Полт", 5.0)
    m.add("BBB", 4 * GB)
    m.flush()
    text = format_report(m.report(), 0.25)
    assert "2. Полт: сегодня 4.00 ГБ" in text
    assert "баланс ≈ $4.00" in text and "хватит примерно на 4 дн." in text
    assert "1. Город" in text and "баланс не задан" in text


def test_homes_and_find_by_home():
    m = TrafficMeter(UsageStore(":memory:"), ["основной", "аккаунт 2"], {"A": 0, "B": 1, "C": 1}.get,
                     lambda c: None, 0.25, 1.0,
                     cameras=lambda: [("A", "Город"), ("B", "Полт"), ("C", "Полт"), ("A", "Смесь"), ("B", "Смесь"),
                                      ("C", None)])
    assert m.homes() == {"Город": "основной", "Полт": "аккаунт 2"}
    assert m.find_account("полт") == "аккаунт 2"
    assert m.find_account("Смесь") is None
    m.set_balance("аккаунт 2", 3)
    assert "2. аккаунт 2 (Полт): сегодня" in format_report(m.report(), 0.25, m.homes())


def test_set_balance_notifies():
    seen = []
    m = make()
    m._on_balance_set = seen.append
    m.set_balance("Полт", 5.0)
    assert seen == ["Полт"]
