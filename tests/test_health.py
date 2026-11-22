"""Сторож связи с Telegram: перебой пишется в лог, владелец узнаёт о нём после восстановления."""
import asyncio
import time
import unittest
from types import SimpleNamespace

from aiogram.exceptions import TelegramNetworkError

from baksi import jobs


class FakeBot:
    def __init__(self, plan):
        self.plan = list(plan)

    async def get_me(self, request_timeout=None):
        ok = self.plan.pop(0) if self.plan else True
        if not ok:
            raise TelegramNetworkError(method=None, message="Request timeout error")
        return SimpleNamespace(id=1)


class TgWatch(unittest.IsolatedAsyncioTestCase):
    async def run_watch(self, plan, outage_notify):
        sent = []
        app = SimpleNamespace(bot=FakeBot(plan), notifier=SimpleNamespace(owners=sent.append))
        old = jobs.TG_PROBE_EVERY, jobs.TG_OUTAGE_NOTIFY
        jobs.TG_PROBE_EVERY, jobs.TG_OUTAGE_NOTIFY = 0.01, outage_notify
        try:
            task = asyncio.create_task(jobs.tg_watch_loop(app))
            await asyncio.sleep(0.01 * (len(plan) + 4))
            task.cancel()
        finally:
            jobs.TG_PROBE_EVERY, jobs.TG_OUTAGE_NOTIFY = old
        return sent

    async def test_long_outage_notifies_owner_once(self):
        with self.assertLogs("baksi.jobs", "WARNING") as logs:
            sent = await self.run_watch([False, False, False, True, True], outage_notify=0)
        self.assertEqual(len(sent), 1)
        self.assertIn("связь с Telegram", sent[0])
        self.assertTrue(any("Нет связи с Telegram" in line for line in logs.output))
        self.assertTrue(any("восстановилась" in line for line in logs.output))

    async def test_short_blip_only_logged(self):
        sent = await self.run_watch([False, True], outage_notify=3600)
        self.assertEqual(sent, [])

    async def test_lag_loop_reports_blocked_loop(self):
        app = SimpleNamespace()
        old = jobs.LAG_WARN
        jobs.LAG_WARN = 0.1
        try:
            with self.assertLogs("baksi.jobs", "WARNING") as logs:
                task = asyncio.create_task(jobs.lag_loop(app))
                await asyncio.sleep(0.05)
                time.sleep(1.3)  # имитация зависания главного цикла
                await asyncio.sleep(1.2)
                task.cancel()
        finally:
            jobs.LAG_WARN = old
        self.assertTrue(any("Платформа не отвечала" in line for line in logs.output))


if __name__ == "__main__":
    unittest.main()
