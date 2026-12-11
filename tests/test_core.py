"""Тесты ядра без Telegram: биллинг, промокоды, продления, супервизор с настоящими процессами."""
import asyncio
import json
import os
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from baksi.billing import Billing, BillingError, InsufficientFunds, money, parse_money  # noqa: E402
from baksi.catalog import Catalog, load_modules  # noqa: E402
from baksi.config import Config  # noqa: E402
from baksi.crypto import Vault  # noqa: E402
from baksi.db import Database, now  # noqa: E402
from baksi.supervisor import Supervisor  # noqa: E402

GOOD_BOT = '''
import json, sys, time, os
print("@@baksi " + json.dumps({"event": "ready", "username": "test_bot", "name": "Test"}), flush=True)
print("hello from", os.environ["BAKSI_INSTANCE"], flush=True)
print("env", ",".join(t.split(":")[0] for t in os.environ.get("MIRROR_TOKENS", "").split(",") if t) or "-",
      os.environ.get("BAKSI_MAIN_DOWN") or "-", os.environ.get("BAKSI_ANNOUNCE") or "-",
      os.environ["BOT_TOKEN"].split(":")[0], flush=True)
while True:
    time.sleep(0.2)
'''
HOG_BOT = '''
import time
junk = bytearray(90 * 1024 * 1024)
for i in range(0, len(junk), 4096):
    junk[i] = 1
while True:
    time.sleep(0.2)
'''
CRASH_BOT = '''
import sys
print("boom", flush=True)
sys.exit(3)
'''


def make_module(root: Path, slug: str, code: str, **extra) -> None:
    d = root / slug
    (d / "bot").mkdir(parents=True)
    (d / "bot" / "__init__.py").write_text("")
    (d / "bot" / "__main__.py").write_text(textwrap.dedent(code))
    (d / "manifest.json").write_text(json.dumps({"slug": slug, "title": slug.title(), **extra}))


