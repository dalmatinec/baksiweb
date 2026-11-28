import asyncio
import logging
from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode

from aiogram.client.session.aiohttp import AiohttpSession

from config import BOT_TOKEN, PROXY_URL, IN_PLATFORM
from handlers_user import router as user_router
from handlers_group import router as group_router
from groups import router as groups_router
from admins import router as admins_router

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s"
)
logger = logging.getLogger(__name__)


async def run_scheduler(bot: Bot):
    from send_group import run_scheduled_mailing
    while True:
        try:
            await run_scheduled_mailing(bot)
        except Exception as e:
            logger.exception(f"Ошибка в планировщике: {e}")
            await asyncio.sleep(5)


async def main():
    logger.info("Запуск бота...")

    session = AiohttpSession(proxy=PROXY_URL) if PROXY_URL else AiohttpSession()
    if PROXY_URL:
        logger.info(f"Работаю через прокси {PROXY_URL}")

    default = DefaultBotProperties(parse_mode=ParseMode.HTML)
    mirrors = None
    if IN_PLATFORM:
        import baksi_mirrors  # зеркала: несколько токенов - один бот с общей базой
        bots = baksi_mirrors.create(BOT_TOKEN, session=session, default=default)
        bot = bots[0]
    else:
        bot = Bot(token=BOT_TOKEN, session=session, default=default)
        bots = [bot]

    dp = Dispatcher()
    if IN_PLATFORM:
        mirrors = await baksi_mirrors.setup(dp, bots)

    captcha = None
    if IN_PLATFORM:
        import baksi_kit
        from baksi_captcha import Captcha
        from utils import is_admin
        dp.include_router(baksi_kit.bind_router())
        # капча для тех, кто пишет боту в личку; админы её не проходят. Настройка: /captcha в личке бота
        captcha = await Captcha(exempt=is_admin).setup(dp)

    dp.include_router(user_router)
    dp.include_router(group_router)
    dp.include_router(groups_router)
    dp.include_router(admins_router)

    # Сначала сетевой вызов, ПОТОМ фоновые задачи — чтобы планировщик
    # рассылок не конкурировал за event loop прямо в момент старта бота.
    await bot.delete_webhook(drop_pending_updates=True)

    scheduler_task = asyncio.create_task(run_scheduler(bot))

    if IN_PLATFORM:
        import baksi_kit
        await baksi_kit.ready(bot)

    logger.info("Бот запущен!")

    try:
        await dp.start_polling(*(mirrors.polling_bots() if mirrors else bots),
                               allowed_updates=dp.resolve_used_update_types())
    finally:
        scheduler_task.cancel()
        if mirrors:
            await mirrors.close()
        if captcha:
            await captcha.close()
        try:
            await scheduler_task
        except asyncio.CancelledError:
            pass
        await bot.session.close()
        logger.info("Бот остановлен.")


if __name__ == "__main__":
    asyncio.run(main())
