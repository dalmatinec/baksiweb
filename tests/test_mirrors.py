"""Зеркала: несколько токенов работают как один бот (маршрутизация, перенос сообщений и файлов между ботами)."""
from __future__ import annotations

import itertools
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "modules" / "kit"))

from aiogram import Dispatcher, Router  # noqa: E402
from aiogram.client.session.base import BaseSession  # noqa: E402
from aiogram.exceptions import (TelegramBadRequest, TelegramForbiddenError,  # noqa: E402
                                TelegramUnauthorizedError)
from aiogram import methods as M  # noqa: E402
from aiogram.types import (BotCommand, BufferedInputFile, Chat, File, Message, MessageId, PhotoSize,  # noqa: E402
                           Update, User)

import baksi_mirrors  # noqa: E402

MAIN, MIRROR = "111:main", "222:mirror"
CLIENT, OPERATOR, GROUP = 501, 502, -1009


class World(BaseSession):
    """Несколько ботов в одном фейковом Telegram: у каждого свои чаты, свои file_id, свои группы."""

    def __init__(self) -> None:
        super().__init__()
        self.started: dict[int, set[int]] = {111: set(), 222: set()}
        self.groups: dict[int, set[int]] = {}
        self.msgs: dict[tuple[int, int, int], dict] = {}
        self.files: dict[str, tuple[int, bytes]] = {}
        self.dead: set[int] = set()
        self.log: list[tuple[int, str, int, dict]] = []
        self.uploads = 0
        self.commands: dict[int, list] = {}
        self._ids = itertools.count(100)
        self._fids = itertools.count(1)

    async def close(self) -> None:
        pass

    async def stream_content(self, url, headers=None, timeout=30, chunk_size=65536, raise_for_status=True):
        fid = url.rsplit("/", 1)[-1]
        yield self.files[fid][1]

    # --- помощники ---
    def new_file(self, bot_id: int, data: bytes) -> str:
        fid = f"f{bot_id}x{next(self._fids)}"
        self.files[fid] = (bot_id, data)
        return fid

    def incoming(self, bot_id: int, chat_id: int, user: int, text: str | None = None, photo: str | None = None) -> Message:
        mid = next(self._ids)
        key = (bot_id if chat_id > 0 else 0, chat_id, mid)
        self.msgs[key] = {"text": text, "photo": photo}
        return self._message(bot_id, chat_id, mid, text, photo, from_id=user)

    def _message(self, bot_id, chat_id, mid, text=None, photo=None, from_id=None) -> Message:
        return Message(message_id=mid, date=int(time.time()),
                       chat=Chat(id=chat_id, type="private" if chat_id > 0 else "supergroup"),
                       from_user=User(id=from_id or bot_id, is_bot=from_id is None, first_name="x"),
                       text=text, photo=[PhotoSize(file_id=photo, file_unique_id=photo, width=1, height=1)] if photo else None)

    def received(self, chat_id: int) -> list[tuple[int, str, int, dict]]:
        return [x for x in self.log if x[2] == chat_id]

    def _can_write(self, bot_id: int, chat_id) -> bool:
        if chat_id > 0:
            return chat_id in self.started[bot_id]
        return bot_id in self.groups.get(chat_id, set())

    def _deliver(self, bot, method, chat_id, payload) -> Message:
        if not self._can_write(bot.id, chat_id):
            if chat_id > 0:
                raise TelegramForbiddenError(method=method, message="Forbidden: bot can't initiate conversation with a user")
            raise TelegramBadRequest(method=method, message="Bad Request: chat not found")
        mid = next(self._ids)
        self.msgs[(bot.id if chat_id > 0 else 0, chat_id, mid)] = payload
        self.log.append((bot.id, type(method).__name__, chat_id, payload))
        return self._message(bot.id, chat_id, mid, payload.get("text"), payload.get("photo")).as_(bot)

    def _photo(self, bot, method, value) -> str:
        if isinstance(value, BufferedInputFile):
            self.uploads += 1
            return self.new_file(bot.id, value.data)
        owner = self.files.get(value, (None,))[0]
        if owner != bot.id:
            raise TelegramBadRequest(method=method, message="Bad Request: wrong file identifier/HTTP URL specified")
        return value

    async def make_request(self, bot, method, timeout=None):
        if bot.id in self.dead:
            raise TelegramUnauthorizedError(method=method, message="Unauthorized")
        if isinstance(method, M.GetMe):
            return User(id=bot.id, is_bot=True, first_name="b", username=f"bot{bot.id}")
        if isinstance(method, M.DeleteWebhook):
            return True
        if isinstance(method, M.SetMyCommands):
            self.commands[bot.id] = method.commands
            return True
        if isinstance(method, M.GetMyCommands):
            return self.commands.get(bot.id, [])
        if isinstance(method, M.GetMyDescription):
            from aiogram.types import BotDescription
            return BotDescription(description="Магазин цифровых услуг" if bot.id == 111 else "")
        if isinstance(method, M.GetMyShortDescription):
            from aiogram.types import BotShortDescription
            return BotShortDescription(short_description="Коротко" if bot.id == 111 else "")
        if isinstance(method, M.GetUserProfilePhotos):
            from aiogram.types import UserProfilePhotos
            if bot.id != 111:
                return UserProfilePhotos(total_count=0, photos=[])
            fid = self.avatar = getattr(self, "avatar", None) or self.new_file(111, b"AVATAR")
            return UserProfilePhotos(total_count=1, photos=[[PhotoSize(file_id=fid, file_unique_id="ava", width=1, height=1)]])
        if isinstance(method, (M.SetMyDescription, M.SetMyShortDescription)):
            self.profile = getattr(self, "profile", {})
            self.profile.setdefault(bot.id, {})[type(method).__name__] = method.model_dump()
            return True
        if isinstance(method, M.SetMyProfilePhoto):
            self.profile = getattr(self, "profile", {})
            self.profile.setdefault(bot.id, {})["photo"] = method.photo.photo.data
            return True
        if isinstance(method, M.GetUpdates):
            import asyncio
            await asyncio.sleep(0.05)
            return []
        if isinstance(method, M.SendMessage):
            return self._deliver(bot, method, method.chat_id, {"text": method.text})
        if isinstance(method, M.SendPhoto):
            fid = self._photo(bot, method, method.photo)
            return self._deliver(bot, method, method.chat_id, {"photo": fid, "caption": method.caption})
        if isinstance(method, M.GetFile):
            owner = self.files.get(method.file_id, (None,))[0]
            if owner != bot.id:
                raise TelegramBadRequest(method=method, message="Bad Request: wrong file_id or the file is temporarily unavailable")
            return File(file_id=method.file_id, file_unique_id=method.file_id, file_path=method.file_id)
        if isinstance(method, (M.CopyMessage, M.ForwardMessage)):
            src = method.from_chat_id
            key = (bot.id if src > 0 else 0, src, method.message_id)
            if key not in self.msgs or (src < 0 and bot.id not in self.groups.get(src, set())):
                raise TelegramBadRequest(method=method, message="Bad Request: message to copy not found")
            payload = dict(self.msgs[key])
            if payload.get("photo") and self.files[payload["photo"]][0] != bot.id:
                pass  # внутри Telegram копия по ссылке на сообщение работает и с чужими файлами
            sent = self._deliver(bot, method, method.chat_id, payload)
            return MessageId(message_id=sent.message_id) if isinstance(method, M.CopyMessage) else sent
        raise AssertionError(f"не поддержано в тесте: {type(method).__name__}")


