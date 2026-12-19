import logging

from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import Command, CommandObject
from aiogram.types import (BufferedInputFile, InlineKeyboardButton, InlineKeyboardMarkup, KeyboardButton, Message,
                           ReplyKeyboardMarkup, WebAppInfo)

from ..access import Access
from ..admin import USAGE, format_users, parse_target
from ..catalog import CameraInfo
from ..config import Config
from ..identity import Identity
from ..imou.usage import format_report
from ..tuya.models import TuyaLoginError
from ..tuya.qr import qr_png

log = logging.getLogger(__name__)

BUTTON_TEXT = "📹 Камеры"
BALANCE_BUTTON = "💰 Балансы"
# постоянные кнопки внизу чата (только в личке). «Камеры» — обычная кнопка: бот отвечает кнопкой мини-приложения,
# потому что мини-приложение, открытое кнопкой клавиатуры, не получает данных входа Telegram
KEYBOARD = ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text=BUTTON_TEXT), KeyboardButton(text=BALANCE_BUTTON)]],
                               resize_keyboard=True, is_persistent=True)
WEB_LOGIN_PREFIX = "login_"  # /start login_<код> — вход на сайт из приложения Telegram

TUYA_USAGE = ("Использование: /tuya_login <код пользователя>. Код — в приложении Smart Life/Tuya Smart: "
              "«Я» → ⚙ Настройки → «Аккаунт и безопасность» → «Код пользователя».")
TUYA_QR_CAPTION = ("Откройте Smart Life → «+» (или значок сканера) → отсканируйте этот код и подтвердите вход. "
                   "Жду 2 минуты.")


def format_tuya_cameras(cams: list[CameraInfo]) -> str:
    if not cams:
        return "Камер Tuya не найдено."
    lines = [f"• {c.name} ({c.id}) — {'онлайн' if c.online else 'офлайн'}" for c in cams]
    return f"Камеры Tuya ({len(cams)}):\n" + "\n".join(lines)


