"""Хаб-бот: каталог, покупка, мои боты, кошелёк, рефералы, вход в веб, админ-команды.

Все экраны редактируют одно сообщение (без спама в чате). Токен, присланный пользователем, сразу удаляется из чата.
"""
from __future__ import annotations

import asyncio
import html
import json
import logging
import time
from typing import Any
from urllib.parse import quote

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.filters import Command, CommandObject, CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (CallbackQuery, InlineKeyboardMarkup, ManagedBotUpdated, Message, ReplyKeyboardMarkup,
                           ReplyKeyboardRemove)

from ..app import App
from ..billing import BillingError, InsufficientFunds, money, parse_money
from ..catalog import plan_label
from ..crypto import new_token
from ..cryptopay import PaymentError
from ..db import now
from ..instances import InstanceError
from .ui import b, kb

log = logging.getLogger("baksi.hub")
router = Router(name="hub")

STATUS_EMOJI = {"running": "🟢", "waiting_bind": "🟡", "setup": "⚪️", "starting": "🔵", "restarting": "🔵",
                "crashed": "🔴", "token_invalid": "🔴", "stopped": "⏸", "frozen": "🧊", "expired": "⛔️",
                "queued": "🕓", "unavailable": "⚠️"}
TOPUP_PRESETS = (500, 1000, 2500, 5000, 10000)


class Form(StatesGroup):
    token = State()
    topup_amount = State()
    promo = State()
    balance_promo = State()
    broadcast = State()
    design_text = State()
    design_button = State()
    mirror_token = State()


def esc(text: Any) -> str:
    return html.escape(str(text or ""))


def fmt_date(ts: int | None) -> str:
    return time.strftime("%d.%m.%Y", time.localtime(ts)) if ts else "—"


async def render(target: Message | CallbackQuery, text: str, markup: InlineKeyboardMarkup | None = None) -> None:
    if isinstance(target, CallbackQuery):
        try:
            await target.message.edit_text(text, reply_markup=markup, disable_web_page_preview=True)
        except TelegramBadRequest as exc:
            if "not modified" not in exc.message:
                await target.message.answer(text, reply_markup=markup, disable_web_page_preview=True)
        try:
            await target.answer()
        except TelegramBadRequest:
            pass  # на кнопку уже ответили раньше (например, «Перезапускаю») или она устарела
    else:
        await target.answer(text, reply_markup=markup, disable_web_page_preview=True)


async def user_of(app: App, event: Message | CallbackQuery, ref: int | None = None) -> Any:
    u = event.from_user
    row, _ = await app.billing.ensure_user(u.id, u.username, u.first_name, ref)
    return row


# --- главное меню ---------------------------------------------------------------
async def main_menu(app: App, target: Message | CallbackQuery) -> None:
    user = await user_of(app, target)
    bots = await app.instances.for_user(user["id"])
    running = sum(1 for i in bots if i["status"] in ("running", "waiting_bind"))
    d = app.design
    text = d.text("main", бренд=esc(app.cfg.brand), баланс=money(user["balance"]),
                  ботов=f"{len(bots)}" + (f" · работают {running}" if bots else ""), id=user["id"],
                  имя=esc(user["first_name"] or ""))
    support = await app.db.get_setting("support_url", "")
    rows = [[d.button("h_cat", "cat")]]
    if app.miniapp_url:
        rows.append([d.button("h_app", web_app=app.miniapp_url)])
    middle = [d.button("h_my", "my"), d.button("h_wallet", "wallet"),
              d.button("h_web", "web") if app.cfg.public_url else None, d.button("h_ref", "ref"),
              d.button("h_sec", "sec")]
    middle = [x for x in middle if x]
    cols = d.cols("main_cols", 2)
    rows += [middle[i:i + cols] for i in range(0, len(middle), cols)]
    if support:
        rows.append([d.button("h_support", url=support)])
    if app.is_owner(user["id"]):
        rows.append([d.button("h_admin", "adm")])
    await render(target, text, kb(*rows))


@router.message(CommandStart())
async def start(message: Message, command: CommandObject, app: App, state: FSMContext) -> None:
    await state.clear()
    arg = (command.args or "").strip()
    ref = int(arg[1:]) if arg.startswith("r") and arg[1:].isdigit() else None
    user = await user_of(app, message, ref)
    if user["banned"]:
        await message.answer("Доступ к сервису ограничен. Если это ошибка, напишите в поддержку.")
        return
    if arg == "login":
        await web_login(message, app)
        return
    if arg[:3] in ("su_", "rs_", "mv_"):
        from .security import account_link
        await account_link(message, app, arg[:2], arg[3:])
        return
    if arg.startswith("b") and app.catalog.get(arg[1:]):
        await product_card(message, app, arg[1:])
        return
    await main_menu(app, message)


@router.callback_query(F.data == "home")
async def home(call: CallbackQuery, app: App, state: FSMContext) -> None:
    await state.clear()
    await main_menu(app, call)


@router.callback_query(F.data == "noop")
async def noop(call: CallbackQuery) -> None:
    await call.answer()


# --- каталог --------------------------------------------------------------------
@router.callback_query(F.data == "cat")
async def catalog(call: CallbackQuery, app: App) -> None:
    products = await app.catalog.products()
    if not products:
        await render(call, "Каталог готовится: скоро здесь появятся боты.", kb([b("⬅️ Назад", "home")]))
        return
    lines = [app.design.text("catalog") + "\n"]
    rows = []
    for p in products:
        price = f"{money(p['month_price'])} / месяц" if p["month_price"] else f"от {money(p['min_price'])}"
        lines.append(f"<b>{esc(p['title'])}</b> · {esc(p['tagline'])}\n{price}")
        rows.append([b(f"{p['title']} · {price}", f"p:{p['slug']}")])
    rows.append([b("⬅️ Назад", "home")])
    await render(call, "\n\n".join(lines), kb(*rows))


async def product_card(target: Message | CallbackQuery, app: App, slug: str, instance_id: int | None = None) -> None:
    products = {p["slug"]: p for p in await app.catalog.products()}
    p = products.get(slug)
    if not p:
        await render(target, "Этот бот сейчас недоступен.", kb([b("⬅️ Каталог", "cat")]))
        return
    user = await user_of(app, target)
    text = [f"<b>{esc(p['title'])}</b> · {esc(p['tagline'])}", "", esc(p["description"])]
    if p["how"]:
        text += ["", "<b>Как работает</b>"] + [f"{i}. {esc(s)}" for i, s in enumerate(p["how"], 1)]
    if p["features"]:
        text += ["", "<b>Возможности</b>"] + [f"• {esc(s)}" for s in p["features"]]
    text += ["", f"💰 Баланс: {money(user['balance'])}"]
    suffix = f":{instance_id}" if instance_id else ""
    plan_buttons = [b(f"{plan_label(pl['days'])} · {money(pl['price'])}", f"buy:{slug}:{pl['days']}{suffix}")
                    for pl in p["plans"]]
    rows = [plan_buttons[i:i + 2] for i in range(0, len(plan_buttons), 2)]
    if not instance_id and await app.billing.trial_available(user["id"], slug):
        rows.append([b(f"🎁 Попробовать {plan_label(p['trial_days'])} бесплатно", f"trial:{slug}", style="success")])
    rows.append([b("⬅️ Назад", f"bot:{instance_id}" if instance_id else "cat")])
    await render(target, "\n".join(text), kb(*rows))


@router.callback_query(F.data.startswith("p:"))
async def product(call: CallbackQuery, app: App) -> None:
    await product_card(call, app, call.data[2:])


@router.callback_query(F.data.startswith("renew:"))
async def renew(call: CallbackQuery, app: App) -> None:
    try:
        inst = await app.instances.get(int(call.data.split(":")[1]), call.from_user.id)
    except InstanceError as exc:
        await call.answer(str(exc), show_alert=True)
        return
    await product_card(call, app, inst["product"], inst["id"])


def _parse_buy(data: str) -> tuple[str, int, int | None]:
    parts = data.split(":")
    return parts[1], int(parts[2]), (int(parts[3]) if len(parts) > 3 and parts[3] else None)