class Mirrors(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.mkdtemp()
        os.environ["DATA_DIR"] = self.tmp
        os.environ.pop("BAKSI_ANNOUNCE", None)
        os.environ["MIRROR_TOKENS"] = MIRROR
        self.world = World()
        self.bots = baksi_mirrors.create(MAIN, session=self.world)
        self.main, self.mirror = self.bots
        self.dp = Dispatcher()
        self.handled: list[tuple[int, int]] = []
        router = Router()

        @router.message()
        async def any_message(message: Message) -> None:
            self.handled.append((message.bot.id, message.message_id))
        self.dp.include_router(router)
        self.hub = await baksi_mirrors.setup(self.dp, self.bots, Path(self.tmp) / "m.db")

    async def asyncTearDown(self) -> None:
        await self.hub.close()
        os.environ.pop("MIRROR_TOKENS", None)

    async def feed(self, bot, msg: Message) -> None:
        await self.dp.feed_update(bot, Update(update_id=next(self.world._ids), message=msg))

    async def test_tokens_and_polling(self):
        self.assertEqual([b.id for b in self.bots], [111, 222])
        self.world.dead.add(222)
        await self.hub.check_tokens()
        self.assertEqual([b.id for b in self.hub.polling_bots()], [111])

    async def test_main_bot_reaches_user_of_mirror(self):
        self.world.started[222].add(CLIENT)
        await self.feed(self.mirror, self.world.incoming(222, CLIENT, CLIENT, "/start"))
        # фоновая задача модуля пишет через основного бота - доходит через зеркало
        await self.main.send_message(CLIENT, "привет")
        self.assertEqual(self.world.received(CLIENT)[-1][:2], (222, "SendMessage"))

    async def test_blocked_mirror_falls_back_to_other_bot(self):
        self.world.started[111].add(CLIENT)
        self.world.started[222].add(CLIENT)
        await self.feed(self.main, self.world.incoming(111, CLIENT, CLIENT, "hi"))
        await self.feed(self.mirror, self.world.incoming(222, CLIENT, CLIENT, "hi"))
        self.world.started[222].discard(CLIENT)  # заблокировал зеркало
        await self.main.send_message(CLIENT, "x")
        self.assertEqual(self.world.received(CLIENT)[-1][0], 111)
        self.assertEqual([b.id for b in self.hub.user_bots(CLIENT)], [111])

    async def test_group_message_handled_once(self):
        self.world.groups[GROUP] = {111, 222}
        msg = self.world.incoming(111, GROUP, OPERATOR, "в группе")
        await self.feed(self.main, msg)
        await self.feed(self.mirror, msg)
        self.assertEqual(len(self.handled), 1)

    async def test_group_send_uses_member_bot(self):
        self.world.groups[GROUP] = {222}  # основной бот не в группе
        await self.main.send_message(GROUP, "в группу")
        self.assertEqual(self.world.received(GROUP)[-1][0], 222)

    async def test_text_relay_between_bots(self):
        """Клиент пишет зеркалу, оператор сидит у основного: копия доходит содержимым."""
        self.world.started[222].add(CLIENT)
        self.world.started[111].add(OPERATOR)
        await self.feed(self.main, self.world.incoming(111, OPERATOR, OPERATOR, "/start"))
        msg = self.world.incoming(222, CLIENT, CLIENT, "помогите")
        await self.feed(self.mirror, msg)
        res = await self.main.copy_message(OPERATOR, CLIENT, msg.message_id)
        self.assertIsInstance(res, MessageId)
        got = self.world.received(OPERATOR)[-1]
        self.assertEqual((got[0], got[3]["text"]), (111, "помогите"))

    async def test_photo_relay_uploads_once(self):
        self.world.started[222].add(CLIENT)
        self.world.started[111].add(OPERATOR)
        await self.feed(self.main, self.world.incoming(111, OPERATOR, OPERATOR, "/start"))
        fid = self.world.new_file(222, b"JPEG")
        msg = self.world.incoming(222, CLIENT, CLIENT, photo=fid)
        await self.feed(self.mirror, msg)
        await self.main.copy_message(OPERATOR, CLIENT, msg.message_id)
        await self.main.copy_message(OPERATOR, CLIENT, msg.message_id)
        sent = [x for x in self.world.received(OPERATOR) if x[1] == "SendPhoto"]
        self.assertEqual(len(sent), 2)
        self.assertEqual(self.world.uploads, 1, "файл заливается основному боту один раз, дальше по file_id")
        self.assertEqual(self.world.files[sent[0][3]["photo"]], (111, b"JPEG"))

    async def test_foreign_file_id_is_reuploaded(self):
        self.world.started[222].add(CLIENT)
        await self.feed(self.mirror, self.world.incoming(222, CLIENT, CLIENT, "/start"))
        fid = self.world.new_file(111, b"PNG")  # file_id основного бота (картинка из настроек)
        await self.main.send_photo(CLIENT, photo=fid)
        await self.main.send_photo(CLIENT, photo=fid)
        self.assertEqual(self.world.uploads, 1)
        self.assertEqual([x[0] for x in self.world.received(CLIENT)], [222, 222])

    async def test_commands_set_everywhere(self):
        await self.main.set_my_commands([BotCommand(command="start", description="s")])
        self.assertEqual(set(self.world.commands), {111, 222})

    async def test_dead_bot_reported_and_skipped(self):
        self.world.started[111].add(CLIENT)
        self.world.started[222].add(CLIENT)
        await self.feed(self.main, self.world.incoming(111, CLIENT, CLIENT, "a"))
        await self.feed(self.mirror, self.world.incoming(222, CLIENT, CLIENT, "b"))
        self.world.dead.add(222)
        await self.main.send_message(CLIENT, "x")
        self.assertIn(222, self.hub.bad)
        self.assertEqual(self.world.received(CLIENT)[-1][0], 111)

    async def test_announce_new_main_once(self):
        for uid in (601, 602):
            self.world.started[222].add(uid)
            await self.feed(self.mirror, self.world.incoming(222, uid, uid, "/start"))
        import asyncio
        real = asyncio.sleep

        async def fast(_s, *a, **k):
            await real(0)
        baksi_mirrors.asyncio.sleep = fast
        try:
            await self.hub.announce("newmain")
            await self.hub.announce("newmain")  # перезапуск: повторно не шлём
        finally:
            baksi_mirrors.asyncio.sleep = real
        texts = [x for x in self.world.log if "newmain" in (x[3].get("text") or "")]
        self.assertEqual(sorted(x[2] for x in texts), [601, 602])
        self.assertTrue(all(x[0] == 222 for x in texts))

    async def test_links_survive_restart(self):
        self.world.started[222].add(CLIENT)
        await self.feed(self.mirror, self.world.incoming(222, CLIENT, CLIENT, "/start"))
        await self.hub.close()
        self.hub = await baksi_mirrors.setup(Dispatcher(), self.bots, Path(self.tmp) / "m.db")
        self.assertEqual([b.id for b in self.hub.user_bots(CLIENT)], [222])


class PeopleMirrors(unittest.IsolatedAsyncioTestCase):
    """Под платформой: зеркала на ходу, /mirror для людей, «ваше зеркало готово», «ожидайте»."""

    async def asyncSetUp(self) -> None:
        import json
        import baksi_kit
        self.tmp = Path(tempfile.mkdtemp())
        os.environ["DATA_DIR"] = str(self.tmp)
        os.environ.pop("MIRROR_TOKENS", None)
        self.pfile = self.tmp / "platform.json"
        self.platform = {"settings": {}, "paid": True, "quick": True, "hub": "hubbot",
                         "bot": {"username": "shop_bot", "name": "Shop"}, "user_mirrors": {}}
        self.pfile.write_text(json.dumps(self.platform))
        os.environ["BAKSI_PLATFORM_FILE"] = str(self.pfile)
        baksi_kit._platform_cache = None
        self.world = World()
        self.bots = baksi_mirrors.create(MAIN, session=self.world)
        self.dp = Dispatcher()
        self.hub = await baksi_mirrors.setup(self.dp, self.bots)

    async def asyncTearDown(self) -> None:
        await self.hub.close()
        os.environ.pop("BAKSI_PLATFORM_FILE", None)

    def set_platform(self, **kw) -> None:
        import json
        import baksi_kit
        self.platform.update(kw)
        self.pfile.write_text(json.dumps(self.platform))
        baksi_kit._platform_cache = None

    async def test_mirror_added_on_the_fly(self):
        await self.main_commands()
        b = await self.hub.add_bot(MIRROR)
        self.assertIsNotNone(b)
        self.assertEqual([x.id for x in self.hub.bots], [111, 222])
        self.assertIn(222, self.hub.polling)
        self.assertEqual([c.command for c in self.world.commands[222]], ["start", "mirror"])

    async def test_mirror_removed_on_the_fly_and_usage_reported(self):
        import contextlib
        import io
        b = await self.hub.add_bot(MIRROR)
        self.hub.remove_bot(b)
        self.assertEqual([x.id for x in self.hub.bots], [111])
        self.assertNotIn(222, self.hub.polling)
        self.hub.used.add(222)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.hub.report_used(every=0)
        self.assertIn('"mirror_seen"', out.getvalue())
        self.assertIn("222", out.getvalue())

    async def test_mirror_gets_main_profile_once(self):
        b = await self.hub.add_bot(MIRROR)
        await self.hub.mirror_profile([b])
        p = self.world.profile[222]
        self.assertEqual(p["SetMyDescription"]["description"], "Магазин цифровых услуг")
        self.assertEqual(p["photo"], b"AVATAR")
        self.world.profile[222] = {}
        await self.hub.mirror_profile([b])  # ничего не поменялось - повторно не ставим
        self.assertEqual(self.world.profile[222], {})

    async def main_commands(self):
        await self.bots[0].set_my_commands([BotCommand(command="start", description="s"),
                                            BotCommand(command="admin", description="a")])
        self.assertEqual([c.command for c in self.world.commands[111]], ["start", "admin", "mirror"])

    async def test_mirror_command_flow(self):
        import contextlib
        import io
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            text, markup = await self.hub.screen(501)
        url = markup.inline_keyboard[0][0].url
        self.assertTrue(url.startswith("https://t.me/newbot/hubbot/shop_"), url)
        self.assertIn("name=Shop", url)
        self.assertIn('"mirror_request"', out.getvalue())
        self.set_platform(paid=False)
        self.assertIn("скоро появятся", (await self.hub.screen(501))[0])
        self.set_platform(paid=True, settings={"user_mirrors": False})
        self.assertIn("выключил", (await self.hub.screen(501))[0])
        self.set_platform(settings={}, user_mirrors={"501": "people_bot"})
        text, markup = await self.hub.screen(501)
        self.assertIn("@people_bot", text)

    async def test_menu_button_availability(self):
        self.assertTrue(baksi_mirrors.offer_available())
        self.assertEqual(baksi_mirrors.menu_label(501), "🪞 Создать зеркало")
        self.set_platform(user_mirrors={"501": "people_bot"})
        self.assertEqual(baksi_mirrors.menu_label(501), "🪞 Моё зеркало")
        self.assertIn("@people_bot", baksi_mirrors.offer(501)["text"])
        for off in ({"paid": False}, {"quick": False}):  # кнопка есть, экран объясняет, почему пока нельзя
            self.set_platform(**{"paid": True, "quick": True, "settings": {}, "user_mirrors": {}, **off})
            self.assertTrue(baksi_mirrors.offer_available(), off)
            self.assertFalse(baksi_mirrors.ready_to_create(), off)
            self.assertTrue(baksi_mirrors.offer(501).get("reason"), off)
        self.set_platform(paid=True, quick=True, settings={"user_mirrors": False})
        self.assertFalse(baksi_mirrors.offer_available())

    async def test_my_mirror_screen_change_and_delete(self):
        import contextlib
        import io
        from types import SimpleNamespace
        baksi_mirrors.set_back("◀️ Назад", "m")
        await self.hub.add_bot(MIRROR)
        self.set_platform(user_mirrors={"501": "bot222"})  # World даёт ботам адрес bot<id>
        text, markup = await self.hub.screen(501)
        labels = [b.text for row in markup.inline_keyboard for b in row]
        self.assertIn("Открыть @bot222", labels)
        self.assertIn("🔑 Сменить токен", labels)
        self.assertIn("🗑 Удалить", labels)
        self.assertIn("◀️ Назад", labels)
        # удалить: спросить, потом событие платформе и экран «удалено»
        shown = []

        class Msg:
            async def edit_text(self, text, **k):
                shown.append(text)

            async def answer(self, text, **k):
                shown.append(text)

        async def ans(*a, **k):
            pass
        call = SimpleNamespace(from_user=SimpleNamespace(id=501), message=Msg(), answer=ans, data="kmir:del")
        await self.hub.mirror_callback(call)
        self.assertIn("Удалить зеркало @bot222?", shown[-1])
        call.data = "kmir:delok"
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            await self.hub.mirror_callback(call)
        self.assertIn('"mirror_delete"', out.getvalue())
        self.assertIn("удалено", shown[-1])
        self.assertEqual(baksi_mirrors.menu_label(501), "🪞 Создать зеркало")
        # бот удалили в @BotFather: экран сразу предлагает создать новое
        self.hub.deleted_for.clear()
        self.world.dead.add(222)
        text, markup = await self.hub.screen(501)
        self.assertIn("Своё зеркало", text)
        self.assertIn(222, self.hub.bad)

    async def test_ready_notice_once(self):
        self.world.started[111].add(501)
        self.set_platform(user_mirrors={"501": "people_bot"})
        await self.hub.tell_ready()
        await self.hub.tell_ready()
        got = [x for x in self.world.received(501) if "people_bot" in (x[3].get("text") or "")]
        self.assertEqual(len(got), 1)

    async def test_waiting_mode_replies_once(self):
        import baksi_waiting
        baksi_waiting._told.clear()
        self.assertTrue(baksi_waiting._should_tell(501))
        self.assertFalse(baksi_waiting._should_tell(501))


class SingleBot(unittest.IsolatedAsyncioTestCase):
    async def test_no_mirrors_plain_bot(self):
        os.environ.pop("MIRROR_TOKENS", None)
        os.environ["DATA_DIR"] = tempfile.mkdtemp()
        world = World()
        bots = baksi_mirrors.create(MAIN, session=world)
        self.assertEqual(len(bots), 1)
        hub = await baksi_mirrors.setup(Dispatcher(), bots)
        world.started[111].add(CLIENT)
        await bots[0].send_message(CLIENT, "ok")
        self.assertIsNone(hub.db, "без зеркал база связей не нужна")
        self.assertEqual(baksi_mirrors.executor_id(bots[0], CLIENT), 111)
        await hub.close()


if __name__ == "__main__":
    unittest.main()