class TgHandlers:
    def __init__(self, cfg: Config, access: Access, mini_app_link: str, tuya=None, traffic=None):
        self.cfg = cfg
        self.access = access
        self.mini_app_link = mini_app_link
        self.tuya = tuya
        self.traffic = traffic

    @staticmethod
    def _ident(message: Message) -> Identity | None:
        return Identity("tg", message.from_user.id) if message.from_user else None

    def _link_markup(self) -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text=BUTTON_TEXT, url=self.mini_app_link)]])

    async def cams(self, message: Message, command: CommandObject | None = None) -> None:
        ident = self._ident(message)
        if ident is None:
            return
        args = (command.args or "") if command is not None else ""
        if args.startswith(WEB_LOGIN_PREFIX):
            await self._web_login(message, ident, args[len(WEB_LOGIN_PREFIX):])
            return
        if not self.access.is_allowed(ident):
            await message.answer(f"Нет доступа. Ваш ID: {ident.user_id} — передайте его администратору.")
            return
        if message.chat.type == "private":
            markup = InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text=BUTTON_TEXT, web_app=WebAppInfo(url=self.cfg.public_url))]])
        else:
            markup = self._link_markup()
        await message.answer("Нажмите, чтобы открыть камеры:", reply_markup=markup)
        if message.chat.type == "private" and command is not None and command.command == "start":
            await message.answer(f"Кнопки «{BUTTON_TEXT}» и «{BALANCE_BUTTON}» — внизу чата.", reply_markup=KEYBOARD)

    async def balances(self, message: Message) -> None:
        """Кнопка «Балансы»: трафик облака Imou и оценка баланса — всем, у кого есть доступ."""
        ident = self._ident(message)
        if ident is None:
            return
        if not self.access.is_allowed(ident):
            await message.answer(f"Нет доступа. Ваш ID: {ident.user_id} — передайте его администратору.")
            return
        if self.traffic is None:
            await message.answer("Баланс облака Imou не считается (imou.enabled выключен).")
            return
        await message.answer(format_report(self.traffic.report(), self.traffic.price, self.traffic.homes(),
                                           admin=self.access.is_admin(ident)))

    async def _web_login(self, message: Message, ident: Identity, code: str) -> None:
        if not self.access.is_allowed(ident):
            await message.answer(f"Нет доступа. Ваш ID: {ident.user_id} — передайте его администратору.")
            return
        if self.access.confirm_web_login(code, ident):
            await message.answer("✅ Вход на сайт подтверждён. Вернитесь в браузер.")
        else:
            await message.answer("Код входа устарел. Нажмите «Войти через Telegram» на сайте ещё раз.")

    async def web(self, message: Message) -> None:
        """Одноразовая ссылка на сайт в браузере — вход без кнопки Telegram на сайте."""
        ident = self._ident(message)
        if ident is None:
            return
        if not self.access.is_allowed(ident):
            await message.answer(f"Нет доступа. Ваш ID: {ident.user_id} — передайте его администратору.")
            return
        if message.chat.type != "private":
            await message.answer("Напишите /web боту в личные сообщения: ссылка одноразовая и личная.")
            return
        url = f"{self.cfg.public_url.rstrip('/')}/web?t={self.access.issue_link_token(ident)}"
        markup = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="Открыть сайт", url=url)]])
        await message.answer(f"Ссылка для входа на сайт в браузере. Она одноразовая и действует "
                             f"{self.cfg.token_ttl_minutes} мин.", reply_markup=markup)

    async def _require_admin(self, message: Message) -> Identity | None:
        ident = self._ident(message)
        if ident is None or not self.access.is_admin(ident):
            await message.answer("Команда только для администраторов.")
            return None
        return ident

    @staticmethod
    def _target(message: Message, command: CommandObject) -> Identity:
        if command.args:
            return parse_target(command.args, "tg")
        reply = message.reply_to_message
        if reply is not None and reply.from_user is not None:
            return Identity("tg", reply.from_user.id)
        raise ValueError("no target")

    async def allow(self, message: Message, command: CommandObject) -> None:
        admin = await self._require_admin(message)
        if admin is None:
            return
        try:
            target = self._target(message, command)
        except ValueError:
            await message.answer(USAGE)
            return
        added = self.access.allow(target, by=admin)
        await message.answer(f"✅ {target} добавлен." if added else f"{target} уже в списке.")

    async def deny(self, message: Message, command: CommandObject) -> None:
        admin = await self._require_admin(message)
        if admin is None:
            return
        try:
            target = self._target(message, command)
        except ValueError:
            await message.answer(USAGE)
            return
        removed = await self.access.deny(target)
        await message.answer(f"🚫 {target} удалён." if removed else f"{target} не было в списке.")

    async def users(self, message: Message) -> None:
        if await self._require_admin(message) is None:
            return
        await message.answer(format_users(self.access.list_allowed()))

    async def post_channel(self, message: Message) -> None:
        if await self._require_admin(message) is None:
            return
        channel = self.cfg.telegram.channel_id
        if channel is None:
            await message.answer("telegram.channel_id не задан в конфиге.")
            return
        await message.bot.send_message(
            channel, "📹 Камеры онлайн. Нажмите кнопку, чтобы смотреть.", reply_markup=self._link_markup())
        await message.answer("Опубликовано. Закрепите пост в канале.")

    async def _require_tuya_admin(self, message: Message) -> bool:
        if await self._require_admin(message) is None:
            return False
        if self.tuya is None:
            await message.answer("Интеграция Tuya отключена в конфиге (tuya.enabled).")
            return False
        return True

    async def tuya_login(self, message: Message, command: CommandObject) -> None:
        if not await self._require_tuya_admin(message):
            return
        code = (command.args or "").strip()
        if not code:
            await message.answer(TUYA_USAGE)
            return
        try:
            session = await self.tuya.start_login(code)
        except TuyaLoginError as e:
            await message.answer(f"Не удалось начать вход в Tuya: {e}")
            return
        except Exception as e:
            log.warning("tuya start_login failed: %s", e)
            await message.answer(f"Не удалось начать вход в Tuya: {e}")
            return
        await message.answer_photo(BufferedInputFile(qr_png(session.qr_payload), "tuya-login.png"),
                                   caption=TUYA_QR_CAPTION)
        if not await self.tuya.wait_login(session):
            await message.answer("Вход не подтверждён (истекло время или начата новая попытка). "
                                 "Повторите /tuya_login <код пользователя>.")
            return
        cams = self.tuya.cameras()
        if not cams:
            await message.answer("✅ Вход в Tuya выполнен, но список камер пока не получен — "
                                 "проверьте /tuya_status через минуту.")
            return
        await message.answer("✅ Вход в Tuya выполнен.\n" + format_tuya_cameras(cams))

    async def tuya_status(self, message: Message) -> None:
        if not await self._require_tuya_admin(message):
            return
        if not self.tuya.logged_in:
            await message.answer("Вход в Tuya не выполнен. " + TUYA_USAGE)
            return
        lines = ["Вход в Tuya выполнен."]
        uid = self.tuya.account_uid()
        if uid:
            lines.append(f"Аккаунт: {uid}")
        lines.append(format_tuya_cameras(self.tuya.cameras()))
        await message.answer("\n".join(lines))

    async def tuya_logout(self, message: Message) -> None:
        if not await self._require_tuya_admin(message):
            return
        await self.tuya.logout()
        await message.answer("Выход из Tuya выполнен, камеры Tuya убраны из списка.")

    async def balance(self, message: Message, command: CommandObject) -> None:
        """/balance — трафик облака Imou и оценка баланса (всем с доступом);
        /balance <номер, имя или дом> <сумма> — задать баланс (админ)."""
        args = (command.args or "").split()
        if not args:
            await self.balances(message)
            return
        if await self._require_admin(message) is None:
            return
        if self.traffic is None:
            await message.answer("Интеграция Imou отключена в конфиге (imou.enabled).")
            return
        if args:
            try:
                usd = float(args[-1].replace(",", ".").lstrip("$"))
            except ValueError:
                usd = None
            account = self.traffic.find_account(" ".join(args[:-1])) if len(args) >= 2 else None
            if usd is None or usd < 0 or account is None:
                await message.answer("Использование: /balance <номер или имя аккаунта> <сумма в $>, "
                                     "например /balance 1 5.34. Номера и имена — в /balance без аргументов.")
                return
            self.traffic.set_balance(account, usd)
            await message.answer(f"Баланс аккаунта «{account}»: ${usd:.2f}. Дальше он уменьшается на трафик.")
        await message.answer(format_report(self.traffic.report(), self.traffic.price, self.traffic.homes()))


