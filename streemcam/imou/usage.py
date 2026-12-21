"""Счётчик трафика облака Imou и примерный баланс аккаунтов в $.

Облако Imou берёт деньги за трафик видео (за ГБ), а баланс через API не отдаёт. Поэтому считаем трафик сами:
- go2rtc: сколько байт получили потоки imou_<id> (живое видео, снимки) и imou_<id>~rec (запись);
- сайт: браузер играет HLS облака напрямую и сообщает, сколько скачал (POST /api/live/{id}).
Админ задаёт баланс из консоли Imou командой /balance, дальше баланс уменьшается на трафик × цена за ГБ.
Это оценка: Safari со своим плеером HLS не сообщает объём, а облако может считать трафик чуть иначе."""
import asyncio
import logging
import re
import sqlite3
import time
from collections.abc import Awaitable, Callable
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx

log = logging.getLogger(__name__)

GB = 1_000_000_000
POLL_SECONDS = 30
FLUSH_SECONDS = 300
# один отчёт браузера: за 30 с даже HD не наберёт столько; больше — ошибка или подделка
MAX_REPORT_BYTES = 100_000_000
CLOUD_STREAM = re.compile(r"imou_([a-z0-9]+)(~rec)?")

SCHEMA = """
CREATE TABLE IF NOT EXISTS imou_traffic (
    account TEXT NOT NULL,
    day TEXT NOT NULL,
    bytes INTEGER NOT NULL,
    PRIMARY KEY (account, day)
);
CREATE TABLE IF NOT EXISTS imou_balance (
    account TEXT PRIMARY KEY,
    usd REAL NOT NULL,
    total_at_set INTEGER NOT NULL,
    set_at REAL NOT NULL,
    alerted INTEGER NOT NULL DEFAULT 0
);
"""


class UsageStore:
    def __init__(self, path: str):
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._db.executescript(SCHEMA)

    def add(self, account: str, day: str, nbytes: int) -> None:
        self._db.execute(
            "INSERT INTO imou_traffic (account, day, bytes) VALUES (?, ?, ?) "
            "ON CONFLICT (account, day) DO UPDATE SET bytes = bytes + excluded.bytes", (account, day, nbytes))

    def total(self, account: str) -> int:
        return self._db.execute("SELECT COALESCE(SUM(bytes), 0) FROM imou_traffic WHERE account = ?",
                                (account,)).fetchone()[0]

    def day(self, account: str, day: str) -> int:
        row = self._db.execute("SELECT bytes FROM imou_traffic WHERE account = ? AND day = ?",
                               (account, day)).fetchone()
        return row[0] if row else 0

    def since(self, account: str, first_day: str) -> int:
        return self._db.execute("SELECT COALESCE(SUM(bytes), 0) FROM imou_traffic WHERE account = ? AND day >= ?",
                                (account, first_day)).fetchone()[0]

    def days(self, account: str, first_day: str) -> int:
        return self._db.execute("SELECT COUNT(*) FROM imou_traffic WHERE account = ? AND day >= ?",
                                (account, first_day)).fetchone()[0]

    def set_balance(self, account: str, usd: float, total: int) -> None:
        self._db.execute("INSERT OR REPLACE INTO imou_balance (account, usd, total_at_set, set_at, alerted) "
                         "VALUES (?, ?, ?, ?, 0)", (account, usd, total, time.time()))

    def balance(self, account: str) -> tuple[float, int, float, bool] | None:
        row = self._db.execute("SELECT usd, total_at_set, set_at, alerted FROM imou_balance WHERE account = ?",
                               (account,)).fetchone()
        return (row[0], row[1], row[2], bool(row[3])) if row else None

    def mark_alerted(self, account: str) -> None:
        self._db.execute("UPDATE imou_balance SET alerted = 1 WHERE account = ?", (account,))