async def checkout(target: Message | CallbackQuery, app: App, state: FSMContext, slug: str, days: int,
                   instance_id: int | None) -> None:
    user = await user_of(app, target)
    data = await state.get_data()
    promo = data.get("promo") if data.get("promo_for") == slug else None
    try:
        q = await app.billing.quote(user["id"], slug, days, promo)
    except BillingError as exc:
        await render(target, str(exc), kb([b("⬅️ Каталог", "cat")]))
        return
    module = app.catalog.get(slug)
    await state.update_data(checkout=[slug, days, instance_id])
    lines = [f"<b>{esc(module.title)} · {plan_label(days)}</b>", "",
             f"Тариф: {money(q.price)}"]
    if q.promo:
        lines.append(f"Промокод {esc(q.promo)}: −{money(q.discount)}")
    elif q.promo_error:
        lines.append(f"⚠️ {esc(q.promo_error)}")
    lines += [f"<b>К оплате: {money(q.total)}</b>", f"На балансе: {money(user['balance'])}"]
    suffix = f":{instance_id}" if instance_id else ""
    rows = []
    if user["balance"] >= q.total:
        rows.append([b(f"✅ Оплатить {money(q.total)} с баланса", f"pay:{slug}:{days}{suffix}", style="success")])
    else:
        need = q.total - user["balance"]
        lines.append(f"\nНе хватает {money(need)}.")
        if app.pay.enabled:
            amount = max(need, 100)
            rows.append([b(f"💳 Пополнить на {money(amount)} и оплатить", f"tpi:{slug}:{days}{suffix}",
                           style="success")])
    rows.append([b("🏷 Ввести промокод", "promo")])
    rows.append([b("⬅️ Назад", f"bot:{instance_id}" if instance_id else f"p:{slug}")])
    await render(target, "\n".join(lines), kb(*rows))


@router.callback_query(F.data.startswith("buy:"))
async def buy(call: CallbackQuery, app: App, state: FSMContext) -> None:
    slug, days, iid = _parse_buy(call.data)
    await checkout(call, app, state, slug, days, iid)


