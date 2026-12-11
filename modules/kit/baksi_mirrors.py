"""Зеркала: один бот работает сразу под несколькими токенами.

Основной бот и его зеркала - это один и тот же бот для владельца: общая база людей, одни настройки, одно меню.
Telegram же считает их разными ботами, и у каждого свои чаты с людьми, свои file_id и свои группы. Этот модуль
прячет разницу от кода модулей: модуль создаёт ботов через `create()`, запускает поллинг сразу всех и дальше
пользуется `app.bot` / `message.bot` как обычно. Каждый запрос к Telegram уходит через нужного бота:

- человеку пишет тот бот, через которого человек общается (последний, где он нажимал /start или писал);
  заблокировал этого бота - пробуем другого, которого он тоже запускал;
- в группу/канал пишет основной бот, если он там есть, иначе зеркало, которое там состоит;
- правка/удаление/реакция - тот бот, который отправил или получил это сообщение;
- копия сообщения между чатами разных ботов (оператор у основного, клиент у зеркала) - бот, который не видит
  исходное сообщение, отправляет его содержимое заново (файл скачивается через того, кто видит, один раз
  заливается и дальше берётся по file_id);
- file_id другого бота не подходит - файл скачивается через бота-владельца и заливается один раз;
- команды меню, описание бота - сразу у всех ботов.

Одинаковые сообщения из группы, где состоят несколько ботов, обрабатываются один раз.
Новое зеркало подхватывается на ходу (платформа дописывает mirror_tokens.json), без перезапуска бота.
Люди бота могут создать себе личное зеркало командой /mirror (если владелец не выключил): Telegram создаёт бота
по ссылке хаб-бота платформы, платформа подключает его зеркалом, а человеку приходит «ваше зеркало готово».
Telegram отклонил токен (бота снесли) - сообщаем платформе, она перезапустит бота без него.
Без зеркал (один токен) всё работает как обычный aiogram Bot, без лишней работы.
"""
from __future__ import annotations

import asyncio
import logging
import os
import sqlite3
import time
from collections import OrderedDict
from pathlib import Path
from typing import Any

from aiogram import Bot, F
from aiogram import methods as M
from aiogram.filters import Command
from aiogram.dispatcher.middlewares.base import BaseMiddleware
from aiogram.exceptions import (TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter,
                                TelegramUnauthorizedError)
from aiogram.types import (BotCommand, BufferedInputFile, CallbackQuery, InputProfilePhotoStatic, Message,
                           MessageId, Update)

log = logging.getLogger("baksi_mirrors")

_hub: "Hub | None" = None

# Ошибки «этот бот тут не может»: чата не видит, не админ, сообщение не его - пробуем следующего бота.
NOT_HERE = ("chat not found", "peer_id_invalid", "not enough rights", "need administrator rights",
            "chat_admin_required", "have no rights", "message to edit not found", "message can't be edited",
            "message_id_invalid", "message to delete not found", "message can't be deleted",
            "message to copy not found", "message to forward not found", "message to react not found",
            "bot is not a member", "user not found", "message not found")
FILE_ERRORS = ("wrong file identifier", "wrong remote file", "wrong file_id", "file reference",
               "wrong type of the web page content", "failed to get http url content")
# Настройки самого бота: применяем сразу у основного и у всех зеркал.
EVERYWHERE = (M.SetMyCommands, M.DeleteMyCommands, M.SetMyDescription, M.SetMyShortDescription,
              M.SetMyDefaultAdministratorRights, M.SetChatMenuButton)
FILE_FIELDS = {M.SendPhoto: "photo", M.SendVideo: "video", M.SendAnimation: "animation", M.SendDocument: "document",
               M.SendAudio: "audio", M.SendVoice: "voice", M.SendVideoNote: "video_note", M.SendSticker: "sticker"}
CACHE_MESSAGES = 3000     # последние входящие сообщения: из них пересылаем содержимое между ботами
OWNERS = 50000            # чьё сообщение (chat_id, message_id) -> bot_id
FILES = 5000              # file_id одного бота -> file_id другого
LINK_REFRESH = 3600       # как часто обновлять в базе «когда человек был в этом боте»
WATCH_EVERY = 5           # как часто смотреть, не добавила ли платформа зеркало
MIRROR_COMMAND = BotCommand(command="mirror", description="🪞 Своё зеркало бота")
START_COMMAND = BotCommand(command="start", description="Главное меню")
# Команды владельца и операторов: в меню зеркал их нет (зеркало создаёт любой человек, ему они ни к чему).
# Сами команды работают как и раньше - у кого есть права.
OWNER_COMMANDS = {"admin", "ban", "unban", "bind", "captcha", "settings", "stats", "logs"}


def hub() -> "Hub | None":
    return _hub


def _err(e: Exception) -> str:
    return (getattr(e, "message", "") or str(e)).lower()


def _private(chat: Any) -> bool:
    return isinstance(chat, int) and chat > 0


def _group(chat: Any) -> bool:
    return (isinstance(chat, int) and chat < 0) or (isinstance(chat, str) and chat.startswith("@"))


class MBot(Bot):
    """aiogram Bot, который отдаёт запросы на маршрутизацию, если у бота есть зеркала."""

    mirror_hub: "Hub | None" = None
    mirror_username: str = ""

    async def __call__(self, method, request_timeout=None):  # type: ignore[override]
        if isinstance(method, M.SetMyCommands) and method.scope is None:
            method = _with_mirror_command(method)
        h = self.mirror_hub
        if h is None:
            return await Bot.__call__(self, method, request_timeout)
        if len(h.bots) < 2:
            try:
                return await Bot.__call__(self, method, request_timeout)
            except TelegramUnauthorizedError:
                h.mark_bad(self)
                raise
        return await h.call(self, method, request_timeout)


def _platform() -> dict:
    try:
        from baksi_kit import platform
        return platform()
    except Exception:  # noqa: BLE001 - вне платформы
        return {}


def people_mirrors_on() -> bool:
    p = _platform()
    return bool(p) and bool(p.get("settings", {}).get("user_mirrors", True))