class Base(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        mods = root / "modules"
        mods.mkdir()
        (mods / "kit").symlink_to(ROOT / "modules" / "kit")
        make_module(mods, "good", GOOD_BOT, mem_mb=60, needs_bind=True)
        make_module(mods, "crash", CRASH_BOT)
        make_module(mods, "hog", HOG_BOT, mem_mb=40)
        self.cfg = Config(brand="Test", hub_token="1:x", owner_ids=frozenset({1}), secret_key="k" * 40,
                          data_dir=root / "data", modules_dir=mods, public_url="", web_host="127.0.0.1",
                          web_port=0, cryptopay_token="", cryptopay_testnet=False, proxy_url="",
                          log_level="INFO", instance_mem_mb=100, max_instances=10, backup_keep_days=7,
                          purge_after_days=30)
        self.db = Database(self.cfg.db_path)
        await self.db.connect()
        self.catalog = Catalog(self.db, load_modules(mods, 100))
        await self.catalog.sync()
        self.billing = Billing(self.db, self.catalog)
        self.vault = Vault(self.cfg.secret_key)
        await self.billing.ensure_user(10, "client", "Client")
        await self.db.run("UPDATE plans SET price = 500 WHERE product = 'good' AND days = 30")
        await self.db.run("UPDATE plans SET price = 3000 WHERE product = 'good' AND days = 0")

    async def asyncTearDown(self):
        await self.db.close()
        self.tmp.cleanup()


class BillingTests(Base):
    async def test_money(self):
        self.assertEqual(money(123456), "$1,234.56")
        self.assertEqual(parse_money("7,5"), 750)
        self.assertIsNone(parse_money("abc"))

    async def test_unpriced_plan_not_for_sale(self):
        products = await self.catalog.products()
        self.assertEqual([p["slug"] for p in products], ["good"])  # crash без цен скрыт
        with self.assertRaises(BillingError):
            await self.billing.quote(10, "good", 7)

    async def test_purchase_and_extend(self):
        with self.assertRaises(InsufficientFunds) as ctx:
            await self.billing.purchase(10, "good", 30)
        self.assertEqual(ctx.exception.need, 500)
        await self.billing.admin_adjust(1, 10, 1000, "test")
        iid = await self.billing.purchase(10, "good", 30)
        row = await self.db.one("SELECT * FROM instances WHERE id = ?", iid)
        self.assertAlmostEqual(row["expires_at"], now() + 30 * 86400, delta=5)
        await self.billing.purchase(10, "good", 30, instance_id=iid)
        row = await self.db.one("SELECT * FROM instances WHERE id = ?", iid)
        self.assertAlmostEqual(row["expires_at"], now() + 60 * 86400, delta=5)
        self.assertEqual(await self.db.value("SELECT balance FROM users WHERE id = 10"), 0)
        total = await self.db.value("SELECT SUM(amount) FROM ledger WHERE user_id = 10")
        self.assertEqual(total, 0)

    async def test_promo_percent_once(self):
        await self.db.run("INSERT INTO promocodes(code, kind, value, max_uses, created_at) VALUES "
                          "('HALF', 'percent', 50, 10, ?)", now())
        await self.billing.admin_adjust(1, 10, 1000, "")
        q = await self.billing.quote(10, "good", 30, "half")
        self.assertEqual(q.total, 250)
        await self.billing.purchase(10, "good", 30, "half")
        q = await self.billing.quote(10, "good", 30, "half")
        self.assertEqual(q.promo_error, "Вы уже использовали этот промокод")

    async def test_trial_once(self):
        iid = await self.billing.start_trial(10, "good")
        row = await self.db.one("SELECT * FROM instances WHERE id = ?", iid)
        self.assertEqual(row["trial"], 1)
        with self.assertRaises(BillingError):
            await self.billing.start_trial(10, "good")

    async def test_auto_renew_and_expire(self):
        await self.billing.admin_adjust(1, 10, 1000, "")
        iid = await self.billing.purchase(10, "good", 30)
        await self.db.run("UPDATE instances SET expires_at = ? WHERE id = ?", now() - 1, iid)
        events = await self.billing.process_expired()
        self.assertEqual(events[0]["kind"], "renewed")
        await self.db.run("UPDATE instances SET expires_at = ? WHERE id = ?", now() - 1, iid)
        events = await self.billing.process_expired()
        self.assertEqual(events[0]["kind"], "renew_failed")
        self.assertEqual(events[1]["kind"], "expired")
        self.assertIsNotNone(await self.db.value("SELECT expired_at FROM instances WHERE id = ?", iid))

    async def test_forever(self):
        await self.billing.admin_adjust(1, 10, 3000, "")
        iid = await self.billing.purchase(10, "good", 0)
        row = await self.db.one("SELECT * FROM instances WHERE id = ?", iid)
        self.assertEqual(row["forever"], 1)
        self.assertIsNone(row["expires_at"])

    async def test_invoice_paid_idempotent_with_referral(self):
        await self.billing.ensure_user(20, "friend", "F", ref_by=10)
        await self.db.set_setting("referral_percent", 10)
        inv = await self.db.run("INSERT INTO invoices(user_id, provider, external_id, amount, intent, created_at) "
                                "VALUES (20, 'cryptobot', 'x1', 1000, ?, ?)",
                                json.dumps({"action": "purchase", "product": "good", "days": 30}), now())
        first = await self.billing.mark_invoice_paid(inv)
        second = await self.billing.mark_invoice_paid(inv)
        self.assertIsNotNone(first)
        self.assertIsNone(second)
        self.assertEqual(await self.db.value("SELECT balance FROM users WHERE id = 20"), 1000)
        self.assertEqual(await self.db.value("SELECT balance FROM users WHERE id = 10"), 100)
        iid = await self.billing.run_intent(first)
        self.assertIsNotNone(iid)
        self.assertEqual(await self.db.value("SELECT balance FROM users WHERE id = 20"), 500)


class SupervisorTests(Base):
    async def _instance(self, product: str) -> int:
        await self.billing.admin_adjust(1, 10, 10000, "")
        await self.db.run("UPDATE plans SET price = 100 WHERE days = 30")
        iid = await self.billing.purchase(10, product, 30)
        await self.db.run("UPDATE instances SET token_enc = ? WHERE id = ?",
                          self.vault.encrypt("123456:" + "A" * 35), iid)
        return iid

    async def _wait(self, cond, timeout=8.0):
        t = time.time()
        while time.time() - t < timeout:
            if await cond():
                return True
            await asyncio.sleep(0.1)
        return False

    async def test_runs_reports_and_stops(self):
        sup = Supervisor(self.cfg, self.db, self.catalog, self.vault)
        events = []

        async def on_event(iid, ev):
            events.append(ev)
        sup.on_event = on_event
        iid = await self._instance("good")
        task = asyncio.create_task(sup.run())
        try:
            self.assertTrue(await self._wait(lambda: asyncio.sleep(0, bool(events))))
            self.assertEqual(events[0]["event"], "ready")
            self.assertTrue(await self._wait(lambda: self.db.value(
                "SELECT status = 'waiting_bind' FROM instances WHERE id = ?", iid)))
            platform = json.loads((self.cfg.instances_dir / str(iid) / "platform.json").read_text())
            self.assertEqual(platform["owner_ids"], [1, 10])  # владелец копии и владелец платформы
            self.assertTrue(any("hello from" in line for line in sup.logs(iid)))
            await self.db.run("UPDATE instances SET paused = 1 WHERE id = ?", iid)
            sup.poke()
            self.assertTrue(await self._wait(lambda: self.db.value(
                "SELECT status = 'stopped' FROM instances WHERE id = ?", iid)))
            self.assertFalse(sup.procs[iid].running)
        finally:
            await sup.shutdown()
            task.cancel()

    async def test_no_double_start(self):
        """Две сверки подряд до запуска процесса не должны запустить копию дважды (два процесса на один токен)."""
        sup = Supervisor(self.cfg, self.db, self.catalog, self.vault)
        iid = await self._instance("good")
        self.cfg.logs_dir.mkdir(parents=True, exist_ok=True)
        self.cfg.instances_dir.mkdir(parents=True, exist_ok=True)
        try:
            await asyncio.gather(sup.reconcile(), sup.reconcile(), sup.reconcile())
            await self._wait(lambda: asyncio.sleep(0, sup.procs[iid].running))
            await asyncio.sleep(0.5)
            log = (self.cfg.logs_dir / f"{iid}.log").read_text()
            self.assertEqual(log.count("=== запуск"), 1)
        finally:
            await sup.shutdown()

    async def test_bot_change_resets_group_and_notifies(self):
        import baksi.instances as inst_mod
        from baksi.tg import BotInfo
        sent = []

        class N:
            def send(self, chat_id, text, markup=None):
                sent.append((chat_id, text))
        sup = Supervisor(self.cfg, self.db, self.catalog, self.vault)
        instances = inst_mod.Instances(self.cfg, self.db, self.catalog, self.vault, sup, N())
        iid = await self._instance("good")
        await self.db.run("UPDATE instances SET bot_id = 1, bot_username = 'old_bot', state = ? WHERE id = ?",
                          json.dumps({"chat_id": -100, "title": "Группа"}), iid)
        kit_state = self.cfg.instances_dir / str(iid) / "kit_state.json"
        kit_state.parent.mkdir(parents=True, exist_ok=True)
        kit_state.write_text(json.dumps({"chat_id": -100, "title": "Группа"}))
        orig = inst_mod.check_token

        async def fake_check(token, proxy=""):
            return BotInfo(id=2, username="new_bot", name="New")
        inst_mod.check_token = fake_check
        try:
            await instances.set_token(10, iid, "123456:" + "B" * 35)
        finally:
            inst_mod.check_token = orig
            await sup.shutdown()
        state = json.loads(await self.db.value("SELECT state FROM instances WHERE id = ?", iid))
        self.assertNotIn("chat_id", state)
        self.assertEqual(state["old_bot"], "old_bot")
        self.assertNotIn("chat_id", json.loads(kit_state.read_text()))
        self.assertIn("новый бот @new_bot", sent[-1][1])
        view = instances.view(await self.db.one("SELECT * FROM instances WHERE id = ?", iid))
        self.assertEqual(view["bot_changed"]["old"], "old_bot")

    async def test_mirrors_lifecycle(self):
        """Зеркала: только у оплаченного, подхватываются на ходу, основного снесли - «ожидайте», новый токен -
        уведомление людям зеркал, личные зеркала людей."""
        import baksi.instances as inst_mod
        from baksi.instances import InstanceError
        from baksi.tg import BotInfo
        sent = []

        class N:
            def send(self, chat_id, text, markup=None):
                sent.append(text)

            def owners(self, text):
                pass
        sup = Supervisor(self.cfg, self.db, self.catalog, self.vault)
        instances = inst_mod.Instances(self.cfg, self.db, self.catalog, self.vault, sup, N())
        sup.on_event = instances.on_event
        iid = await self._instance("good")
        await self.db.run("UPDATE instances SET bot_id = 123456, bot_username = 'main_bot', state = ? WHERE id = ?",
                          json.dumps({"chat_id": -100, "title": "G"}), iid)
        names = {"123456": "main_bot", "222222": "mirror_a", "333333": "new_bot", "444444": "mirror_b",
                 "555555": "people_bot", "666666": "people2_bot"}

        async def fake_check(token, proxy=""):
            bid = token.split(":")[0]
            return BotInfo(id=int(bid), username=names[bid], name=names[bid])
        orig = inst_mod.check_token
        inst_mod.check_token = fake_check
        tok = lambda bid: f"{bid}:" + "M" * 35  # noqa: E731
        data = self.cfg.instances_dir / str(iid)
        task = asyncio.create_task(sup.run())

        async def env_line(expected):
            return await self._wait(lambda: asyncio.sleep(0, any(line.endswith(expected) for line in sup.logs(iid)
                                                                  if " env " in line)))
        try:
            # пробный период - зеркала нельзя
            await self.db.run("UPDATE instances SET trial = 1 WHERE id = ?", iid)
            with self.assertRaises(InstanceError):
                await instances.add_mirror(10, iid, tok(222222))
            await self.db.run("UPDATE instances SET trial = 0 WHERE id = ?", iid)
            await instances.add_mirror(10, iid, tok(222222))
            with self.assertRaises(InstanceError):
                await instances.add_mirror(10, iid, tok(222222))  # уже зеркало
            with self.assertRaises(InstanceError):
                await instances.add_mirror(10, iid, tok(123456))  # это основной
            # без перезапуска: токен в файле, бот подхватит сам
            self.assertEqual(json.loads((data / "mirror_tokens.json").read_text())["tokens"], [tok(222222)])
            platform = json.loads((data / "platform.json").read_text())
            self.assertTrue(platform["paid"])
            self.assertEqual(platform["bot"]["username"], "main_bot")
            await sup.restart(iid)
            self.assertTrue(await env_line("env 222222 - - 123456"), sup.logs(iid))
            # Telegram снёс основного: вместо модуля - «ожидайте» на зеркалах
            await instances.on_event(iid, {"event": "bot_bad", "bot_id": 123456})
            self.assertEqual(await self.db.value("SELECT token_bad FROM instances WHERE id = ?", iid), 1)
            self.assertIn("Зеркала работают дальше: @mirror_a", sent[-1])
            self.assertTrue(await self._wait(lambda: asyncio.sleep(0, sup.procs[iid].entry == "baksi_waiting")))
            before = await self.db.value("SELECT bot_username FROM instances WHERE id = ?", iid)
            await instances.on_event(iid, {"event": "ready", "username": "mirror_a", "main_down": True})
            self.assertEqual(await self.db.value("SELECT bot_username FROM instances WHERE id = ?", iid), before)
            # вставили токен нового основного: модуль снова, людям зеркал уйдёт новая ссылка, группа не сброшена
            await instances.set_token(10, iid, tok(333333))
            self.assertEqual(await self.db.value("SELECT announce FROM instances WHERE id = ?", iid), "new_bot")
            self.assertEqual(json.loads(await self.db.value("SELECT state FROM instances WHERE id = ?", iid))["chat_id"], -100)
            self.assertTrue(await env_line("env 222222 - new_bot 333333"), sup.logs(iid))
            self.assertEqual(sup.procs[iid].entry, "bot")
            await instances.on_event(iid, {"event": "announced", "username": "new_bot", "sent": 5})
            self.assertEqual(await self.db.value("SELECT announce FROM instances WHERE id = ?", iid), "")
            self.assertIn("доставлено 5", sent[-1])
            # зеркало снесли: бот работает без него
            await instances.on_event(iid, {"event": "bot_bad", "bot_id": 222222})
            self.assertEqual(await self.db.value("SELECT bad FROM mirrors WHERE bot_id = 222222"), 1)
            # отключается на ходу: токена больше нет в файле, перезапуска не нужно
            self.assertEqual(json.loads((data / "mirror_tokens.json").read_text())["tokens"], [])
            # «сделать основным»: прежний основной становится зеркалом
            await instances.add_mirror(10, iid, tok(444444))
            mid = await self.db.value("SELECT id FROM mirrors WHERE bot_id = 444444")
            await instances.promote_mirror(10, iid, mid)
            self.assertEqual(await self.db.value("SELECT bot_id FROM instances WHERE id = ?", iid), 444444)
            self.assertTrue(await env_line("env 333333 - - 444444"), sup.logs(iid))
            # личное зеркало человека из бота
            await instances.on_event(iid, {"event": "mirror_request", "user_id": 777})
            self.assertEqual((await self.db.get_setting("qb:777"))["kind"], "people")
            await instances.add_mirror(None, iid, tok(555555), created_by=777)
            platform = json.loads((data / "platform.json").read_text())
            self.assertEqual(platform["user_mirrors"], {"777": "people_bot"})
            with self.assertRaises(InstanceError):
                await instances.add_mirror(None, iid, tok(666666), created_by=777)  # одно на человека
            pid = await self.db.value("SELECT id FROM mirrors WHERE bot_id = 555555")
            with self.assertRaises(InstanceError):
                await instances.promote_mirror(10, iid, pid)  # бот человека основным не делаем
            await instances.set_people_mirrors(10, iid, False)
            with self.assertRaises(InstanceError):
                await instances.add_mirror(None, iid, tok(666666), created_by=888)
            # чистка: нерабочие и личные без нажатий 15 дней удаляются, запасные владельца остаются
            told = []

            async def fake_tell(token_enc, chat_id, text):
                told.append((chat_id, text))
            instances._tell = fake_tell
            old = int(time.time()) - 16 * 86400
            await self.db.run("UPDATE mirrors SET created_at = ?", old)
            await instances.on_event(iid, {"event": "mirror_seen", "bot_ids": []})
            stats = await instances.cleanup_mirrors()
            self.assertEqual(stats, {"bad": 1, "unused": 1})
            left = [r["bot_id"] for r in await self.db.all("SELECT bot_id FROM mirrors ORDER BY bot_id")]
            self.assertEqual(left, [333333], "запасное зеркало владельца не удаляется")
            self.assertEqual(told[0][0], 777)
            self.assertIn("/mirror", told[0][1])
            # пользовались недавно - не удаляем
            await instances.set_people_mirrors(10, iid, True)
            await instances.add_mirror(None, iid, tok(666666), created_by=888)
            await self.db.run("UPDATE mirrors SET created_at = ? WHERE bot_id = 666666", old)
            await instances.on_event(iid, {"event": "mirror_seen", "bot_ids": [666666]})
            self.assertEqual((await instances.cleanup_mirrors())["unused"], 0)
            # человек сам удалил своё зеркало
            await instances.on_event(iid, {"event": "mirror_delete", "user_id": 888})
            self.assertIsNone(await self.db.value("SELECT 1 FROM mirrors WHERE created_by = 888"))
            self.assertNotIn(tok(666666), json.loads((data / "mirror_tokens.json").read_text())["tokens"])
        finally:
            inst_mod.check_token = orig
            await sup.shutdown()
            task.cancel()

    async def test_quick_bot(self):
        """Бот в один клик: Telegram создал бота - платформа берёт токен и подключает по намерению клиента."""
        import baksi.instances as inst_mod
        from types import SimpleNamespace
        from aiogram.methods import GetManagedBotToken
        from baksi.instances import InstanceError
        from baksi.quickbot import QuickBot, suggest_username
        from baksi.tg import BotInfo

        class N:
            def send(self, *a, **k):
                pass

            def owners(self, *a, **k):
                pass
        sup = Supervisor(self.cfg, self.db, self.catalog, self.vault)
        instances = inst_mod.Instances(self.cfg, self.db, self.catalog, self.vault, sup, N())
        names = {"700001": "quick_a_bot", "700002": "quick_b_bot", "700003": "orphan_bot"}

        async def fake_check(token, proxy=""):
            bid = token.split(":")[0]
            return BotInfo(id=int(bid), username=names[bid], name="Q")

        async def hub_bot(method):
            assert isinstance(method, GetManagedBotToken)
            return f"{method.user_id}:" + "Q" * 35
        app = SimpleNamespace(db=self.db, vault=self.vault, catalog=self.catalog, instances=instances, sup=sup,
                              bot=hub_bot, hub_username="hub_bot", is_owner=lambda uid: uid == 1)
        quick = QuickBot(app)
        quick.note_me(SimpleNamespace(can_manage_bots=True))
        self.assertTrue(quick.enabled)
        for _ in range(50):
            u = suggest_username("Shop.Main_bot")
            self.assertRegex(u, r"^[a-z][a-z0-9_]{3,27}bot$")
            self.assertLessEqual(len(u), 32)
        orig = inst_mod.check_token
        inst_mod.check_token = fake_check
        try:
            iid = await self._instance("good")
            await self.db.run("UPDATE instances SET token_enc = NULL WHERE id = ?", iid)
            with self.assertRaises(InstanceError):
                await quick.start(10, iid, "mirror")  # зеркало без основного
            r = await quick.start(10, iid, "main")
            self.assertTrue(r["url"].startswith("https://t.me/newbot/hub_bot/"))
            status, info, got = await quick.on_managed(10, SimpleNamespace(id=700001, username="quick_a_bot"))
            self.assertEqual((status, info.username, got), ("attached", "quick_a_bot", iid))
            self.assertEqual(await self.db.value("SELECT bot_id FROM instances WHERE id = ?", iid), 700001)
            # зеркало в один клик: похожий адрес, то же имя
            r = await quick.start(10, iid, "mirror")
            self.assertTrue(r["username"].startswith("quick_a_"))
            status, info, _ = await quick.on_managed(10, SimpleNamespace(id=700002, username="quick_b_bot"))
            self.assertEqual(status, "attached")
            self.assertEqual(await self.db.value("SELECT COUNT(*) FROM mirrors WHERE instance_id = ?", iid), 1)
            # смена токена у уже подключённого - подхватываем
            status, *_ = await quick.on_managed(10, SimpleNamespace(id=700001, username="quick_a_bot"))
            self.assertEqual(status, "refreshed")
            # без намерения - сироту можно подключить только своему создателю
            status, *_ = await quick.on_managed(10, SimpleNamespace(id=700003, username="orphan_bot"))
            self.assertEqual(status, "orphan")
            with self.assertRaises(InstanceError):
                await quick.attach(99, 700003, iid, "mirror")
            info = await quick.attach(10, 700003, iid, "mirror")
            self.assertEqual(info.username, "orphan_bot")
        finally:
            inst_mod.check_token = orig
            await sup.shutdown()

    async def test_crash_backoff(self):
        sup = Supervisor(self.cfg, self.db, self.catalog, self.vault)
        iid = await self._instance("crash")
        task = asyncio.create_task(sup.run())
        try:
            self.assertTrue(await self._wait(lambda: self.db.value(
                "SELECT status = 'restarting' FROM instances WHERE id = ?", iid)))
            self.assertGreaterEqual(sup.procs[iid].restarts, 1)
            self.assertEqual(sup.procs[iid].last_exit, 3)
        finally:
            await sup.shutdown()
            task.cancel()

    async def test_memory_limit(self):
        problems = []
        sup = Supervisor(self.cfg, self.db, self.catalog, self.vault)

        async def on_problem(iid, kind, details):
            problems.append(kind)
        sup.on_problem = on_problem
        iid = await self._instance("hog")
        try:
            await sup.reconcile()
            for _ in range(100):
                if iid in sup.procs and sup.procs[iid].running:
                    break
                await asyncio.sleep(0.1)
            await asyncio.sleep(1)
            await sup.watchdog()
            await sup.watchdog()
            self.assertEqual(problems, [], "короткий скачок памяти не повод убивать бота")
            await sup.watchdog()
            self.assertIn("memory", problems)
        finally:
            await sup.shutdown()


if __name__ == "__main__":
    unittest.main()
