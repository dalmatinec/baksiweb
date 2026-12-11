"""События каналов и групп: бота добавили/выкинули/дали права, вступления, заявки, миграция группы."""
from html import escape

from aiogram import F, Router
from aiogram.enums import ChatMemberStatus
from aiogram.exceptions import TelegramAPIError
from aiogram.types import ChatJoinRequest, ChatMemberAdministrator, ChatMemberUpdated, Message

from ..app import App
from ..store import now
from ..ui import button, markup

router = Router(name="chats")

DISCOVER_AGAIN = 600  # неизвестный чат, где бот не админ, перепроверяем не чаще раза в 10 минут
_checked: dict[int, float] = {}


async def discover(app: App, chat_id: int, chat=None) -> None:
    """Бот уже стоит в чате, но Линк про него не знает (добавили, пока бот не работал, или это чат прежнего
    основного бота). Любое событие из такого чата - повод спросить у Telegram, админ ли там бот, и подключить."""
    import time
    if chat_id in app.store.chats:
        return
    t = time.monotonic()
    if t - _checked.get(chat_id, -DISCOVER_AGAIN) < DISCOVER_AGAIN:
        return
    _checked[chat_id] = t
    try:
        if chat is None:  # при запуске: знаем только id (чат привязан к кнопке)
            chat = await app.bot.get_chat(chat_id)
        me = await app.bot.get_chat_member(chat_id, app.bot.id)
    except TelegramAPIError:
        return
    if not _in_chat(me):
        return
    can_invite = isinstance(me, ChatMemberAdministrator) and bool(me.can_invite_users)
    title = chat.title or str(chat_id)
    await app.db.execute(
        "INSERT INTO chats(id, title, type, username, can_invite, is_present, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(id) DO UPDATE SET title = excluded.title, type = excluded.type, username = excluded.username, "
        "can_invite = excluded.can_invite, is_present = excluded.is_present, updated_at = excluded.updated_at",
        (chat_id, title, chat.type, chat.username, int(can_invite), 1, now()),
    )
    await app.reload()
    if can_invite:
        await app.links.chat_restored(chat_id)
    await app.notify_admins(f"🔌 Нашёл чат {escape(title)}: бот там уже стоит"
                            + (" с правом приглашать, ссылки работают." if can_invite
                               else ", но без права «Пригласительные ссылки». Выдай его в админах чата."),
                            perm="links")


class ChatDiscovery:
    """Middleware: любое событие из группы или канала, которых нет в списке, - проверить и подключить."""

    def __init__(self, app: App) -> None:
        self.app = app

    async def __call__(self, handler, event, data):
        chat = data.get("event_chat")
        if chat is not None and chat.type in GROUPS and chat.id not in self.app.store.chats:
            import asyncio
            asyncio.create_task(discover(self.app, chat.id, chat))
        return await handler(event, data)


@router.channel_post()
async def channel_post(message: Message) -> None:
    """Посты каналов нужны только чтобы узнать о канале, где бот уже админ (см. ChatDiscovery)."""

GROUPS = {"group", "supergroup", "channel"}
GONE = {ChatMemberStatus.LEFT, ChatMemberStatus.KICKED}


def _in_chat(member) -> bool:
    if member.status == ChatMemberStatus.RESTRICTED:
        return bool(getattr(member, "is_member", False))
    return member.status not in GONE


async def _tell(app: App, user_id: int, html: str, cb: str | None = None, label: str = "") -> None:
    kb = markup([[button(label, cb=cb)]]) if cb else None
    try:
        await app.bot.send_message(user_id, html, reply_markup=kb)
    except TelegramAPIError:
        pass


@router.message(F.chat_shared, F.chat.type == "private")
async def chat_picked(message: Message, app: App) -> None:
    """Админ выбрал канал или группу кнопкой «➕ Добавить»: Telegram уже сделал бота там админом. Регистрируем."""
    from aiogram.types import ReplyKeyboardRemove
    if app.perms(message.from_user.id) is None:
        return
    chat_id = message.chat_shared.chat_id
    try:
        chat = await app.bot.get_chat(chat_id)
        me = await app.bot.get_chat_member(chat_id, app.bot.id)
    except TelegramAPIError as e:
        await message.answer(f"Не получилось проверить чат: {escape(e.message)}", reply_markup=ReplyKeyboardRemove())
        return
    present = _in_chat(me)
    can_invite = isinstance(me, ChatMemberAdministrator) and bool(me.can_invite_users)
    title = chat.title or message.chat_shared.title or str(chat_id)
    await app.db.execute(
        "INSERT INTO chats(id, title, type, username, can_invite, is_present, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(id) DO UPDATE SET title = excluded.title, type = excluded.type, username = excluded.username, "
        "can_invite = excluded.can_invite, is_present = excluded.is_present, updated_at = excluded.updated_at",
        (chat_id, title, chat.type, chat.username, int(can_invite), int(present), now()),
    )
    await app.reload()
    if can_invite:
        await app.links.chat_restored(chat_id)
        text = (f"✅ {escape(title)} подключён, бот там админ с правом приглашать.\n"
                "Привязать к кнопке: /admin → 🔗 Кнопки → кнопка → 🔄 Чат → 📋 Выбрать из подключённых.")
    else:
        text = f"⚠️ {escape(title)}: бот там есть, но без права «Пригласительные ссылки». Выдай его в админах чата."
    await message.answer(text, reply_markup=ReplyKeyboardRemove())