def build_router(h: TgHandlers) -> Router:
    router = Router()
    router.message.register(h.cams, Command("start", "cams"))
    router.message.register(h.web, Command("web"))
    router.message.register(h.allow, Command("allow"))
    router.message.register(h.deny, Command("deny"))
    router.message.register(h.users, Command("users"))
    router.message.register(h.post_channel, Command("post_channel"))
    router.message.register(h.tuya_login, Command("tuya_login"))
    router.message.register(h.tuya_status, Command("tuya_status"))
    router.message.register(h.tuya_logout, Command("tuya_logout"))
    router.message.register(h.balance, Command("balance"))
    router.message.register(h.cams, F.text == BUTTON_TEXT)
    router.message.register(h.balances, F.text == BALANCE_BUTTON)
    return router


async def notify_admins(bot: Bot, cfg: Config, text: str) -> None:
    for uid in cfg.admins.telegram:
        try:
            await bot.send_message(uid, text)
        except Exception as e:
            log.warning("cannot notify admin %s: %s", uid, e)


async def run_telegram(bot: Bot, cfg: Config, access: Access, tuya=None, traffic=None) -> None:
    me = await bot.get_me()
    link = f"https://t.me/{me.username}/{cfg.telegram.mini_app_short_name}"
    dp = Dispatcher()
    dp.include_router(build_router(TgHandlers(cfg, access, link, tuya=tuya, traffic=traffic)))
    log.info("telegram bot @%s started", me.username)
    await dp.start_polling(bot, handle_signals=False, close_bot_session=False)