MIRROR_TEXT = ("🪞 <b>Своё зеркало бота</b>\n"
               "Создайте личную копию этого бота: то же меню, всё то же самое. Даже если основной бот заблокируют, "
               "через своё зеркало вы не потеряетесь и всё продолжит работать.\n\n"
               "Нажмите «⚡️ Создать зеркало», а в окне Telegram - «Создать». Имя и адрес уже заполнены.")
MIRROR_HAVE = ("🪞 <b>Ваше зеркало: @{username}</b>\n"
               "Откройте его и нажмите «Старт». Если основной бот заблокируют, в зеркале всё продолжит работать.")


def offer_available() -> bool:
    """Показывать ли кнопку «Создать зеркало»: всегда, пока владелец не выключил зеркала от людей.
    Если создать сейчас нельзя (бот не оплачен, режим у хаб-бота не включён), экран объяснит почему."""
    return people_mirrors_on()


def ready_to_create() -> bool:
    p = _platform()
    return people_mirrors_on() and bool(p.get("paid")) and bool(p.get("quick")) and bool(p.get("hub"))


_back: tuple[str, str] | None = None  # кнопка «Назад» модуля на экранах зеркала (Линк: в главное меню)


def set_back(text: str, callback_data: str) -> None:
    global _back
    _back = (text, callback_data)


def my_mirror(user_id: int) -> str | None:
    """Адрес личного зеркала человека (без только что удалённого)."""
    if _hub is not None and user_id in _hub.deleted_for:
        return None
    return (_platform().get("user_mirrors") or {}).get(str(user_id))


def menu_label(user_id: int) -> str:
    """Подпись кнопки в главном меню модуля."""
    return "🪞 Моё зеркало" if my_mirror(user_id) else "🪞 Создать зеркало"


def offer(user_id: int) -> dict:
    """Экран «своё зеркало» для человека: текст и кнопка (ссылка на окно создания Telegram или на готовое зеркало).
    Открыли экран создания - платформа запоминает, что следующий созданный человеком бот - его зеркало."""
    from baksi_kit import emit, ui_text
    p = _platform()
    if not people_mirrors_on():
        return {"text": ui_text("mirror_off", "Владелец бота выключил создание зеркал."), "url": None}
    if not p.get("paid"):
        return {"text": "🪞 Зеркала скоро появятся: владелец бота их ещё не включил.", "url": None,
                "reason": "Бот не оплачен (пробный период или подписка закончилась). Зеркала работают только у "
                          "оплаченного бота."}
    if not p.get("quick") or not p.get("hub"):
        return {"text": "🪞 Создание зеркал временно недоступно, загляните чуть позже.", "url": None,
                "reason": f"У хаб-бота платформы @{p.get('hub') or '?'} не включён режим управления ботами в "
                          "@BotFather. Включает администрация платформы: @BotFather → Open → хаб-бот → Settings → "
                          "Bot Management."}
    have = my_mirror(user_id)
    if have:
        return {"text": ui_text("mirror_have", MIRROR_HAVE).replace("{username}", have),
                "url": f"https://t.me/{have}", "button": f"Открыть @{have}"}
    main = p.get("bot") or {}
    name = (main.get("name") or "Bot")[:64]
    username = suggest_username(main.get("username") or "mirror")
    emit("mirror_request", user_id=user_id)
    from urllib.parse import quote
    return {"text": ui_text("mirror_create", MIRROR_TEXT),
            "url": f"https://t.me/newbot/{p['hub']}/{username}?name={quote(name)}", "button": "⚡️ Создать зеркало"}


def _with_mirror_command(method: Any) -> Any:
    """В меню команд бота - «/mirror», если владелец разрешил людям создавать зеркала."""
    if not people_mirrors_on() or any(c.command == "mirror" for c in method.commands):
        return method
    return method.model_copy(update={"commands": [*method.commands, MIRROR_COMMAND]})


def suggest_username(base: str) -> str:
    import re
    import secrets
    import string
    base = re.sub(r"[^a-z0-9_]", "", (base or "").lower()).strip("_")
    base = re.sub(r"_?bot$", "", base)
    if not base or not base[0].isalpha():
        base = "b" + base
    rnd = "".join(secrets.choice(string.ascii_lowercase + string.digits) for _ in range(5))
    return f"{base[:20].rstrip('_')}_{rnd}_bot"


def tokens_from_env(token: str) -> list[str]:
    extra = [t.strip() for t in os.environ.get("MIRROR_TOKENS", "").split(",") if t.strip()]
    out: list[str] = []
    for t in [token.strip(), *extra]:
        if t and t not in out:
            out.append(t)
    return out


def create(token: str, session=None, **kwargs: Any) -> list[MBot]:
    """Основной бот и зеркала (из MIRROR_TOKENS). Первый в списке - основной: его отдавать в app.bot."""
    bots = [MBot(t, session=session, **kwargs) for t in tokens_from_env(token)]
    return bots


def executor_id(bot: Bot, chat_id: Any) -> int:
    """Через какого бота уйдёт сообщение в chat_id (для кэшей file_id в модулях)."""
    h = getattr(bot, "mirror_hub", None)
    if not h or len(h.bots) < 2:
        return bot.id
    return h.candidates(bot, chat_id)[0].id


def keep(message: Message) -> None:
    """Запомнить сообщение надолго (черновик рассылки): его содержимое понадобится зеркалам."""
    if _hub and message.bot is not None:
        _hub.remember(message.bot, message, keep=True)