class TrafficMeter:
    """accounts — имена аккаунтов по порядку (как в конфиге), account_of — device_id → номер аккаунта."""

    def __init__(self, store: UsageStore, accounts: list[str], account_of: Callable[[str], int],
                 device_of: Callable[[str], str | None], price_per_gb: float, low_usd: float,
                 timezone: str = "Europe/Kyiv", on_alert: Callable[[str], Awaitable[None]] | None = None,
                 clock=time.time, cameras: Callable[[], list[tuple[str, str | None]]] | None = None,
                 on_balance_set: Callable[[str], None] | None = None):
        self.store = store
        self.accounts = accounts
        self._account_of = account_of
        self._device_of = device_of
        self.price = price_per_gb
        self.low_usd = low_usd
        self._tz = ZoneInfo(timezone)
        self._on_alert = on_alert
        self._clock = clock
        self._cameras = cameras or (lambda: [])  # [(device_id, дом камеры на сайте)]
        self._on_balance_set = on_balance_set  # баланс задают после пополнения: сбросить адреса потоков
        self._pending: dict[str, int] = {}
        self._seen: dict[tuple, int] = {}
        self._last_flush = clock()

    def _today(self) -> str:
        return datetime.fromtimestamp(self._clock(), self._tz).date().isoformat()

    def account_name(self, device_id: str) -> str:
        i = self._account_of(device_id)
        return self.accounts[i] if 0 <= i < len(self.accounts) else self.accounts[0]

    def add(self, device_id: str, nbytes: int) -> None:
        if nbytes <= 0:
            return
        name = self.account_name(device_id)
        self._pending[name] = self._pending.get(name, 0) + nbytes

    def add_go2rtc(self, streams: dict) -> None:
        """Ответ go2rtc /api/streams: прибавляет байты, полученные потоками облака с прошлого опроса.
        Счётчик у источника обнуляется при переподключении — тогда считаем его значение целиком."""
        seen: dict[tuple, int] = {}
        for name, info in (streams or {}).items():
            m = CLOUD_STREAM.fullmatch(name)
            if not m or not isinstance(info, dict):
                continue
            device_id = self._device_of("imou_" + m.group(1))
            if device_id is None:
                continue
            for i, prod in enumerate(info.get("producers") or []):
                if not isinstance(prod, dict):
                    continue
                recv = prod.get("bytes_recv", prod.get("recv", 0))
                if not isinstance(recv, int) or recv <= 0:
                    continue
                key = (name, prod.get("id", i), prod.get("created_at") or prod.get("start"))
                seen[key] = recv
                before = self._seen.get(key, 0)
                self.add(device_id, recv - before if recv >= before else recv)
        self._seen = seen

    def flush(self) -> None:
        day = self._today()
        for name, n in self._pending.items():
            self.store.add(name, day, n)
        self._pending.clear()
        self._last_flush = self._clock()

    def report(self) -> list[dict]:
        """Для каждого аккаунта: трафик за сегодня и за 30 дней (ГБ), оценка баланса ($) или None."""
        today = self._today()
        month_ago = datetime.fromtimestamp(self._clock() - 29 * 86400, self._tz).date().isoformat()
        out = []
        for name in dict.fromkeys(self.accounts):
            pending = self._pending.get(name, 0)
            total = self.store.total(name) + pending
            item = {"account": name, "today_gb": (self.store.day(name, today) + pending) / GB,
                    "month_gb": (self.store.since(name, month_ago) + pending) / GB, "usd": None, "set_at": None}
            # средний расход в день по дням, за которые есть счёт (в первые дни счёта — по ним)
            item["day_usd"] = item["month_gb"] / max(1, self.store.days(name, month_ago)) * self.price
            bal = self.store.balance(name)
            if bal is not None:
                usd, total_at_set, set_at, _ = bal
                item["usd"] = usd - (total - total_at_set) / GB * self.price
                item["set_at"] = set_at
            out.append(item)
        return out

    def homes(self) -> dict[str, str]:
        """Дом на сайте → аккаунт, если все камеры дома из одного аккаунта (баланс показывается под домом)."""
        found: dict[str, set[str]] = {}
        for device_id, home in self._cameras():
            if home:
                found.setdefault(home, set()).add(self.account_name(device_id))
        return {home: next(iter(acc)) for home, acc in found.items() if len(acc) == 1}

    def find_account(self, query: str) -> str | None:
        """Номер аккаунта (как в /balance), его имя или дом на сайте, все камеры которого из этого аккаунта."""
        q = query.strip().casefold()
        names = list(dict.fromkeys(self.accounts))
        if q.isdigit() and 1 <= int(q) <= len(names):
            return names[int(q) - 1]
        by_name = next((n for n in names if n.casefold() == q), None)
        if by_name is not None:
            return by_name
        return next((acc for home, acc in self.homes().items() if home.casefold() == q), None)

    def set_balance(self, account: str, usd: float) -> None:
        self.flush()
        self.store.set_balance(account, usd, self.store.total(account))
        if self._on_balance_set is not None:
            self._on_balance_set(account)

    async def check_low(self) -> None:
        for item in self.report():
            # мало: меньше порога или меньше чем на два дня при текущем расходе
            if item["usd"] is None or item["usd"] >= max(self.low_usd, 2 * item["day_usd"]):
                continue
            bal = self.store.balance(item["account"])
            if bal is None or bal[3]:
                continue
            self.store.mark_alerted(item["account"])
            if self._on_alert is not None:
                await self._on_alert(
                    f"⚠️ Imou, аккаунт «{item['account']}»: по оценке на балансе осталось ${item['usd']:.2f}. "
                    f"Пополните баланс и задайте его командой /balance {item['account']} <сумма>.")

    async def run(self, http: httpx.AsyncClient, go2rtc_url: str) -> None:
        try:
            await self._loop(http, go2rtc_url)
        finally:
            self.flush()  # остановка (выкладка) — не терять накопленное

    async def _loop(self, http: httpx.AsyncClient, go2rtc_url: str) -> None:
        while True:
            try:
                r = await http.get(f"{go2rtc_url}/api/streams", timeout=10)
                r.raise_for_status()
                self.add_go2rtc(r.json())
            except (httpx.HTTPError, ValueError) as e:
                log.info("imou traffic: go2rtc streams unavailable: %s", e)
            if self._clock() - self._last_flush >= FLUSH_SECONDS:
                self.flush()
                await self.check_low()
            await asyncio.sleep(POLL_SECONDS)


