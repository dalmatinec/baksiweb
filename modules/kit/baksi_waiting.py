"""Зеркала, пока основного бота нет: «ожидайте».

Платформа запускает этот лёгкий процесс вместо модуля, когда Telegram снёс основного бота, а новый токен ещё не
вставлен. Все живые зеркала отвечают людям одним сообщением: основной обновляется, новая ссылка придёт сюда же.
Люди, написавшие в это время, запоминаются, и когда владелец вставит новый токен, им придёт ссылка на нового
основного бота (как и всем людям зеркал). Команда /mirror работает и здесь.
"""
from __future__ import annotations

import asyncio
import os
import time

from aiogram import Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.types import CallbackQuery, Message

import baksi_kit as kit
import baksi_mirrors

WAIT_TEXT = ("⏳ <b>Основной бот обновляется.</b>\n"
             "Как только он заработает, я пришлю сюда новую ссылку. Ничего не потеряется, просто подождите немного.")
REPEAT_AFTER = 300  # одному человеку - не чаще раза в 5 минут

router = Router(name="baksi_waiting")
_told: dict[int, float] = {}


def _should_tell(uid: int) -> bool:
    t = time.monotonic()
    if t - _told.get(uid, -REPEAT_AFTER) < REPEAT_AFTER:
        return False
    _told[uid] = t
    if len(_told) > 50000:
        _told.clear()
    return True


@router.message(F.chat.type == "private")
async def any_message(message: Message) -> None:
    if message.from_user and _should_tell(message.from_user.id):
        await message.answer(kit.ui_text("mirror_waiting", WAIT_TEXT), parse_mode="HTML")


@router.callback_query()
async def any_button(call: CallbackQuery) -> None:
    await call.answer("⏳ Основной бот обновляется, скоро пришлю новую ссылку.", show_alert=True)


async def main() -> None:
    kit.setup_logging()
    token = os.environ.get("BOT_TOKEN", "")
    if not token:
        raise SystemExit("BOT_TOKEN не задан")
    bots = baksi_mirrors.create(token, session=kit.session(), default=DefaultBotProperties(parse_mode="HTML"))
    dp = Dispatcher()
    hub = await baksi_mirrors.setup(dp, bots)
    dp.include_router(router)
    await kit.ready(bots[0])
    try:
        await dp.start_polling(*hub.polling_bots(), allowed_updates=dp.resolve_used_update_types())
    finally:
        await hub.close()
        await bots[0].session.close()


if __name__ == "__main__":
    asyncio.run(main())
