"""Бот в один клик: Telegram сам создаёт бота клиенту, платформа сразу получает токен.

Работает на «управляемых ботах» Telegram (Bot API 9.6): хаб-бот - менеджер. Клиент нажимает кнопку, Telegram
показывает своё окно создания бота с уже придуманными именем и адресом, клиент жмёт «Создать». Хабу приходит
обновление `managed_bot`, он берёт токен через `getManagedBotToken` и подключает бота к копии - основным или
зеркалом. Ни @BotFather, ни копирования токена.

Нужно один раз включить режим управления ботами у хаб-бота в @BotFather. Пока он выключен, кнопки «в один клик»
не показываются, а владельцу платформы подсказываем, где включить.

Telegram не возвращает, по какой кнопке создан бот, поэтому помним последнее намерение клиента (какая копия,
основной или зеркало) на час. Бот создан без намерения - предлагаем, куда его подключить.
"""
from __future__ import annotations

import logging
import re
import secrets
import string
import time
from typing import Any
from urllib.parse import quote

from aiogram.methods import GetManagedBotToken, SavePreparedKeyboardButton
from aiogram.types import KeyboardButton, KeyboardButtonRequestManagedBot

log = logging.getLogger("baksi.quickbot")

PENDING_TTL = 3600
KINDS = ("main", "mirror")


def _rand(n: int) -> str:
    return "".join(secrets.choice(string.ascii_lowercase + string.digits) for _ in range(n))


def suggest_username(base: str) -> str:
    """Адрес бота: латиница, цифры и _, 5-32 символа, оканчивается на bot."""
    base = re.sub(r"[^a-z0-9_]", "", base.lower()).strip("_")
    base = re.sub(r"_?bot$", "", base)
    if not base or not base[0].isalpha():
        base = "b" + base
    base = base[:20].rstrip("_")
    return f"{base}_{_rand(5)}_bot"