async def setup(dp, bots: list[MBot], db_path: Path | None = None) -> "Hub":
    """Подключить зеркала к диспетчеру. Вызывать сразу после создания dp, до остальных middleware."""
    global _hub
    from baksi_kit import data_dir
    from baksi_kit import in_platform
    h = Hub(bots, db_path or data_dir() / "mirrors.db", always_db=in_platform())
    h.dp = dp
    for b in bots:
        b.mirror_hub = h
    dp.update.outer_middleware(_Middleware(h))
    dp.startup.register(h.on_startup)
    _hub = h
    await h.check_tokens()
    if in_platform():
        # прямо на диспетчере: срабатывает раньше роутеров модуля (у Экспресса «любое сообщение - в группу»)
        dp.message.register(h.mirror_command, Command("mirror"), F.chat.type == "private")
        dp.callback_query.register(h.mirror_callback, F.data.startswith("kmir:"))
        h.tasks.append(asyncio.create_task(h.watch()))
    announce = os.environ.get("BAKSI_ANNOUNCE", "").strip().lstrip("@")
    if announce and len(h.bots) > 1:
        h.tasks.append(asyncio.create_task(h.announce(announce)))
    return h


class Hub:
    def __init__(self, bots: list[MBot], db_path: Path, always_db: bool = False) -> None:
        self.dp: Any = None
        self.polling: dict[int, asyncio.Task] = {}
        self.used: set[int] = set()       # через каких ботов писали люди с прошлого отчёта платформе
        self.deleted_for: set[int] = set()  # люди, только что удалившие своё зеркало
        self._used_reported = time.monotonic()
        self._tokens_mtime = 0.0
        self.bots = bots
        self.by_id = {b.id: b for b in bots}
        self.main_down = os.environ.get("BAKSI_MAIN_DOWN") == "1"
        self.bad: set[int] = set()
        self.links: dict[int, dict[int, float]] = {}
        self.owners: OrderedDict[tuple[Any, int], int] = OrderedDict()
        self.messages: OrderedDict[tuple[int, Any, int], Message] = OrderedDict()
        self.kept: dict[tuple[int, Any, int], tuple[float, Message]] = {}
        self.files: OrderedDict[tuple[str, int], str] = OrderedDict()
        self.seen: OrderedDict[tuple, float] = OrderedDict()
        self.tasks: list[asyncio.Task] = []
        self.db: sqlite3.Connection | None = None
        if len(bots) > 1 or always_db:
            self.db = sqlite3.connect(str(db_path), isolation_level=None, check_same_thread=False)
            self.db.executescript("""
                PRAGMA journal_mode = WAL;
                CREATE TABLE IF NOT EXISTS links (user_id INTEGER NOT NULL, bot_id INTEGER NOT NULL,
                    at INTEGER NOT NULL, PRIMARY KEY (user_id, bot_id));
                CREATE TABLE IF NOT EXISTS announced (username TEXT NOT NULL, user_id INTEGER NOT NULL,
                    PRIMARY KEY (username, user_id));
                CREATE TABLE IF NOT EXISTS ready_sent (user_id INTEGER NOT NULL, username TEXT NOT NULL,
                    PRIMARY KEY (user_id, username));
                CREATE TABLE IF NOT EXISTS profiled (bot_id INTEGER PRIMARY KEY, key TEXT NOT NULL);
            """)
            for uid, bid, at in self.db.execute("SELECT user_id, bot_id, at FROM links"):
                self.links.setdefault(uid, {})[bid] = float(at)

    # --- кто жив ------------------------------------------------------------------
    def alive(self) -> list[MBot]:
        return [b for b in self.bots if b.id not in self.bad]

    def main(self) -> MBot:
        live = self.alive()
        return live[0] if live else self.bots[0]

    def mark_bad(self, bot: Bot) -> None:
        if bot.id in self.bad:
            return
        self.bad.add(bot.id)
        log.error("Telegram отклонил токен бота %s: бот удалён или токен сброшен", bot.id)
        try:
            from baksi_kit import emit
            emit("bot_bad", bot_id=bot.id)
        except Exception:  # noqa: BLE001
            pass

    async def check_tokens(self) -> None:
        if len(self.bots) < 2:
            return
        sem = asyncio.Semaphore(10)  # зеркал бывают десятки: проверяем параллельно, иначе запуск тянется минутами

        async def check(i: int, b: MBot) -> None:
            async with sem:
                try:
                    me = await Bot.__call__(b, M.GetMe(), 15)
                    b.mirror_username = (me.username or "").lower()
                    if i:  # у зеркала мог остаться вебхук от прежнего хозяина: тогда поллинг не получит ничего
                        await Bot.__call__(b, M.DeleteWebhook(drop_pending_updates=False), 15)
                except TelegramUnauthorizedError:
                    self.mark_bad(b)
                except Exception:  # noqa: BLE001 - сеть: не повод считать бота мёртвым
                    pass
        await asyncio.gather(*(check(i, b) for i, b in enumerate(self.bots)))

    def polling_bots(self) -> list[MBot]:
        """Кого опрашивает сам модуль (dp.start_polling): только основной. Зеркала опрашивает kit своими задачами
        (запускаются при старте диспетчера) - так зеркало можно добавить и убрать на ходу, без перезапуска."""
        live = self.alive() or self.bots[:1]
        if self.dp is None:
            return live
        return live[:1]

    async def on_startup(self, **_: Any) -> None:
        live = self.alive()
        for b in live[1:]:
            self._start_polling(b)
        if len(live) > 1:  # у уже созданных зеркал: меню без команд владельца, фото и описание как у основного
            self.tasks.append(asyncio.create_task(self.mirror_setup(live[1:])))

    async def mirror_setup(self, bots: list[MBot]) -> None:
        await self.mirror_commands(bots)
        await self.mirror_profile(bots)

    async def mirror_profile(self, bots: list[MBot]) -> None:
        """Зеркало выглядит как основной: та же аватарка, описание («что умеет бот») и короткое описание.
        Ставится один раз и заново - только если у основного что-то поменялось."""
        if self.main_down or self.db is None or not bots:
            return
        import hashlib
        main = self.bots[0]
        try:
            desc = (await Bot.__call__(main, M.GetMyDescription())).description or ""
            short = (await Bot.__call__(main, M.GetMyShortDescription())).short_description or ""
            photos = await Bot.__call__(main, M.GetUserProfilePhotos(user_id=main.id, limit=1))
        except Exception:  # noqa: BLE001 - сеть: в другой раз
            return
        photo = photos.photos[0][-1] if photos.total_count and photos.photos else None
        key = hashlib.sha1(f"{desc}\0{short}\0{photo.file_unique_id if photo else ''}".encode()).hexdigest()
        data: bytes | None = None
        for b in bots:
            row = self.db.execute("SELECT key FROM profiled WHERE bot_id = ?", (b.id,)).fetchone()
            if row and row[0] == key:
                continue
            try:
                if desc:
                    await Bot.__call__(b, M.SetMyDescription(description=desc))
                if short:
                    await Bot.__call__(b, M.SetMyShortDescription(short_description=short))
                if photo:
                    if data is None:
                        data = (await Bot.download(main, photo.file_id)).read()
                    await Bot.__call__(b, M.SetMyProfilePhoto(
                        photo=InputProfilePhotoStatic(photo=BufferedInputFile(data, filename="photo.jpg"))))
                self.db.execute("INSERT OR REPLACE INTO profiled(bot_id, key) VALUES (?, ?)", (b.id, key))
            except TelegramRetryAfter as e:
                await asyncio.sleep(e.retry_after + 1)
            except Exception as e:  # noqa: BLE001 - у этого зеркала не вышло, у остальных попробуем
                log.info("Зеркало %s: фото/описание не поставились: %s", b.id, e)
            await asyncio.sleep(0.3)

    async def mirror_commands(self, bots: list[MBot]) -> None:
        """Меню команд зеркала: пользовательские команды основного (обычно /start) и /mirror, без /admin и прочих
        команд владельца."""
        try:
            cmds = await Bot.__call__(self.bots[0], M.GetMyCommands())
        except Exception:  # noqa: BLE001
            cmds = []
        cmds = [c for c in cmds if c.command not in OWNER_COMMANDS and c.command != "mirror"]
        if not any(c.command == "start" for c in cmds):
            cmds.insert(0, START_COMMAND)
        method = _with_mirror_command(M.SetMyCommands(commands=cmds))
        for b in bots:
            try:
                await Bot.__call__(b, method)
            except Exception:  # noqa: BLE001
                pass
            await asyncio.sleep(0.05)

    def _start_polling(self, b: MBot) -> None:
        if self.dp is None or b.id in self.polling:
            return
        dp = self.dp
        self.polling[b.id] = asyncio.create_task(dp._polling(
            bot=b, handle_as_tasks=True, polling_timeout=10, allowed_updates=dp.resolve_used_update_types(),
            **{"dispatcher": dp, "bots": self.bots, **dp.workflow_data}))

    def remove_bot(self, b: MBot) -> None:
        """Зеркало удалено платформой (не работает или им не пользуются): перестаём его опрашивать."""
        task = self.polling.pop(b.id, None)
        if task:
            task.cancel()
        if b in self.bots and b is not self.bots[0]:
            self.bots.remove(b)
        self.by_id.pop(b.id, None)
        log.info("Зеркало %s отключено", b.id)

    # --- люди ---------------------------------------------------------------------
    def link(self, user_id: int, bot_id: int) -> None:
        if not self.db:
            return
        d = self.links.setdefault(user_id, {})
        t = time.time()
        old = d.get(bot_id)
        d[bot_id] = t
        if old is None or t - old > LINK_REFRESH:
            self.db.execute("INSERT OR REPLACE INTO links(user_id, bot_id, at) VALUES (?, ?, ?)",
                            (user_id, bot_id, int(t)))

    def unlink(self, user_id: int, bot_id: int) -> None:
        d = self.links.get(user_id)
        if d and d.pop(bot_id, None) is not None and self.db:
            self.db.execute("DELETE FROM links WHERE user_id = ? AND bot_id = ?", (user_id, bot_id))

    def user_bots(self, user_id: int) -> list[MBot]:
        d = self.links.get(user_id) or {}
        order = sorted(((t, bid) for bid, t in d.items() if bid in self.by_id and bid not in self.bad), reverse=True)
        return [self.by_id[bid] for _t, bid in order]

    # --- сообщения ------------------------------------------------------------------
    def _own(self, chat: Any, mid: int, bot_id: int) -> None:
        key = (chat, mid)
        self.owners[key] = bot_id
        self.owners.move_to_end(key)
        while len(self.owners) > OWNERS:
            self.owners.popitem(last=False)

    def remember(self, bot: Bot, msg: Message, keep: bool = False) -> None:
        chat = msg.chat.id
        self._own(chat, msg.message_id, bot.id)
        key = (bot.id if chat > 0 else 0, chat, msg.message_id)
        if keep:
            now = time.time()
            self.kept = {k: v for k, v in self.kept.items() if v[0] > now}
            self.kept[key] = (now + 86400, msg)
            return
        self.messages[key] = msg
        self.messages.move_to_end(key)
        while len(self.messages) > CACHE_MESSAGES:
            self.messages.popitem(last=False)

    def cached(self, chat: Any, mid: int) -> tuple[Message, MBot] | None:
        owner = self.owners.get((chat, mid))
        keys = [(owner, chat, mid)] if _private(chat) and owner else []
        keys += [(b.id, chat, mid) for b in self.bots] if _private(chat) else [(0, chat, mid)]
        for key in keys:
            hit = self.kept.get(key)
            msg = hit[1] if hit else self.messages.get(key)
            if msg is not None:
                src = self.by_id.get(key[0]) if key[0] else self.by_id.get(owner or 0)
                return msg, (src or self.main())
        return None

    def _note(self, bot: MBot, res: Any) -> None:
        items = res if isinstance(res, list) else [res]
        for m in items:
            if isinstance(m, Message):
                self._own(m.chat.id, m.message_id, bot.id)
                if m.chat.id > 0:
                    self.link(m.chat.id, bot.id)

    # --- выбор бота -----------------------------------------------------------------
    def candidates(self, caller: Bot, chat: Any, mid: int | None = None) -> list[MBot]:
        live = self.alive()
        order: list[MBot] = []
        if mid is not None and chat is not None:
            owner = self.by_id.get(self.owners.get((chat, mid), 0))
            if owner and owner.id not in self.bad:
                order.append(owner)
        if _private(chat):
            order += self.user_bots(chat)
            if not order:
                order += [self.main()]
                if isinstance(caller, MBot) and caller.id not in self.bad:
                    order.append(caller)
        elif _group(chat):
            order += live
        else:
            order.append(caller if isinstance(caller, MBot) and caller.id not in self.bad else self.main())
        seen: set[int] = set()
        out = []
        for b in order:
            if b.id not in seen:
                seen.add(b.id)
                out.append(b)
        return out or [self.main()]

    # --- вызов --------------------------------------------------------------------
    async def call(self, caller: MBot, method: Any, timeout: int | None) -> Any:
        if isinstance(method, (M.CopyMessage, M.ForwardMessage)):
            return await self._copy(caller, method, timeout)
        if isinstance(method, EVERYWHERE) and not self._scoped(method):
            return await self._everywhere(caller, method, timeout)
        chat = self._chat(method)
        mid = getattr(method, "message_id", None) if not isinstance(method, (M.CopyMessages, M.ForwardMessages)) else None
        cands = self.candidates(caller, chat, mid if isinstance(mid, int) else None)
        last: Exception | None = None
        for b in cands:
            m = self._translated(method, b)
            try:
                res = await Bot.__call__(b, m, timeout)
            except TelegramUnauthorizedError as e:
                self.mark_bad(b)
                last = e
                continue
            except TelegramForbiddenError as e:
                if _private(chat):
                    self.unlink(chat, b.id)
                last = e
                continue
            except TelegramBadRequest as e:
                text = _err(e)
                if any(x in text for x in FILE_ERRORS) and self._file_fields(m):
                    res = await self._reupload(b, m, timeout)
                elif any(x in text for x in NOT_HERE) and b is not cands[-1]:
                    last = e
                    continue
                else:
                    raise
            self._note(b, res)
            return res
        assert last is not None
        raise last

    @staticmethod
    def _chat(method: Any) -> Any:
        chat = getattr(method, "chat_id", None)
        if chat is None and isinstance(method, (M.SetMyCommands, M.DeleteMyCommands)) and method.scope is not None:
            chat = getattr(method.scope, "chat_id", None)
        return chat

    def _scoped(self, method: Any) -> bool:
        return self._chat(method) is not None

    async def _everywhere(self, caller: MBot, method: Any, timeout: int | None) -> Any:
        first: Any = None
        error: Exception | None = None
        for i, b in enumerate(self.alive() or [caller]):
            try:
                res = await Bot.__call__(b, method, timeout)
                if first is None:
                    first = res
            except TelegramUnauthorizedError as e:
                self.mark_bad(b)
                error = error or e
            except Exception as e:  # noqa: BLE001 - у зеркала не вышло: основному это не мешает
                if i == 0:
                    error = e
                log.debug("Зеркало %s: %s не применилось: %s", b.id, type(method).__name__, e)
        if first is None and error is not None:
            raise error
        return first

    # --- копии между ботами -------------------------------------------------------
    async def _copy(self, caller: MBot, method: Any, timeout: int | None) -> Any:
        dst, src, mid = method.chat_id, method.from_chat_id, method.message_id
        execs = self.candidates(caller, dst)
        src_owner = self.owners.get((src, mid)) if _private(src) else None
        last: Exception | None = None
        for b in execs:
            if src_owner and b.id != src_owner:
                continue  # исходное сообщение в чате другого бота: этот бот его не видит
            try:
                res = await Bot.__call__(b, method, timeout)
            except TelegramUnauthorizedError as e:
                self.mark_bad(b)
                last = e
                continue
            except TelegramForbiddenError as e:
                if _private(dst):
                    self.unlink(dst, b.id)
                last = e
                continue
            except TelegramBadRequest as e:
                if any(x in _err(e) for x in NOT_HERE):
                    last = e
                    continue
                raise
            self._note(b, res)
            if isinstance(res, MessageId):
                self._own(dst, res.message_id, b.id)
            return res
        hit = self.cached(src, mid)
        if hit is None:
            if last:
                raise last
            raise TelegramBadRequest(method=method, message="Bad Request: message to copy not found")
        msg, src_bot = hit
        for b in execs:
            try:
                sent = await self._relay(b, src_bot, msg, method, timeout)
            except TelegramUnauthorizedError as e:
                self.mark_bad(b)
                last = e
                continue
            except TelegramForbiddenError as e:
                if _private(dst):
                    self.unlink(dst, b.id)
                last = e
                continue
            except TelegramBadRequest as e:
                if any(x in _err(e) for x in NOT_HERE) and b is not execs[-1]:
                    last = e
                    continue
                raise
            self._note(b, sent)
            return MessageId(message_id=sent.message_id) if isinstance(method, M.CopyMessage) else sent
        assert last is not None
        raise last

    async def _file(self, target: MBot, src_bot: MBot, file_id: str, name: str) -> str | BufferedInputFile:
        """file_id для target: из кэша или скачать через src_bot и залить заново."""
        known = self.files.get((file_id, target.id))
        if known:
            return known
        if src_bot.id == target.id:
            return file_id
        data = await self._download(file_id, prefer=src_bot, exclude=target)
        return BufferedInputFile(data, filename=name)

    async def _download(self, file_id: str, prefer: MBot | None = None, exclude: MBot | None = None) -> bytes:
        order = ([prefer] if prefer else []) + [b for b in self.alive() if b is not prefer]
        last: Exception | None = None
        for b in order:
            if exclude is not None and b.id == exclude.id:
                continue
            try:
                f = await Bot.__call__(b, M.GetFile(file_id=file_id))
                buf = await Bot.download_file(b, f.file_path)
                return buf.read()
            except TelegramBadRequest as e:
                last = e
                continue
        if last:
            raise last
        raise TelegramBadRequest(method=M.GetFile(file_id=file_id), message="Bad Request: wrong file identifier")

    def _remember_file(self, old: str, target: MBot, res: Any) -> None:
        new = _file_id_of(res)
        if new:
            self.files[(old, target.id)] = new
            self.files.move_to_end((old, target.id))
            while len(self.files) > FILES:
                self.files.popitem(last=False)

    async def _relay(self, b: MBot, src_bot: MBot, msg: Message, method: Any, timeout: int | None) -> Message:
        """Отправить содержимое msg через бота b (он не видит исходное сообщение)."""
        common: dict[str, Any] = {"chat_id": method.chat_id}
        for f in ("message_thread_id", "disable_notification", "protect_content", "reply_markup", "reply_parameters"):
            v = getattr(method, f, None)
            if v is not None:
                common[f] = v
        if isinstance(method, M.CopyMessage) and method.caption is not None:
            caption = {"caption": method.caption, "caption_entities": method.caption_entities,
                       "parse_mode": method.parse_mode}
        else:
            caption = {"caption": msg.caption, "caption_entities": msg.caption_entities, "parse_mode": None}
        if msg.text is not None:
            req = M.SendMessage(text=msg.text, entities=msg.entities, parse_mode=None,
                                link_preview_options=msg.link_preview_options, **common)
            return await Bot.__call__(b, req, timeout)
        for kind, cls, field, name in (("photo", M.SendPhoto, "photo", "photo.jpg"),
                                       ("video", M.SendVideo, "video", "video.mp4"),
                                       ("animation", M.SendAnimation, "animation", "animation.mp4"),
                                       ("document", M.SendDocument, "document", "file"),
                                       ("audio", M.SendAudio, "audio", "audio.mp3"),
                                       ("voice", M.SendVoice, "voice", "voice.ogg"),
                                       ("video_note", M.SendVideoNote, "video_note", "note.mp4"),
                                       ("sticker", M.SendSticker, "sticker", "sticker.webp")):
            media = getattr(msg, kind, None)
            if not media:
                continue
            if kind == "photo":
                media = media[-1]
            if kind == "document" and getattr(media, "file_name", None):
                name = media.file_name
            src = await self._file(b, src_bot, media.file_id, name)
            extra = {} if kind in ("sticker", "video_note") else dict(caption)
            if kind == "sticker":
                extra = {}
            res = await Bot.__call__(b, cls(**{field: src}, **extra, **common), timeout)
            if not isinstance(src, str):
                self._remember_file(media.file_id, b, res)
            return res
        if msg.location:
            return await Bot.__call__(b, M.SendLocation(latitude=msg.location.latitude,
                                                         longitude=msg.location.longitude, **common), timeout)
        if msg.contact:
            return await Bot.__call__(b, M.SendContact(phone_number=msg.contact.phone_number,
                                                        first_name=msg.contact.first_name,
                                                        last_name=msg.contact.last_name, **common), timeout)
        if msg.dice:
            return await Bot.__call__(b, M.SendDice(emoji=msg.dice.emoji, **common), timeout)
        raise TelegramBadRequest(method=method, message="Bad Request: message to copy not found (не переносится между ботами)")

    # --- file_id другого бота -----------------------------------------------------
    def _file_fields(self, method: Any) -> list[str]:
        field = FILE_FIELDS.get(type(method))
        if field and isinstance(getattr(method, field, None), str):
            return [field]
        if isinstance(method, M.EditMessageMedia) and isinstance(getattr(method.media, "media", None), str):
            return ["media"]
        if isinstance(method, M.SendMediaGroup) and any(isinstance(x.media, str) for x in method.media):
            return ["media"]
        return []

    def _translated(self, method: Any, b: MBot) -> Any:
        """Подставить уже известный file_id этого бота вместо file_id другого."""
        if not self.files:
            return method
        field = FILE_FIELDS.get(type(method))
        if field:
            v = getattr(method, field, None)
            if isinstance(v, str) and (v, b.id) in self.files:
                return method.model_copy(update={field: self.files[(v, b.id)]})
        return method

    async def _reupload(self, b: MBot, method: Any, timeout: int | None) -> Any:
        field = FILE_FIELDS.get(type(method))
        if field:
            old = getattr(method, field)
            data = await self._download(old, exclude=b)
            res = await Bot.__call__(b, method.model_copy(update={field: BufferedInputFile(data, filename=field)}), timeout)
            self._remember_file(old, b, res)
            return res
        if isinstance(method, M.EditMessageMedia):
            old = method.media.media
            data = await self._download(old, exclude=b)
            media = method.media.model_copy(update={"media": BufferedInputFile(data, filename="media")})
            res = await Bot.__call__(b, method.model_copy(update={"media": media}), timeout)
            self._remember_file(old, b, res)
            return res
        if isinstance(method, M.SendMediaGroup):
            items = []
            olds = []
            for x in method.media:
                if isinstance(x.media, str):
                    olds.append(x.media)
                    data = await self._download(x.media, exclude=b)
                    x = x.model_copy(update={"media": BufferedInputFile(data, filename="media")})
                else:
                    olds.append(None)
                items.append(x)
            res = await Bot.__call__(b, method.model_copy(update={"media": items}), timeout)
            for old, m in zip(olds, res if isinstance(res, list) else []):
                if old:
                    self._remember_file(old, b, m)
            return res
        return await Bot.__call__(b, method, timeout)

    # --- группы: одно сообщение - одна обработка ---------------------------------------
    def first_time(self, key: tuple) -> bool:
        now = time.monotonic()
        if key in self.seen:
            return False
        self.seen[key] = now
        while self.seen and (len(self.seen) > 20000 or next(iter(self.seen.values())) < now - 600):
            self.seen.popitem(last=False)
        return True

    # --- новый основной бот ---------------------------------------------------------
    async def announce(self, username: str) -> None:
        """Людям зеркал: «у нас новый основной бот @username». Помнит, кому уже отправлено (переживает перезапуск)."""
        await asyncio.sleep(5)
        from baksi_kit import btn, emit, kb, ui_text
        text = ui_text("mirror_announce",
                       "🔁 <b>У нас новый основной бот: @{username}</b>\n"
                       "Откройте его и нажмите «Старт», чтобы не потеряться. Этот бот тоже продолжает работать.")
        text = text.replace("{username}", username)
        markup = kb([[btn(f"Открыть @{username}", url=f"https://t.me/{username}", style="primary")]])
        new_main = self.bots[0]
        done = {uid for (uid,) in self.db.execute("SELECT user_id FROM announced WHERE username = ?", (username,))} \
            if self.db else set()
        sent = failed = 0
        for uid in list(self.links):
            if uid in done:
                continue
            via = [b for b in self.user_bots(uid) if b.id != new_main.id]
            if not via:
                continue
            ok = False
            for b in via:
                try:
                    await Bot.__call__(b, M.SendMessage(chat_id=uid, text=text, parse_mode="HTML", reply_markup=markup))
                    ok = True
                    break
                except TelegramRetryAfter as e:
                    await asyncio.sleep(e.retry_after + 1)
                    try:
                        await Bot.__call__(b, M.SendMessage(chat_id=uid, text=text, parse_mode="HTML",
                                                            reply_markup=markup))
                        ok = True
                        break
                    except Exception:  # noqa: BLE001
                        continue
                except TelegramForbiddenError:
                    self.unlink(uid, b.id)
                except TelegramUnauthorizedError:
                    self.mark_bad(b)
                except Exception:  # noqa: BLE001
                    continue
            if ok:
                sent += 1
                if self.db:
                    self.db.execute("INSERT OR IGNORE INTO announced(username, user_id) VALUES (?, ?)", (username, uid))
            else:
                failed += 1
            await asyncio.sleep(0.04)  # ~25 сообщений в секунду
        log.info("Уведомление о новом основном боте @%s: отправлено %s, не доставлено %s", username, sent, failed)
        emit("announced", username=username, sent=sent, failed=failed)

    # --- зеркала на ходу ------------------------------------------------------------
    async def watch(self) -> None:
        """Платформа добавила зеркало (владелец или человек из бота) - запускаем его без перезапуска бота.
        Человеку, создавшему личное зеркало, сообщаем, что оно готово."""
        from baksi_kit import data_dir
        path = data_dir() / "mirror_tokens.json"
        while True:
            await asyncio.sleep(WATCH_EVERY)
            try:
                st = path.stat().st_mtime if path.exists() else 0
                if st and st != self._tokens_mtime:
                    self._tokens_mtime = st
                    import json
                    tokens = json.loads(path.read_text(encoding="utf-8")).get("tokens", [])
                    known = {b.token for b in self.bots}
                    for t in tokens:
                        if t not in known:
                            await self.add_bot(t)
                    wanted = set(tokens)
                    for b in list(self.bots[1:]):
                        if b.token not in wanted:
                            self.remove_bot(b)
                await self.tell_ready()
                self.report_used()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - сторож не должен падать
                log.exception("Зеркала: не удалось проверить новые")

    def report_used(self, every: float = 600) -> None:
        """Раз в 10 минут: каким зеркалом пользовались. Неиспользуемые 15 дней платформа удалит."""
        if not self.used or time.monotonic() - self._used_reported < every:
            return
        self._used_reported = time.monotonic()
        ids, self.used = sorted(self.used), set()
        from baksi_kit import emit
        emit("mirror_seen", bot_ids=ids)

    async def add_bot(self, token: str) -> MBot | None:
        main = self.bots[0]
        b = MBot(token, session=main.session, default=main.default)
        b.mirror_hub = self
        try:
            me = await Bot.__call__(b, M.GetMe())
            b.mirror_username = (me.username or "").lower()
            await Bot.__call__(b, M.DeleteWebhook(drop_pending_updates=False))
        except TelegramUnauthorizedError:
            self.mark_bad(b)
            return None
        except Exception:  # noqa: BLE001 - сеть: попробуем при следующем изменении файла
            self._tokens_mtime = 0.0
            return None
        self.bots.append(b)
        self.by_id[b.id] = b
        if self.db is None:
            return b
        await self.mirror_commands([b])
        self.tasks.append(asyncio.create_task(self.mirror_profile([b])))
        self._start_polling(b)
        log.info("Зеркало %s подключено на ходу", b.id)
        return b

    async def tell_ready(self) -> None:
        if not self.db:
            return
        mine = _platform().get("user_mirrors") or {}
        if not mine:
            return
        from baksi_kit import btn, kb, ui_text
        for uid_s, username in mine.items():
            uid = int(uid_s)
            self.deleted_for.discard(uid)  # зеркало есть (создано заново)
            if self.db.execute("SELECT 1 FROM ready_sent WHERE user_id = ? AND username = ?",
                               (uid, username)).fetchone():
                continue
            text = ui_text("mirror_ready", "✅ <b>Ваше зеркало @{username} готово.</b>\nОткройте его и нажмите «Старт». "
                                           "Если основной бот заблокируют, в зеркале всё продолжит работать.")
            markup = kb([[btn(f"Открыть @{username}", url=f"https://t.me/{username}", style="success")]])
            ok = False
            for b in self.candidates(self.main(), uid):  # бот, где человек уже есть (в новом зеркале его ещё нет)
                try:
                    await Bot.__call__(b, M.SendMessage(chat_id=uid, text=text.replace("{username}", username),
                                                        parse_mode="HTML", reply_markup=markup))
                    ok = True
                    break
                except Exception:  # noqa: BLE001
                    continue
            # не дошло (человек заблокировал бота) - больше не пытаемся
            self.db.execute("INSERT OR IGNORE INTO ready_sent(user_id, username) VALUES (?, ?)", (uid, username))
            if ok:
                log.info("Человеку %s сообщено о его зеркале @%s", uid, username)

    # --- /mirror: личное зеркало для человека из бота -----------------------------------
    async def alive_mirror(self, uid: int) -> str | None:
        """Зеркало человека, если оно правда работает. Удалил бота в @BotFather - токен не принят, считаем, что
        зеркала нет (платформа удалит его из списка), и сразу предлагаем создать новое."""
        have = my_mirror(uid)
        if not have:
            return None
        bot = next((b for b in self.bots[1:] if getattr(b, "mirror_username", "") == have.lower()), None)
        if bot is None:
            return have  # только что создано и ещё подключается
        if bot.id in self.bad:
            return None
        try:
            await Bot.__call__(bot, M.GetMe(), 10)
        except TelegramUnauthorizedError:
            self.mark_bad(bot)
            return None
        except Exception:  # noqa: BLE001 - сеть: показываем как есть
            pass
        return have

    async def screen(self, uid: int, is_admin: bool = False) -> tuple[str, Any]:
        """Экран «своё зеркало»: создать, или открыть / сменить / удалить своё. Одинаков во всех ботах."""
        from baksi_kit import btn, kb
        have = await self.alive_mirror(uid)
        if not have and my_mirror(uid):
            self.deleted_for.add(uid)  # бот удалён в @BotFather: показываем «создать», платформа почистит список
        o = offer(uid)
        text = o["text"]
        if o.get("reason") and is_admin:
            text += f"\n\n⚙️ <b>Видно только админам:</b> {o['reason']}"
        rows: list[list] = []
        if o.get("url"):
            rows.append([btn(o["button"], url=o["url"], style="success")])
        if have and o.get("url"):
            rows.append([btn("🔑 Сменить токен", "kmir:swap"), btn("🗑 Удалить", "kmir:del", style="danger")])
        if _back:
            rows.append([btn(_back[0], _back[1])])
        return text, (kb(rows) if rows else None)

    async def _show(self, call: CallbackQuery, text: str, markup: Any) -> None:
        try:
            await call.message.edit_text(text, reply_markup=markup, parse_mode="HTML",
                                         link_preview_options={"is_disabled": True})
        except TelegramBadRequest as e:
            if "not modified" in _err(e):
                return
            await call.message.answer(text, reply_markup=markup, parse_mode="HTML")  # было сообщение с картинкой

    async def mirror_command(self, message: Message) -> None:
        text, markup = await self.screen(message.from_user.id)
        await message.answer(text, reply_markup=markup, parse_mode="HTML")

    async def mirror_callback(self, call: CallbackQuery) -> None:
        """kmir:new / kmir:show - экран; kmir:del - спросить; kmir:delok - удалить; kmir:swap - заменить новым."""
        from baksi_kit import btn, emit, kb
        uid = call.from_user.id
        action = call.data.split(":", 1)[1]
        have = my_mirror(uid)
        if action == "del" and have:
            await call.answer()
            rows = [[btn("🗑 Да, удалить", "kmir:delok", style="danger"), btn("Отмена", "kmir:show")]]
            await self._show(call, f"Удалить зеркало @{have}?\nОно перестанет отвечать. Создать новое можно в любой "
                                   "момент.", kb(rows))
            return
        if action in ("delok", "swap") and have:
            emit("mirror_delete", user_id=uid)
            self.deleted_for.add(uid)
            if action == "delok":
                await call.answer("Зеркало удалено")
                rows = [[btn("⚡️ Создать новое", "kmir:show", style="success")]]
                if _back:
                    rows.append([btn(_back[0], _back[1])])
                await self._show(call, f"🗑 Зеркало @{have} удалено.\nСам бот остался в вашем Telegram: удалить его "
                                       "совсем можно в @BotFather.", kb(rows))
                return
            await call.answer("Создайте новое зеркало")
        else:
            await call.answer()
        text, markup = await self.screen(uid)
        await self._show(call, text, markup)

    async def close(self) -> None:
        for t in [*self.tasks, *self.polling.values()]:
            t.cancel()
        if self.db:
            self.db.close()
            self.db = None