@router.my_chat_member(F.chat.type == "private")
async def private_status(event: ChatMemberUpdated, app: App) -> None:
    await app.mark_blocked(event.chat.id, event.new_chat_member.status == ChatMemberStatus.KICKED)


@router.my_chat_member(F.chat.type.in_(GROUPS))
async def bot_status(event: ChatMemberUpdated, app: App) -> None:
    chat, new = event.chat, event.new_chat_member
    present = new.status not in GONE
    can_invite = isinstance(new, ChatMemberAdministrator) and bool(new.can_invite_users)
    title = chat.title or str(chat.id)
    await app.db.execute(
        "INSERT INTO chats(id, title, type, username, can_invite, is_present, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(id) DO UPDATE SET title = excluded.title, type = excluded.type, username = excluded.username, "
        "can_invite = excluded.can_invite, is_present = excluded.is_present, updated_at = excluded.updated_at",
        (chat.id, title, chat.type, chat.username, int(can_invite), int(present), now()),
    )
    await app.reload()

    actor = event.from_user
    is_admin = app.perms(actor.id) is not None
    pending = app.pending_bind(actor.id) if is_admin else None
    t = escape(title)

    if not can_invite:
        reason = "бота убрали из чата" if not present else "у бота нет права Приглашать пользователей"
        await app.links.chat_failed(chat.id, reason)
        if not present:
            await app.links.forget_if_dead(chat.id)
        if pending and present and new.status != ChatMemberStatus.MEMBER:
            await _tell(app, actor.id, f"Я в {t}, но без права Приглашать пользователей. Выдай его - и привяжусь.")
        return  # статус member: права обычно приходят следующим событием

    await app.links.chat_restored(chat.id)
    if pending is None:
        if is_admin:
            await _tell(app, actor.id, f"✅ Я админ в {t}.\nПривязать к кнопке: /admin → 🔗 Кнопки → кнопка → "
                                       "🔄 Чат → 📋 Выбрать из подключённых.")
        return

    app.pending_binds.pop(actor.id, None)
    if pending.kind == "item" and pending.ref in app.store.items:
        await app.links.bind(pending.ref, chat.id)
        item = app.store.items[pending.ref]
        await app.log_action(actor.id, "item.bind", f"{item.id}: {title}",
                             f"{escape(actor.first_name or str(actor.id))}: кнопка {escape(item.label)} → {t}")
        await _tell(app, actor.id, f"✅ Кнопка {escape(item.label)} теперь ведёт в {t}.",
                    f"a:item:{item.id}", "🔗 Открыть кнопку")


@router.chat_member()
async def member_changed(event: ChatMemberUpdated, app: App) -> None:
    if event.invite_link is None:
        return
    if _in_chat(event.new_chat_member) and not _in_chat(event.old_chat_member):
        link, user_id = event.invite_link.invite_link, event.new_chat_member.user.id
        await app.links.register_join(event.chat.id, link, user_id)


@router.chat_join_request()
async def join_request(req: ChatJoinRequest, app: App) -> None:
    if req.invite_link is None:
        return
    if not app.store.setting("auto_approve", 0):
        return  # заявки принимают админы канала вручную
    link = req.invite_link.invite_link
    owner = await app.links.owner_of(link)
    if owner is None:
        return  # не наша ссылка: решают админы чата
    try:
        if owner and owner != req.from_user.id:
            await req.decline()  # ссылку переслали другому
        else:
            await req.approve()
    except TelegramAPIError:
        pass


@router.message(F.migrate_to_chat_id)
async def group_migrated(message: Message, app: App) -> None:
    """Группа стала супергруппой - у неё новый id, переносим привязки."""
    old, new = message.chat.id, message.migrate_to_chat_id
    await app.db.execute(
        "INSERT OR REPLACE INTO chats(id, title, type, username, can_invite, is_present, updated_at) "
        "SELECT ?, title, 'supergroup', username, can_invite, is_present, ? FROM chats WHERE id = ?", (new, now(), old))
    await app.db.execute("DELETE FROM chats WHERE id = ?", (old,))
    await app.db.execute("UPDATE items SET chat_id = ? WHERE chat_id = ?", (new, old))
    await app.reload()