def format_report(items: list[dict], price: float, homes: dict[str, str] | None = None, admin: bool = True) -> str:
    lines = [f"Трафик облака Imou (цена ${price:g}/ГБ):"]
    for i, it in enumerate(items, 1):
        own = sorted(h for h, acc in (homes or {}).items() if acc == it["account"] and h != it["account"])
        label = it["account"] + (f" ({', '.join(own)})" if own else "")
        line = f"{i}. {label}: сегодня {it['today_gb']:.2f} ГБ, за 30 дней {it['month_gb']:.1f} ГБ"
        if it["usd"] is not None:
            line += f", баланс ≈ ${it['usd']:.2f}"
            if it["day_usd"] > 0 and it["usd"] > 0:
                line += f" (≈ ${it['day_usd']:.2f} в день, хватит примерно на {it['usd'] / it['day_usd']:.0f} дн.)"
        else:
            line += ", баланс не задан"
        lines.append(line)
    if admin:
        lines.append("Задать баланс из консоли Imou: /balance <номер или имя> <сумма в $>")
    return "\n".join(lines)


def format_balances(items: list[dict], homes: dict[str, str] | None = None) -> str:
    """Коротко для бота: «Полт: $5.31, хватит на ~20 дн.» — строка на аккаунт."""
    lines = []
    for it in items:
        own = sorted(h for h, acc in (homes or {}).items() if acc == it["account"])
        label = ", ".join(own) or it["account"]
        if it["usd"] is None:
            lines.append(f"{label}: баланс не задан")
            continue
        line = f"{label}: ${it['usd']:.2f}"
        if it["day_usd"] > 0:
            line += f", хватит на ~{max(it['usd'], 0) / it['day_usd']:.0f} дн."
        lines.append(line)
    return "\n".join(lines) or "Аккаунтов Imou нет"