def _file_id_of(res: Any) -> str | None:
    if not isinstance(res, Message):
        return None
    for kind in ("photo", "video", "animation", "document", "audio", "voice", "video_note", "sticker"):
        media = getattr(res, kind, None)
        if media:
            return (media[-1] if kind == "photo" else media).file_id
    return None


class _Middleware(BaseMiddleware):
    def __init__(self, h: Hub) -> None:
        self.h = h

    async def __call__(self, handler, event: Update, data: dict) -> Any:
        h = self.h
        if len(h.bots) < 2 and h.db is None and not _platform():
            return await handler(event, data)
        bot = data.get("bot")
        chat = data.get("event_chat")
        user = data.get("event_from_user")
        obj = event.event  # для разбора «бот не отвечает»: что пришло, откуда и в какой бот
        log.info("← %s | чат %s %s | от %s | бот %s | %s", event.event_type, getattr(chat, "type", "-"),
                 getattr(chat, "id", "-"), getattr(user, "id", None), getattr(bot, "id", None),
                 (getattr(obj, "text", None) or getattr(obj, "data", None) or "")[:30])
        if bot is not None and user is not None and not user.is_bot:
            h.used.add(bot.id)
        if chat is not None and chat.type == "private" and user is not None and bot is not None:
            mcm = event.my_chat_member
            if mcm is not None and mcm.new_chat_member.status in ("kicked", "left"):
                h.unlink(user.id, bot.id)
            else:
                h.link(user.id, bot.id)
        elif chat is not None and event.event_type not in ("callback_query", "my_chat_member", "inline_query"):
            obj = event.event
            mid = getattr(obj, "message_id", None)
            who = getattr(getattr(obj, "from_user", None), "id", None) or getattr(getattr(obj, "user", None), "id", None)
            stamp = getattr(obj, "edit_date", None) or getattr(obj, "date", None)
            key = (event.event_type, chat.id, mid, who, str(stamp))
            if not h.first_time(key):
                return None  # то же сообщение группы уже обработал другой бот
        msg = event.message or event.edited_message or event.channel_post or event.edited_channel_post
        if msg is None and event.callback_query is not None and isinstance(event.callback_query.message, Message):
            msg = event.callback_query.message
        if msg is not None and bot is not None:
            h.remember(bot, msg)
        return await handler(event, data)