@router.callback_query(F.data == "promo")
async def promo_ask(call: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(Form.promo)
    await call.message.answer("Отправьте промокод одним сообщением.")
    await call.answer()


@router.message(Form.promo, F.text)
async def promo_enter(message: Message, app: App, state: FSMContext) -> None:
    data = await state.get_data()
    co = data.get("checkout")
    await state.set_state(None)
    if not co:
        await main_menu(app, message)
        return
    await state.update_data(promo=message.text.strip().upper(), promo_for=co[0])
    await checkout(message, app, state, co[0], co[1], co[2])


@router.callback_query(F.data.startswith("pay:"))
async def pay(call: CallbackQuery, app: App, state: FSMContext) -> None:
    slug, days, iid = _parse_buy(call.data)
    data = await state.get_data()
    promo = data.get("promo") if data.get("promo_for") == slug else None
    try:
        instance_id = await app.billing.purchase(call.from_user.id, slug, days, promo, iid)
    except InsufficientFunds:
        await call.answer("Не хватает средств на балансе", show_alert=True)
        return
    except BillingError as exc:
        await call.answer(str(exc), show_alert=True)
        return
    await state.update_data(promo=None, promo_for=None, checkout=None)
    app.sup.poke()
    await call.answer("Оплачено ✅")
    await bot_card(call, app, instance_id, state)


@router.callback_query(F.data.startswith("tpi:"))
async def topup_and_buy(call: CallbackQuery, app: App, state: FSMContext) -> None:
    slug, days, iid = _parse_buy(call.data)
    data = await state.get_data()
    promo = data.get("promo") if data.get("promo_for") == slug else None
    user = await user_of(app, call)
    try:
        q = await app.billing.quote(user["id"], slug, days, promo)
        need = max(q.total - user["balance"], 100)
    except BillingError as exc:
        await call.answer(str(exc), show_alert=True)
        return
    back = f"buy:{slug}:{days}" + (f":{iid}" if iid else "")
    await choose_method(call, app, state, need, {"action": "purchase", "product": slug, "days": days,
                                                  "promo": q.promo, "instance_id": iid}, back)


@router.callback_query(F.data.startswith("trial:"))
async def trial(call: CallbackQuery, app: App, state: FSMContext) -> None:
    try:
        instance_id = await app.billing.start_trial(call.from_user.id, call.data.split(":", 1)[1])
    except BillingError as exc:
        await call.answer(str(exc), show_alert=True)
        return
    await call.answer("Пробный период активирован 🎁")
    await bot_card(call, app, instance_id, state)


# --- мои боты -------------------------------------------------------------------
@router.callback_query(F.data == "my")
async def my_bots(call: CallbackQuery, app: App, state: FSMContext) -> None:
    await state.set_state(None)
    bots = await app.instances.for_user(call.from_user.id)
    if not bots:
        await render(call, "У вас пока нет ботов. Выберите первого в каталоге.",
                     kb([b("🛒 Каталог ботов", "cat", style="success")], [b("⬅️ Назад", "home")]))
        return
    rows, lines = [], ["<b>Мои боты</b>\n"]
    for inst in bots:
        v = app.instances.view(inst)
        until = "навсегда" if v["forever"] else f"до {fmt_date(v['expires_at'])}"
        name = f"@{v['bot_username']}" if v["bot_username"] else "без токена"
        lines.append(f"{STATUS_EMOJI.get(v['status'], '•')} <b>{esc(v['title'])}</b> {esc(name)} · "
                     f"{esc(v['status_text'])} · {until}")
        rows.append([b(f"{STATUS_EMOJI.get(v['status'], '•')} {v['title']} · {name}", f"bot:{inst['id']}")])
    rows.append([b("➕ Новый бот", "cat", style="success")])
    rows.append([b("⬅️ Назад", "home")])
    await render(call, "\n".join(lines), kb(*rows))


async def bot_card(target: Message | CallbackQuery, app: App, instance_id: int, state: FSMContext) -> None:
    await state.set_state(None)
    uid = target.from_user.id
    try:
        inst = await app.instances.get(instance_id, uid)
    except InstanceError as exc:
        await render(target, str(exc), kb([b("⬅️ Мои боты", "my")]))
        return
    v = app.instances.view(inst)
    name = f"@{esc(v['bot_username'])}" if v["bot_username"] else "токен не подключён"
    if v["forever"]:
        sub = "навсегда"
    elif v["trial"]:
        sub = f"пробный до {fmt_date(v['expires_at'])}"
    else:
        sub = f"до {fmt_date(v['expires_at'])}"
    lines = [f"<b>{esc(v['title'])}</b> · {name}",
             f"{STATUS_EMOJI.get(v['status'], '•')} {esc(v['status_text'])}" +
             (f": {esc(v['status_note'])}" if v["status_note"] and v["status"] not in ("running", "setup") else ""),
             f"📅 Подписка: {sub}"]
    if not v["forever"] and not v["trial"]:
        lines.append(f"🔄 Автопродление: {'вкл' if v['auto_renew'] else 'выкл'}"
                     + (f" ({esc(v['plan_label'])})" if v["plan_label"] else ""))
    rows: list[list] = []
    quick = bool(app.quick and app.quick.enabled)
    if not v["has_token"]:
        if quick:
            lines += ["", "<b>Подключите бота</b>",
                      "Нажмите «⚡️ Создать бота»: Telegram сам создаст его, имя и адрес уже придуманы. "
                      "Или вставьте токен своего бота из @BotFather."]
            rows.append([b("⚡️ Создать бота в 1 клик", f"qb:{instance_id}:main", style="success")])
            rows.append([b("🔑 Вставить токен", f"tok:{instance_id}")])
        else:
            lines += ["", "<b>Подключите бота</b>",
                      "1. Откройте @BotFather → /newbot, придумайте имя и юзернейм.",
                      "2. Скопируйте токен и отправьте сюда кнопкой ниже."]
            rows.append([b("🔑 Вставить токен", f"tok:{instance_id}", style="success")])
    elif v["status"] == "token_invalid":
        lines += ["", "Telegram отклонил токен. Данные сохранены: создайте нового бота или вставьте новый токен."]
        if quick:
            rows.append([b("⚡️ Новый бот в 1 клик", f"qb:{instance_id}:main", style="success")])
        rows.append([b("🔑 Вставить новый токен", f"tok:{instance_id}", style=None if quick else "danger")])
    mirrors = await app.instances.mirrors(instance_id) if v["has_token"] else []
    people_n = sum(1 for m in mirrors if m["created_by"] and not m["bad"])
    mirrors = [m for m in mirrors if not m["created_by"]]  # личные зеркала людей - только счётчиком
    live = [m for m in mirrors if not m["bad"]]
    if v["token_bad"] and (live or people_n):
        lines += ["", "⚠️ <b>Основного бота снесли.</b> Зеркала просят людей подождать"
                      + (f": {', '.join('@' + esc(m['username']) for m in live)}" if live else "")
                      + (f" и ещё {people_n} от людей" if people_n else "") + ".",
                  "Вставьте токен нового бота или сделайте основным зеркало: всем людям зеркал придёт новая ссылка."]
        if quick:
            rows.append([b("⚡️ Новый основной в 1 клик", f"qb:{instance_id}:main", style="success")])
        rows.append([b("🔑 Вставить новый токен", f"tok:{instance_id}", style=None if quick else "danger")])
    elif live or people_n:
        lines.append("🪞 Зеркала: " + ", ".join(["@" + esc(m["username"]) for m in live] +
                                               ([f"от людей {people_n}"] if people_n else [])))
    if v["bot_changed"]:
        lines += ["", f"🔄 <b>Подключён новый бот вместо @{esc(v['bot_changed']['old'] or '—')}.</b> Что сделать:",
                  esc(v["bot_changed"]["hint"])]
    if v["needs_bind"] and v["has_token"]:
        if v["group"]:
            lines.append(f"👥 Группа: {esc(v['group']['title'])}")
        else:
            lines += ["", f"<b>Привяжите группу</b>\n{esc(v['bind_hint'] or 'Добавьте бота в группу и отправьте туда:')}",
                      f"<code>/bind {v['bind_code']}</code>"]
        rows.append([b(f"📋 Скопировать /bind {v['bind_code']}", copy=f"/bind {v['bind_code']}")])
    if v["has_token"] and v["bot_username"]:
        rows.append([b("↗️ Открыть бота", url=f"https://t.me/{v['bot_username']}")])
    rows.append([b("💳 Продлить" if not v["forever"] else "♾ Бессрочно", f"renew:{instance_id}" if not v["forever"]
                   else "noop", style="success" if v["status"] == "expired" else None),
                 b("🔄 Автопродление: " + ("вкл" if v["auto_renew"] else "выкл"), f"ar:{instance_id}")
                 if not v["forever"] and not v["trial"] else None])
    if v["has_token"]:
        rows.append([b("▶️ Запустить", f"resume:{instance_id}", style="success") if v["paused"]
                     else b("⏸ Остановить", f"pause:{instance_id}"),
                     b("🔁 Перезапустить", f"restart:{instance_id}")])
        rows.append([b("🔑 Сменить токен", f"tok:{instance_id}"),
                     b(f"🪞 Зеркала ({len(live) + people_n})" if live or people_n else "🪞 Зеркала", f"mir:{instance_id}")])
        if app.is_owner(uid):
            rows.append([b("📜 Логи", f"logs:{instance_id}")])
    bool_settings = [s for s in v["settings_schema"] if s["type"] == "bool"]
    for s in bool_settings:
        on = v["settings"].get(s["key"], s["default"])
        rows.append([b(f"{'✅' if on else '⬜️'} {s['label']}", f"set:{instance_id}:{s['key']}")])
    if app.cfg.public_url and len(bool_settings) < len(v["settings_schema"]):
        lines.append("\n⚙️ Остальные настройки - в веб-кабинете.")
    rows.append([b("🗑 Удалить", f"del:{instance_id}", style="danger"), b("⬅️ Мои боты", "my")])
    await render(target, "\n".join(lines), kb(*rows))


@router.callback_query(F.data.startswith("bot:"))
async def bot_open(call: CallbackQuery, app: App, state: FSMContext) -> None:
    await bot_card(call, app, int(call.data.split(":")[1]), state)


async def _action(call: CallbackQuery, app: App, state: FSMContext, coro, ok: str) -> None:
    iid = int(call.data.split(":")[1])
    try:
        await coro(iid)
    except (InstanceError, BillingError) as exc:
        await call.answer(str(exc), show_alert=True)
        return
    await call.answer(ok)
    await asyncio.sleep(0.6)  # дать супервизору обновить статус
    await bot_card(call, app, iid, state)


@router.callback_query(F.data.startswith("ar:"))
async def toggle_autorenew(call: CallbackQuery, app: App, state: FSMContext) -> None:
    uid = call.from_user.id

    async def go(iid: int) -> None:
        inst = await app.instances.get(iid, uid)
        await app.instances.set_flag(uid, iid, "auto_renew", not inst["auto_renew"])
    await _action(call, app, state, go, "Готово")


@router.callback_query(F.data.startswith("pause:"))
async def pause(call: CallbackQuery, app: App, state: FSMContext) -> None:
    await _action(call, app, state, lambda iid: app.instances.set_flag(call.from_user.id, iid, "paused", True),
                  "Бот остановлен")


@router.callback_query(F.data.startswith("resume:"))
async def resume(call: CallbackQuery, app: App, state: FSMContext) -> None:
    await _action(call, app, state, lambda iid: app.instances.set_flag(call.from_user.id, iid, "paused", False),
                  "Бот запускается")


@router.callback_query(F.data.startswith("restart:"))
async def restart(call: CallbackQuery, app: App, state: FSMContext) -> None:
    await _action(call, app, state, lambda iid: app.instances.restart(call.from_user.id, iid), "Перезапускаю")


@router.callback_query(F.data.startswith("set:"))
async def toggle_setting(call: CallbackQuery, app: App, state: FSMContext) -> None:
    _, iid_raw, key = call.data.split(":", 2)
    iid = int(iid_raw)
    try:
        inst = await app.instances.get(iid, call.from_user.id)
        view = app.instances.view(inst)
        schema = {s["key"]: s for s in view["settings_schema"]}
        current = view["settings"].get(key, schema.get(key, {}).get("default"))
        await app.instances.update_settings(call.from_user.id, iid, {key: not current})
    except InstanceError as exc:
        await call.answer(str(exc), show_alert=True)
        return
    await call.answer("Сохранено")
    await bot_card(call, app, iid, state)


@router.callback_query(F.data.startswith("logs:"))
async def logs(call: CallbackQuery, app: App) -> None:
    iid = int(call.data.split(":")[1])
    if not app.is_owner(call.from_user.id):
        await call.answer()
        return
    lines = app.sup.logs(iid, 25)
    body = esc("\n".join(line[-160:] for line in lines))[-3500:] or "Логов пока нет."
    await render(call, f"<b>Последние события</b>\n<pre>{body}</pre>",
                 kb([b("🔄 Обновить", f"logs:{iid}"), b("⬅️ Назад", f"bot:{iid}")]))


@router.callback_query(F.data.startswith("del:"))
async def delete_ask(call: CallbackQuery, app: App) -> None:
    iid = int(call.data.split(":")[1])
    await render(call, "Удалить бота? Он остановится сразу, оставшиеся дни подписки не возвращаются. "
                       "Данные хранятся 3 дня, потом удаляются.",
                 kb([b("🗑 Да, удалить", f"delok:{iid}", style="danger"), b("Отмена", f"bot:{iid}")]))


@router.callback_query(F.data.startswith("delok:"))
async def delete_ok(call: CallbackQuery, app: App, state: FSMContext) -> None:
    iid = int(call.data.split(":")[1])
    try:
        await app.instances.delete(call.from_user.id, iid)
    except InstanceError as exc:
        await call.answer(str(exc), show_alert=True)
        return
    await call.answer("Бот удалён")
    await my_bots(call, app, state)


@router.callback_query(F.data.startswith("tok:"))
async def token_ask(call: CallbackQuery, app: App, state: FSMContext) -> None:
    iid = int(call.data.split(":")[1])
    await state.set_state(Form.token)
    await state.update_data(token_for=iid)
    await call.message.answer("Отправьте токен бота из @BotFather одним сообщением.\n"
                              "Сообщение с токеном я сразу удалю из чата.",
                              reply_markup=kb([b("Отмена", f"bot:{iid}")]))
    await call.answer()


@router.message(Form.token, F.text)
async def token_enter(message: Message, app: App, state: FSMContext) -> None:
    data = await state.get_data()
    iid = data.get("token_for")
    token = message.text.strip()
    try:
        await message.delete()
    except TelegramBadRequest:
        pass
    if not iid:
        await state.clear()
        return
    wait = await message.answer("Проверяю токен…")
    try:
        info = await app.instances.set_token(message.from_user.id, iid, token)
    except InstanceError as exc:
        await wait.edit_text(f"❌ {esc(exc)}\n\nОтправьте токен ещё раз.", reply_markup=kb([b("Отмена", f"bot:{iid}")]))
        return
    await state.set_state(None)
    await wait.edit_text(f"✅ Бот @{esc(info.username)} подключён и запускается.")
    await bot_card(message, app, iid, state)


# --- зеркала --------------------------------------------------------------------
MIRRORS_ABOUT = ("🪞 <b>Зеркала</b>\n"
                 "Зеркало - ещё один бот с тем же меню, настройками и базой людей. Если Telegram снесёт основного, "
                 "зеркала продолжат работать, а когда вы вставите токен нового основного, людям зеркал придёт "
                 "сообщение с его адресом.\n\n"
                 "Чтобы зеркало работало и в группе или канале бота, добавьте его туда админом, как основного.")


async def mirrors_screen(target: Message | CallbackQuery, app: App, iid: int, note: str = "") -> None:
    uid = target.from_user.id
    row = await app.instances.get(iid, None if app.is_owner(uid) else uid)
    all_mirrors = await app.instances.mirrors(iid)
    mirrors = [m for m in all_mirrors if not m["created_by"]]
    people = [m for m in all_mirrors if m["created_by"] and not m["bad"]]
    people_on = json.loads(row["settings"] or "{}").get("user_mirrors", True)
    lines = [MIRRORS_ABOUT, ""]
    if note:
        lines = [note, ""] + lines
    if row["trial"] or not app.sup.is_paid(row):
        lines.append("⚠️ Зеркала доступны после оплаты основного бота.")
    lines.append(f"Основной: @{esc(row['bot_username'] or '—')}" + (" ⛔️ снесён" if row["token_bad"] else ""))
    for m in mirrors:
        lines.append(f"{'⛔️' if m['bad'] else '✅'} @{esc(m['username'])}" + (" - снесён" if m["bad"] else ""))
    if not mirrors:
        lines.append("Ваших зеркал пока нет.")
    lines += ["", f"👥 <b>Зеркала от людей</b>: {'вкл' if people_on else 'выкл'}, создано {len(people)}.",
              "Любой человек в боте может командой /mirror в 1 клик создать себе личное зеркало. Если основного "
              "заблокируют, у каждого останется свой вход.",
              "🧹 Нерабочие зеркала и личные зеркала без единого нажатия 15 дней удаляются сами."]
    rows: list[list] = []
    for m in mirrors:
        rows.append([b(f"⭐ Основным: @{m['username']}", f"mirp:{iid}:{m['id']}") if not m["bad"] else
                     b(f"@{m['username']}", "noop"),
                     b("🗑", f"mird:{iid}:{m['id']}", style="danger")])
    if app.quick and app.quick.enabled:
        rows.append([b("⚡️ Зеркало в 1 клик", f"qb:{iid}:mirror", style="success")])
        rows.append([b("🔑 Зеркало по токену", f"mira:{iid}")])
    else:
        rows.append([b("➕ Добавить зеркало", f"mira:{iid}", style="success")])
    rows.append([b(f"👥 Зеркала от людей: {'вкл' if people_on else 'выкл'}", f"mirpp:{iid}")])
    rows.append([b("⬅️ К боту", f"bot:{iid}")])
    await render(target, "\n".join(lines), kb(*rows))


@router.callback_query(F.data.startswith("mirpp:"))
async def mirror_people_toggle(call: CallbackQuery, app: App) -> None:
    iid = int(call.data.split(":")[1])
    uid = call.from_user.id
    try:
        row = await app.instances.get(iid, None if app.is_owner(uid) else uid)
        on = not json.loads(row["settings"] or "{}").get("user_mirrors", True)
        await app.instances.set_people_mirrors(None if app.is_owner(uid) else uid, iid, on)
    except InstanceError as exc:
        await call.answer(str(exc), show_alert=True)
        return
    await call.answer("Люди смогут создавать зеркала" if on else "Создание зеркал людьми выключено")
    await mirrors_screen(call, app, iid)


@router.callback_query(F.data.startswith("mir:"))
async def mirrors_open(call: CallbackQuery, app: App, state: FSMContext) -> None:
    await state.set_state(None)
    try:
        await mirrors_screen(call, app, int(call.data.split(":")[1]))
    except InstanceError as exc:
        await call.answer(str(exc), show_alert=True)


@router.callback_query(F.data.startswith("mira:"))
async def mirror_add(call: CallbackQuery, app: App, state: FSMContext) -> None:
    iid = int(call.data.split(":")[1])
    await state.set_state(Form.mirror_token)
    await state.update_data(mirror_for=iid)
    await call.message.answer("Создайте нового бота в @BotFather (/newbot) и отправьте сюда его токен.\n"
                              "Сообщение с токеном я сразу удалю.",
                              reply_markup=kb([b("Отмена", f"mir:{iid}")]))
    await call.answer()


@router.message(Form.mirror_token, F.text)
async def mirror_token_enter(message: Message, app: App, state: FSMContext) -> None:
    iid = (await state.get_data()).get("mirror_for")
    token = message.text.strip()
    try:
        await message.delete()
    except TelegramBadRequest:
        pass
    if not iid:
        await state.clear()
        return
    wait = await message.answer("Проверяю токен…")
    try:
        info = await app.instances.add_mirror(message.from_user.id, iid, token)
    except InstanceError as exc:
        await wait.edit_text(f"❌ {esc(exc)}\n\nОтправьте токен ещё раз.", reply_markup=kb([b("Отмена", f"mir:{iid}")]))
        return
    await state.set_state(None)
    await wait.edit_text(f"✅ Зеркало @{esc(info.username)} подключено, бот перезапускается.")
    await mirrors_screen(message, app, iid)


@router.callback_query(F.data.startswith("mird:"))
async def mirror_delete(call: CallbackQuery, app: App) -> None:
    _, iid, mid = call.data.split(":")
    try:
        name = await app.instances.remove_mirror(call.from_user.id, int(iid), int(mid))
    except InstanceError as exc:
        await call.answer(str(exc), show_alert=True)
        return
    await call.answer(f"Зеркало @{name} удалено")
    await mirrors_screen(call, app, int(iid))


@router.callback_query(F.data.startswith("mirp:"))
async def mirror_promote(call: CallbackQuery, app: App) -> None:
    _, iid, mid = call.data.split(":")
    await call.answer("Переключаю…")
    try:
        info = await app.instances.promote_mirror(call.from_user.id, int(iid), int(mid))
    except InstanceError as exc:
        await call.message.answer(f"❌ {esc(exc)}")
        return
    await mirrors_screen(call, app, int(iid), f"⭐ Основной бот теперь @{esc(info.username)}.")


# --- бот в один клик -------------------------------------------------------------
QUICK_TEXT = "⚡️ Создать бота"


@router.callback_query(F.data.startswith("qb:"))
async def quick_start(call: CallbackQuery, app: App) -> None:
    _, iid, kind = call.data.split(":")
    if not (app.quick and app.quick.enabled):
        await call.answer("Сейчас недоступно, вставьте токен из @BotFather", show_alert=True)
        return
    try:
        r = await app.quick.start(call.from_user.id, int(iid), kind, owner=app.is_owner(call.from_user.id))
    except InstanceError as exc:
        await call.answer(str(exc), show_alert=True)
        return
    what = "зеркало" if kind == "mirror" else "бота"
    await call.message.answer(
        f"Нажмите кнопку <b>{QUICK_TEXT}</b> внизу. Telegram откроет окно, где уже всё заполнено:\n"
        f"имя: <b>{esc(r['name'])}</b>\nадрес: <b>@{esc(r['username'])}</b>\n\n"
        f"Можно поменять или сразу нажать «Создать». Как только Telegram создаст {what}, я подключу его сам.",
        reply_markup=ReplyKeyboardMarkup(keyboard=[[app.quick.button(r["name"], r["username"], QUICK_TEXT)]],
                                         resize_keyboard=True, one_time_keyboard=True))
    await call.answer()


@router.message(F.text == QUICK_TEXT)
async def quick_old_client(message: Message, app: App) -> None:
    """Старый Telegram не знает такой кнопки и присылает её текстом: даём ссылку на то же окно."""
    p = await app.quick.pending(message.from_user.id) if app.quick else None
    if not p:
        await message.answer("Откройте «Мои боты» и нажмите «⚡️ Создать бота» ещё раз.", reply_markup=ReplyKeyboardRemove())
        return
    inst = await app.instances.get(p["iid"])
    name, username = await app.quick.suggestion(inst, p["kind"])
    await message.answer("Ваш Telegram не показал окно создания. Обновите приложение или откройте ссылку:",
                         reply_markup=kb([b("⚡️ Создать бота", url=app.quick.link(name, username))]))


@router.managed_bot()
async def quick_created(update: ManagedBotUpdated, app: App, bot: Bot) -> None:
    uid = update.user.id
    if not app.quick:
        return
    try:
        status, info, iid = await app.quick.on_managed(uid, update.bot_user)
    except InstanceError as exc:
        try:  # человек из бота мог ни разу не открывать хаб - тогда написать ему нечем
            await bot.send_message(uid, f"❌ Бот @{esc(update.bot_user.username)} создан, но не подключился: "
                                        f"{esc(exc)}", reply_markup=ReplyKeyboardRemove())
        except TelegramBadRequest:
            pass
        except Exception:  # noqa: BLE001
            log.info("Не удалось сообщить %s об ошибке подключения бота: %s", uid, exc)
        return
    if status in ("refreshed", "people"):
        return  # сменили токен в @BotFather - подхватили молча; личное зеркало - человеку напишет сам бот
    if status == "attached":
        await bot.send_message(uid, f"✅ Бот @{esc(info.username)} создан и подключён, запускается.",
                               reply_markup=ReplyKeyboardRemove())
        await bot.send_message(uid, "Настройки и статус - в карточке бота.",
                               reply_markup=kb([b("🤖 Открыть карточку", f"bot:{iid}", style="primary"),
                                                b("↗️ Открыть бота", url=f"https://t.me/{info.username}")]))
        return
    # не знаем, куда подключать: предлагаем копии этого человека
    own = await app.db.all("SELECT * FROM instances WHERE user_id = ? AND deleted_at IS NULL ORDER BY id DESC", uid)
    rows = []
    for inst in own[:8]:
        module = app.catalog.get(inst["product"])
        title = module.title if module else inst["product"]
        if not inst["token_enc"] or inst["token_bad"]:
            rows.append([b(f"Подключить к «{title}»", f"qbu:{update.bot_user.id}:{inst['id']}:main")])
        elif inst["bot_username"]:
            rows.append([b(f"Зеркало для @{inst['bot_username']}", f"qbu:{update.bot_user.id}:{inst['id']}:mirror")])
    await bot.send_message(uid, f"✅ Бот @{esc(update.bot_user.username)} создан. Куда его подключить?" if rows else
                           f"✅ Бот @{esc(update.bot_user.username)} создан. Купите бота в каталоге, и я подключу его.",
                           reply_markup=kb(*rows) if rows else ReplyKeyboardRemove())


@router.callback_query(F.data.startswith("qbu:"))
async def quick_use(call: CallbackQuery, app: App, state: FSMContext) -> None:
    _, bot_id, iid, kind = call.data.split(":")
    try:
        info = await app.quick.attach(call.from_user.id, int(bot_id), int(iid), kind)
    except InstanceError as exc:
        await call.answer(str(exc), show_alert=True)
        return
    await call.answer(f"@{info.username} подключён")
    await bot_card(call, app, int(iid), state)


# --- кошелёк --------------------------------------------------------------------
@router.callback_query(F.data.in_({"wallet", "wallet:topup"}))
async def wallet(call: CallbackQuery, app: App, state: FSMContext) -> None:
    await state.set_state(None)
    user = await user_of(app, call)
    ops = await app.db.all("SELECT * FROM ledger WHERE user_id = ? ORDER BY id DESC LIMIT 6", user["id"])
    lines = [app.design.text("wallet", баланс=money(user["balance"]))]
    if ops:
        lines.append("\n<b>Последние операции</b>")
        lines += [f"{'+' if o['amount'] > 0 else ''}{money(o['amount'])} · {esc(o['note'])} · "
                  f"{fmt_date(o['created_at'])}" for o in ops]
    rows = []
    if pay_methods(app):
        presets = [b(money(c).replace(".00", ""), f"top:{c}") for c in TOPUP_PRESETS]
        rows += [presets[:3], presets[3:] + [b("Другая сумма", "top:custom")]]
    else:
        lines.append("\nПополнение пока недоступно, напишите в поддержку.")
    rows.append([b("🏷 Промокод на баланс", "bpromo")])
    rows.append([b("⬅️ Назад", "home")])
    await render(call, "\n".join(lines), kb(*rows))


def pay_methods(app: App) -> list[tuple[str, str]]:
    """Способы пополнения, которые сейчас включены: USDT напрямую (TON, TRC20) и CryptoBot."""
    labels = {"usdt_ton": "💎 USDT · сеть TON", "usdt_trc20": "🔺 USDT · TRC20", "ton": "💠 TON", "btc": "₿ Bitcoin"}
    methods = [(m, labels[m]) for m in (app.usdt.methods if app.usdt else [])]
    if app.pay.enabled:
        methods.append(("cryptobot", "🤖 @CryptoBot: USDT, TON, BTC и др."))
    return methods


async def choose_method(target: Message | CallbackQuery, app: App, state: FSMContext, cents: int,
                        intent: dict | None = None, back: str = "wallet") -> None:
    methods = pay_methods(app)
    if not methods:
        text = "Пополнение пока недоступно, напишите в поддержку."
        if isinstance(target, CallbackQuery):
            await target.answer(text, show_alert=True)
        else:
            await target.answer(text)
        return
    if len(methods) == 1:
        await create_invoice(target, app, methods[0][0], cents, intent, back)
        return
    await state.update_data(pay_intent=intent, pay_cents=cents, pay_back=back)
    await render(target, f"Пополнение на <b>{money(cents)}</b>. Чем оплатить?\n\n"
                         "Напрямую на кошелёк, без посредников: комиссия только сети. TON и BTC - по текущему курсу.",
                 kb(*[[b(label, f"tpv:{key}:{cents}", style="primary" if i == 0 else None)]
                      for i, (key, label) in enumerate(methods)], [b("⬅️ Назад", back)]))


@router.callback_query(F.data.startswith("tpv:"))
async def pay_method(call: CallbackQuery, app: App, state: FSMContext) -> None:
    _, method, cents = call.data.split(":")
    data = await state.get_data()
    same = data.get("pay_cents") == int(cents)
    await create_invoice(call, app, method, int(cents), data.get("pay_intent") if same else None,
                         data.get("pay_back", "wallet") if same else "wallet")


async def create_invoice(target: Message | CallbackQuery, app: App, method: str, cents: int,
                         intent: dict | None = None, back: str = "wallet") -> None:
    from ..usdtpay import UsdtError
    try:
        if app.usdt and method in app.usdt.methods:
            inv = await app.usdt.create(target.from_user.id, cents, method, intent)
        else:
            inv = await app.pay.create(target.from_user.id, cents, intent)
    except (PaymentError, UsdtError) as exc:
        if isinstance(target, CallbackQuery):
            await target.answer(str(exc), show_alert=True)
        else:
            await target.answer(f"❌ {esc(exc)}")
        return
    if app.usdt and method in app.usdt.methods:
        await render(target, app.usdt.instructions(inv), kb(
            [b("📋 Адрес", copy=inv["address"]), b(f"📋 Сумма {inv['crypto']}", copy=inv["crypto"])],
            [b("📋 Комментарий", copy=inv["comment"])] if inv["comment"] else None,
            [b("🔄 Я оплатил, проверить", f"uchk:{inv['id']}", style="success")],
            [b("⬅️ Кошелёк", "wallet")]))
        return
    after = ("как только оплата пройдёт, бот оплатится автоматически и придёт уведомление." if intent
             else "зачисление придёт автоматически в течение минуты.")
    await render(target, f"Счёт на <b>{money(inv['amount'])}</b>. Оплатите в @CryptoBot (USDT, TON, BTC и др.): {after}",
                 kb([b(f"💳 Оплатить {money(inv['amount'])}", url=inv["url"], style="success")],
                    [b("⬅️ Назад", back)]))


@router.callback_query(F.data.startswith("uchk:"))
async def usdt_check(call: CallbackQuery, app: App) -> None:
    inv_id = int(call.data.split(":")[1])
    row = await app.db.one("SELECT * FROM invoices WHERE id = ? AND user_id = ?", inv_id, call.from_user.id)
    if not row:
        await call.answer()
        return
    if row["status"] == "active":
        from ..jobs import handle_paid
        for done in await app.usdt.poll(force=True):
            await handle_paid(app, done)
        row = await app.db.one("SELECT * FROM invoices WHERE id = ?", inv_id)
    if row["status"] == "paid":
        await call.answer("Оплата получена ✅")
        await render(call, f"✅ <b>Счёт #{inv_id} оплачен</b>, баланс пополнен на {money(row['amount'])}.",
                     kb([b("💳 Кошелёк", "wallet")], [b("🏠 Главное меню", "home")]))
    elif row["status"] == "expired":
        await call.answer("Срок счёта истёк. Создайте новый, а если уже перевели - напишите в поддержку.", show_alert=True)
    else:
        await call.answer("Пока не вижу перевода. TON - секунды, TRC20 - 1–3 минуты, Bitcoin - 10–30 минут (нужно "
                          "подтверждение сети). Я проверяю сам каждые полминуты и пришлю уведомление.", show_alert=True)


@router.callback_query(F.data.startswith("top:"))
async def topup(call: CallbackQuery, app: App, state: FSMContext) -> None:
    arg = call.data.split(":")[1]
    if arg == "custom":
        await state.set_state(Form.topup_amount)
        await call.message.answer("Введите сумму в долларах, например 15 или 7.5")
        await call.answer()
        return
    await choose_method(call, app, state, int(arg))


@router.message(Form.topup_amount, F.text)
async def topup_amount(message: Message, app: App, state: FSMContext) -> None:
    cents = parse_money(message.text)
    if not cents:
        await message.answer("Не понял сумму. Напишите число, например 20")
        return
    await state.set_state(None)
    await choose_method(message, app, state, cents)


@router.callback_query(F.data == "bpromo")
async def balance_promo_ask(call: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(Form.balance_promo)
    await call.message.answer("Отправьте промокод одним сообщением.")
    await call.answer()


@router.message(Form.balance_promo, F.text)
async def balance_promo(message: Message, app: App, state: FSMContext) -> None:
    await state.set_state(None)
    try:
        amount = await app.billing.redeem_balance_promo(message.from_user.id, message.text)
    except BillingError as exc:
        await message.answer(f"❌ {esc(exc)}", reply_markup=kb([b("⬅️ Кошелёк", "wallet")]))
        return
    await message.answer(f"✅ На баланс зачислено {money(amount)}", reply_markup=kb([b("⬅️ Кошелёк", "wallet")]))


# --- рефералы и веб -------------------------------------------------------------
@router.callback_query(F.data == "ref")
async def referrals(call: CallbackQuery, app: App) -> None:
    user = await user_of(app, call)
    count = await app.db.value("SELECT COUNT(*) FROM users WHERE ref_by = ?", user["id"], default=0)
    percent = await app.db.get_setting("referral_percent", 0)
    link = f"https://t.me/{app.hub_username}?start=r{user['id']}"
    text = [f"<b>Реферальная программа</b>\n", f"Ваша ссылка:\n<code>{link}</code>\n",
            f"👥 Приглашено: {count}", f"💰 Заработано: {money(user['ref_earned'])}"]
    if percent:
        text.insert(1, f"Получайте {percent}% с каждого пополнения приглашённых на свой баланс.\n")
    await render(call, "\n".join(text), kb([b("📋 Скопировать ссылку", copy=link)], [b("⬅️ Назад", "home")]))


async def login_link(app: App, user_id: int, next_path: str = "/app") -> str:
    token = new_token(24)
    await app.db.run("INSERT INTO login_tokens(token_hash, user_id, expires_at) VALUES (?, ?, ?)",
                     app.vault.hash(token), user_id, now() + 600)
    return app.web_url(f"/auth/link?t={token}&next={quote(next_path, safe='/')}")


async def web_login(target: Message | CallbackQuery, app: App) -> None:
    if not app.cfg.public_url:
        await render(target, "Веб-кабинет ещё не подключён.", kb([b("⬅️ Назад", "home")]))
        return
    url = await login_link(app, target.from_user.id)
    await render(target, "Ссылка для входа в веб-кабинет. Она одноразовая и действует 10 минут, "
                         "никому её не пересылайте.",
                 kb([b("🌐 Войти в кабинет", url=url, style="primary")], [b("⬅️ Назад", "home")]))


@router.callback_query(F.data == "web")
async def web(call: CallbackQuery, app: App) -> None:
    await web_login(call, app)


# --- админка владельца ----------------------------------------------------------
async def admin_stats(app: App) -> str:
    ts = now()
    day = ts - ts % 86400
    month = ts - 30 * 86400
    users = await app.db.value("SELECT COUNT(*) FROM users", default=0)
    new_today = await app.db.value("SELECT COUNT(*) FROM users WHERE created_at >= ?", day, default=0)
    active = await app.db.value("SELECT COUNT(*) FROM instances WHERE deleted_at IS NULL AND (forever = 1 OR "
                                "(expires_at > ? AND expired_at IS NULL))", ts, default=0)
    trials = await app.db.value("SELECT COUNT(*) FROM instances WHERE deleted_at IS NULL AND trial = 1 AND "
                                "expires_at > ?", ts, default=0)
    topup_day = await app.db.value("SELECT SUM(amount) FROM ledger WHERE kind = 'topup' AND created_at >= ?", day,
                                   default=0)
    topup_month = await app.db.value("SELECT SUM(amount) FROM ledger WHERE kind = 'topup' AND created_at >= ?",
                                     month, default=0)
    problems = await app.db.value("SELECT COUNT(*) FROM instances WHERE deleted_at IS NULL AND status IN "
                                  "('crashed', 'token_invalid', 'queued')", default=0)
    t = app.sup.totals()
    return (f"<b>Админка {esc(app.cfg.brand)}</b>\n\n"
            f"👥 Клиентов: {users} (сегодня +{new_today})\n"
            f"🤖 Активных подписок: {active} (пробных {trials})\n"
            f"💵 Пополнения: сегодня {money(topup_day)}, за 30 дней {money(topup_month)}\n"
            f"⚙️ Процессов: {t['running']}, память {t['rss_mb']} МБ\n"
            f"🔴 Требуют внимания: {problems}\n\n"
            f"Команды: <code>/give ID сумма [комментарий]</code> - начислить (минус - списать)")


@router.callback_query(F.data == "adm")
async def admin(call: CallbackQuery, app: App) -> None:
    if not app.is_owner(call.from_user.id):
        await call.answer()
        return
    rows = []
    if app.cfg.public_url:
        rows.append([b("🌐 Веб-админка", "admweb", style="primary")])
    rows.append([b("🎨 Оформление ботов", "des", style="success")])
    rows.append([b("🛟 Надёжность и бэкапы", "ops"), b("📣 Рассылка", "admcast")])
    rows.append([b("🔄 Обновить", "adm"), b("⬅️ Назад", "home")])
    await render(call, await admin_stats(app), kb(*rows))


@router.callback_query(F.data == "admweb")
async def admin_web(call: CallbackQuery, app: App) -> None:
    if not app.is_owner(call.from_user.id):
        return
    url = await login_link(app, call.from_user.id, "/app#/admin")
    await render(call, "Одноразовая ссылка в веб-админку (10 минут).",
                 kb([b("🌐 Открыть", url=url, style="primary")], [b("⬅️ Назад", "adm")]))


@router.callback_query(F.data == "admbackup")
async def admin_backup(call: CallbackQuery, app: App) -> None:
    if not app.is_owner(call.from_user.id):
        return
    await call.answer("Делаю бэкап, пришлю файл в канал бэкапов или сюда")
    from ..jobs import run_backup
    name = await run_backup(app, send=True)
    if not name:
        await call.message.answer("❌ Бэкап не удался, смотрите логи.")


@router.callback_query(F.data == "admcast")
async def admin_cast_ask(call: CallbackQuery, app: App, state: FSMContext) -> None:
    if not app.is_owner(call.from_user.id):
        return
    await state.set_state(Form.broadcast)
    await call.message.answer("Пришлите сообщение для рассылки всем клиентам (текст, фото, видео - что угодно). "
                              "Оно уйдёт копией.", reply_markup=kb([b("Отмена", "adm")]))
    await call.answer()


@router.message(Form.broadcast)
async def admin_cast(message: Message, app: App, state: FSMContext, bot: Bot) -> None:
    if not app.is_owner(message.from_user.id):
        return
    await state.set_state(None)
    ids = [r["id"] for r in await app.db.all("SELECT id FROM users WHERE banned = 0 AND hub_blocked = 0")]
    status = await message.answer(f"Рассылка на {len(ids)} человек началась.")

    async def run() -> None:
        sent = failed = 0
        for uid in ids:
            try:
                await bot.copy_message(uid, message.chat.id, message.message_id)
                sent += 1
            except TelegramRetryAfter as exc:
                await asyncio.sleep(exc.retry_after + 1)
            except TelegramForbiddenError:
                failed += 1
                await app.db.run("UPDATE users SET hub_blocked = 1 WHERE id = ?", uid)
            except Exception:
                failed += 1
            await asyncio.sleep(0.05)
        await status.edit_text(f"Рассылка завершена: доставлено {sent}, не доставлено {failed}.")
    asyncio.create_task(run())


@router.message(Command("give"))
async def give(message: Message, command: CommandObject, app: App) -> None:
    if not app.is_owner(message.from_user.id):
        return
    parts = (command.args or "").split(maxsplit=2)
    if len(parts) < 2 or not parts[0].lstrip("-").isdigit():
        await message.answer("Формат: /give ID сумма [комментарий]\nНапример: /give 123456789 10 бонус")
        return
    raw = parts[1]
    negative = raw.startswith("-")
    cents = parse_money(raw.lstrip("-"))
    if not cents:
        await message.answer("Не понял сумму")
        return
    cents = -cents if negative else cents
    try:
        balance = await app.billing.admin_adjust(message.from_user.id, int(parts[0]), cents,
                                                 parts[2] if len(parts) > 2 else "")
    except BillingError as exc:
        await message.answer(f"❌ {esc(exc)}")
        return
    await message.answer(f"Готово. Баланс клиента: {money(balance)}")
    if cents > 0:
        app.notifier.send(int(parts[0]), f"🎁 На ваш баланс зачислено {money(cents)}")


# --- оформление ботов прямо в Telegram (премиум-эмодзи ставятся как обычно) -----
STYLE_NAMES = {None: "обычная", "primary": "синяя", "success": "зелёная", "danger": "красная"}


def _schema_item(schema: dict, kind: str, key: str) -> dict | None:
    return next((x for x in schema.get(kind, []) if x["key"] == key), None)


async def design_home(target: Message | CallbackQuery, app: App) -> None:
    from .. import design
    rows = [[b(t["title"], f"des:t:{t['slug']}")] for t in design.targets(app)]
    rows.append([b("⬅️ Назад", "adm")])
    text = ("<b>🎨 Оформление ботов</b>\n\nВыберите бота. Тексты присылайте прямо сюда: жирный, курсив, ссылки и "
            "премиум-эмодзи сохранятся как есть. Для кнопки пришлите подпись с премиум-эмодзи в начале - он станет "
            "иконкой.")
    if app.cfg.public_url:
        text += "\n\nВсё то же самое, плюс превью сразу всех экранов, есть в веб-админке → «Оформление»."
    await render(target, text, kb(*rows))


async def design_target(target: Message | CallbackQuery, app: App, slug: str) -> None:
    from .. import design
    t = design.target(app, slug)
    vals = await design.values(app, slug)
    sc = t["schema"]
    rows = []
    for x in sc.get("texts", []):
        mark = "✅ " if x["key"] in vals["texts"] else ""
        rows.append([b(f"{mark}✏️ {x['label']}", f"des:x:{slug}:{x['key']}")])
    btns = []
    for x in sc.get("buttons", []):
        mark = "✅ " if x["key"] in vals["buttons"] else ""
        btns.append(b(f"{mark}🔘 {x['label']}", f"des:b:{slug}:{x['key']}"))
    rows += [btns[i:i + 2] for i in range(0, len(btns), 2)]
    for x in sc.get("layout", []):
        n = vals["layout"].get(x["key"], x["default"])
        rows.append([b(f"↔️ {x['label']}: {n}", f"des:l:{slug}:{x['key']}")])
    rows.append([b("⬅️ К списку ботов", "des")])
    await render(target, f"<b>🎨 {esc(t['title'])}</b>\n{esc(t['note'])}\n\n✅ - уже изменено вами.", kb(*rows))


@router.callback_query(F.data == "des")
async def des_home(call: CallbackQuery, app: App, state: FSMContext) -> None:
    if not app.is_owner(call.from_user.id):
        return await call.answer()
    await state.set_state(None)
    await design_home(call, app)


@router.callback_query(F.data.startswith("des:t:"))
async def des_target(call: CallbackQuery, app: App, state: FSMContext) -> None:
    if not app.is_owner(call.from_user.id):
        return await call.answer()
    await state.set_state(None)
    await design_target(call, app, call.data.split(":", 2)[2])


@router.callback_query(F.data.startswith("des:l:"))
async def des_layout(call: CallbackQuery, app: App) -> None:
    from .. import design
    if not app.is_owner(call.from_user.id):
        return await call.answer()
    _, _, slug, key = call.data.split(":", 3)
    vals = await design.values(app, slug)
    item = _schema_item(design.target(app, slug)["schema"], "layout", key)
    current = int(vals["layout"].get(key, item["default"] if item else 1))
    vals["layout"][key] = current % 3 + 1
    await design.save(app, slug, vals, call.from_user.id)
    await call.answer(f"Теперь в ряд: {vals['layout'][key]}")
    await design_target(call, app, slug)


@router.callback_query(F.data.startswith("des:x:"))
async def des_text(call: CallbackQuery, app: App, state: FSMContext) -> None:
    from .. import design
    if not app.is_owner(call.from_user.id):
        return await call.answer()
    _, _, slug, key = call.data.split(":", 3)
    item = _schema_item(design.target(app, slug)["schema"], "texts", key)
    vals = await design.values(app, slug)
    current = vals["texts"].get(key) or item["default"]
    await call.answer()
    try:
        await call.message.answer(current)
    except TelegramBadRequest:
        await call.message.answer(esc(current))
    hint = f"\nПодстановки: {esc(item['hint'])}" if item.get("hint") else ""
    await state.set_state(Form.design_text)
    await state.update_data(design=[slug, key])
    await call.message.answer(f"⬆️ Сейчас так выглядит «{esc(item['label'])}».\n\nПришлите новый текст одним сообщением: "
                              f"форматирование и премиум-эмодзи сохранятся.{hint}",
                              reply_markup=kb([b("↩️ Вернуть стандартный", f"des:xr:{slug}:{key}")],
                                              [b("Отмена", f"des:t:{slug}")]))


@router.callback_query(F.data.startswith("des:xr:"))
async def des_text_reset(call: CallbackQuery, app: App, state: FSMContext) -> None:
    from .. import design
    if not app.is_owner(call.from_user.id):
        return await call.answer()
    _, _, slug, key = call.data.split(":", 3)
    vals = await design.values(app, slug)
    vals["texts"].pop(key, None)
    await design.save(app, slug, vals, call.from_user.id)
    await state.set_state(None)
    await call.answer("Вернул стандартный текст")
    await design_target(call, app, slug)


@router.message(Form.design_text)
async def des_text_input(message: Message, app: App, state: FSMContext) -> None:
    from .. import design
    if not app.is_owner(message.from_user.id) or not (message.text or message.caption):
        return
    slug, key = (await state.get_data()).get("design", [None, None])
    vals = await design.values(app, slug)
    vals["texts"][key] = message.html_text
    try:
        await design.save(app, slug, vals, message.from_user.id)
    except design.DesignError as exc:
        await message.answer(f"❌ {esc(exc)}")
        return
    await state.set_state(None)
    await message.answer("✅ Сохранено и применено. Так это увидят пользователи:")
    await message.answer(vals["texts"][key])
    await design_target(message, app, slug)


def _button_preview(item: dict, value: dict):
    style = value.get("style", item.get("style"))
    return b(value.get("text") or item["default"], "noop", style=style if style in ("primary", "success", "danger") else None,
             icon=value.get("icon"))


async def design_button(target: Message | CallbackQuery, app: App, slug: str, key: str) -> None:
    from .. import design
    item = _schema_item(design.target(app, slug)["schema"], "buttons", key)
    value = (await design.values(app, slug))["buttons"].get(key, {})
    style = value.get("style", item.get("style"))
    p = f"des:bs:{slug}:{key}:"
    rows = [[_button_preview(item, value)],
            [b("Обычная", p + "none"), b("Синяя", p + "primary", style="primary")],
            [b("Зелёная", p + "success", style="success"), b("Красная", p + "danger", style="danger")],
            [b("✏️ Подпись и премиум-иконка", f"des:bt:{slug}:{key}")],
            [b("🗑 Убрать иконку", f"des:bi:{slug}:{key}") if value.get("icon") else None,
             b("↩️ Стандартная", f"des:br:{slug}:{key}")],
            [b("⬅️ Назад", f"des:t:{slug}")]]
    text = (f"<b>🔘 {esc(item['label'])}</b>\n\nВверху - как кнопка выглядит сейчас.\n"
            f"Подпись: {esc(value.get('text') or item['default'])}\nЦвет: {STYLE_NAMES.get(style, 'обычная')}\n"
            f"Премиум-иконка: {'есть' if value.get('icon') else 'нет'}")
    await render(target, text, kb(*rows))


@router.callback_query(F.data.startswith("des:b:"))
async def des_button(call: CallbackQuery, app: App, state: FSMContext) -> None:
    if not app.is_owner(call.from_user.id):
        return await call.answer()
    await state.set_state(None)
    _, _, slug, key = call.data.split(":", 3)
    await design_button(call, app, slug, key)


@router.callback_query(F.data.startswith("des:bs:") | F.data.startswith("des:bi:") | F.data.startswith("des:br:"))
async def des_button_change(call: CallbackQuery, app: App) -> None:
    from .. import design
    if not app.is_owner(call.from_user.id):
        return await call.answer()
    parts = call.data.split(":")
    action, slug, key = parts[1], parts[2], parts[3]
    vals = await design.values(app, slug)
    cur = dict(vals["buttons"].get(key, {}))
    if action == "bs":
        cur["style"] = None if parts[4] == "none" else parts[4]
    elif action == "bi":
        cur.pop("icon", None)
    else:
        cur = {}
    if cur:
        vals["buttons"][key] = cur
    else:
        vals["buttons"].pop(key, None)
    await design.save(app, slug, vals, call.from_user.id)
    await call.answer("Сохранено")
    await design_button(call, app, slug, key)


@router.callback_query(F.data.startswith("des:bt:"))
async def des_button_text(call: CallbackQuery, app: App, state: FSMContext) -> None:
    if not app.is_owner(call.from_user.id):
        return await call.answer()
    _, _, slug, key = call.data.split(":", 3)
    await state.set_state(Form.design_button)
    await state.update_data(design=[slug, key])
    await call.message.answer("Пришлите подпись кнопки. Поставьте премиум-эмодзи в начале - он станет иконкой кнопки, "
                              "остальное - подписью.\nМожно прислать только премиум-эмодзи: тогда поменяется только "
                              "иконка.", reply_markup=kb([b("Отмена", f"des:b:{slug}:{key}")]))
    await call.answer()


@router.message(Form.design_button, F.text)
async def des_button_input(message: Message, app: App, state: FSMContext) -> None:
    from .. import design
    if not app.is_owner(message.from_user.id):
        return
    slug, key = (await state.get_data()).get("design", [None, None])
    label = message.text
    icon = None
    for e in message.entities or []:
        if e.type == "custom_emoji" and e.custom_emoji_id:
            icon = e.custom_emoji_id
            label = label.replace(e.extract_from(message.text), "", 1)
            break
    label = " ".join(label.split())[:64]
    vals = await design.values(app, slug)
    cur = dict(vals["buttons"].get(key, {}))
    if label:
        cur["text"] = label
    if icon:
        cur["icon"] = icon
    if not label and not icon:
        await message.answer("Пришлите подпись или премиум-эмодзи.")
        return
    vals["buttons"][key] = cur
    try:
        await design.save(app, slug, vals, message.from_user.id)
    except design.DesignError as exc:
        await message.answer(f"❌ {esc(exc)}")
        return
    await state.set_state(None)
    await message.answer("✅ Сохранено и применено.")
    await design_button(message, app, slug, key)


def _custom_emoji(message: Message) -> list[tuple[str, str]]:
    out = []
    text = message.text or message.caption or ""
    for e in (message.entities or message.caption_entities or []):
        if e.type == "custom_emoji" and e.custom_emoji_id:
            out.append((e.custom_emoji_id, e.extract_from(text)))
    return out


async def owner_sent_emoji(message: Message, app: App) -> bool:
    return app.is_owner(message.from_user.id) and bool(_custom_emoji(message))


@router.message(StateFilter(None), F.chat.type == "private", owner_sent_emoji)
async def emoji_ids(message: Message) -> None:
    """Владелец прислал премиум-эмодзи: отдаём их ID для раздела «Оформление» в веб-админке."""
    lines, rows, seen = ["<b>ID премиум-эмодзи</b> (вставьте в «Оформление» → иконка кнопки):\n"], [], set()
    for emoji_id, char in _custom_emoji(message):
        if emoji_id in seen:
            continue
        seen.add(emoji_id)
        tag = '<tg-emoji emoji-id="' + emoji_id + '">' + char + "</tg-emoji>"
        lines.append(f"{esc(char)} <code>{emoji_id}</code>\nв текст: <code>{esc(tag)}</code>")
        if len(rows) < 8:
            rows.append([b(f"{char} Скопировать ID", copy=emoji_id)])
    await message.answer("\n".join(lines), reply_markup=kb(*rows))


@router.message(F.chat.type == "private")
async def fallback(message: Message, app: App, state: FSMContext) -> None:
    if await state.get_state() is None:
        await main_menu(app, message)