class QuickBot:
    def __init__(self, app: Any) -> None:
        self.app = app
        self.enabled = False  # хаб-бот может создавать ботов (включено в @BotFather)

    def note_me(self, me: Any) -> None:
        enabled = bool(getattr(me, "can_manage_bots", False))
        changed = enabled != self.enabled
        if changed:
            log.info("Создание ботов в один клик: %s", "включено" if enabled else "выключено в @BotFather")
        self.enabled = enabled
        sup = getattr(self.app, "sup", None)
        if sup is not None:
            extra = {"hub": self.app.hub_username, "quick": enabled}
            if sup.platform_extra != extra:
                sup.platform_extra = extra
                import asyncio
                try:  # боты узнают, можно ли людям создавать зеркала (/mirror)
                    asyncio.get_running_loop().create_task(sup.refresh_platform_files("*"))
                except RuntimeError:
                    pass

    # --- что предложить -----------------------------------------------------------
    async def suggestion(self, instance: Any, kind: str) -> tuple[str, str]:
        module = self.app.catalog.get(instance["product"])
        title = module.title if module else "Bot"
        if kind == "mirror" and instance["bot_username"]:
            # зеркало выглядит как основной: то же имя, похожий адрес
            return (instance["bot_name"] or title)[:64], suggest_username(instance["bot_username"])
        name = f"{title} {secrets.randbelow(9000) + 1000}"
        return name[:64], suggest_username(instance["product"])

    def link(self, name: str, username: str) -> str:
        return f"https://t.me/newbot/{self.app.hub_username}/{username}?name={quote(name)}"

    def button(self, name: str, username: str, text: str = "⚡️ Создать бота") -> KeyboardButton:
        return KeyboardButton(text=text, request_managed_bot=KeyboardButtonRequestManagedBot(
            request_id=secrets.randbelow(2 ** 31 - 1) + 1, suggested_name=name, suggested_username=username))

    async def start(self, user_id: int, instance_id: int, kind: str, owner: bool = False,
                    mini_app: bool = False) -> dict:
        """Клиент хочет создать бота для копии: запомнить намерение, отдать ссылку (и кнопку для мини-приложения)."""
        if kind not in KINDS:
            raise ValueError("kind")
        inst = await self.app.instances.get(instance_id, None if owner else user_id)
        if kind == "mirror":
            await self.app.instances.check_mirrors_allowed(inst)
        name, username = await self.suggestion(inst, kind)
        await self.app.db.set_setting(f"qb:{user_id}", {"iid": instance_id, "kind": kind, "at": int(time.time())})
        out = {"name": name, "username": username, "url": self.link(name, username), "prepared_id": None}
        if mini_app:
            try:
                prepared = await self.app.bot(SavePreparedKeyboardButton(user_id=user_id,
                                                                         button=self.button(name, username)))
                out["prepared_id"] = prepared.id
            except Exception as exc:  # noqa: BLE001 - старый клиент или выключено: останется ссылка
                log.info("Кнопка для мини-приложения не создана: %s", exc)
        return out

    async def pending(self, user_id: int) -> dict | None:
        p = await self.app.db.get_setting(f"qb:{user_id}")
        if p and time.time() - p.get("at", 0) < PENDING_TTL:
            return p
        return None

    # --- Telegram создал бота ---------------------------------------------------------
    async def on_managed(self, user_id: int, bot_user: Any) -> tuple[str, Any, int | None]:
        """Обновление managed_bot. Возвращает (что сделали, инфо о боте, id копии):
        attached - подключён по намерению; refreshed - сменился токен уже подключённого; orphan - не знаем куда."""
        db = self.app.db
        token = await self.app.bot(GetManagedBotToken(user_id=bot_user.id))
        inst = await db.one("SELECT id, user_id FROM instances WHERE bot_id = ? AND deleted_at IS NULL", bot_user.id)
        if inst:  # токен основного бота сменили (или передали владельца) - подхватываем новый
            info = await self.app.instances.set_token(None, inst["id"], token)
            return "refreshed", info, inst["id"]
        mirror = await db.one("SELECT id, instance_id FROM mirrors WHERE bot_id = ?", bot_user.id)
        if mirror:
            await db.run("UPDATE mirrors SET token_enc = ?, bad = 0 WHERE id = ?",
                         self.app.vault.encrypt(token), mirror["id"])
            await self.app.sup.restart(mirror["instance_id"])
            return "refreshed", bot_user, mirror["instance_id"]
        p = await self.pending(user_id)
        if not p:
            orphans = [b for b in (await db.get_setting(f"qbo:{user_id}") or []) if b != bot_user.id][-9:]
            await db.set_setting(f"qbo:{user_id}", orphans + [bot_user.id])  # подключить можно только своего
            return "orphan", bot_user, None
        await db.set_setting(f"qb:{user_id}", None)
        if p["kind"] == "people":  # человек из бота создал себе личное зеркало
            info = await self.app.instances.add_mirror(None, p["iid"], token, created_by=user_id)
            return "people", info, p["iid"]
        info = await self.attach_token(user_id, p["iid"], p["kind"], token)
        return "attached", info, p["iid"]

    async def attach_token(self, user_id: int, instance_id: int, kind: str, token: str) -> Any:
        owner = self.app.is_owner(user_id)
        uid = None if owner else user_id
        if kind == "mirror":
            return await self.app.instances.add_mirror(uid, instance_id, token)
        return await self.app.instances.set_token(uid, instance_id, token)

    async def attach(self, user_id: int, bot_id: int, instance_id: int, kind: str) -> Any:
        """Подключить уже созданного управляемого бота (когда намерение потерялось)."""
        orphans = await self.app.db.get_setting(f"qbo:{user_id}") or []
        if bot_id not in orphans:
            from .instances import InstanceError
            raise InstanceError("Этот бот создан не вами или уже подключён")
        token = await self.app.bot(GetManagedBotToken(user_id=bot_id))
        info = await self.attach_token(user_id, instance_id, kind, token)
        await self.app.db.set_setting(f"qbo:{user_id}", [b for b in orphans if b != bot_id])
        return info
