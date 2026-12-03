"""Запуск: python -m assistant

Один процесс поднимает бота (long polling), планировщик и веб-сервер
(возврат после входа через Google и демо-дневник).
"""

from __future__ import annotations

import asyncio
import logging
import sys

import httpx
import uvicorn
from aiogram import Bot
from aiogram.client.session.aiohttp import AiohttpSession

from assistant.bot import google_flow
from assistant.bot.app import build_dispatcher, setup_commands
from assistant.bot.common import TelegramNotifier
from assistant.config import get_settings
from assistant.db import create_engine_and_factory, init_db
from assistant.db.models import User
from assistant.deps import Deps
from assistant.integrations.diary import DiaryClient
from assistant.integrations.google import GoogleClient
from assistant.integrations.weather import WeatherService
from assistant.llm.agent import Agent
from assistant.llm.client import MonitoredLLM, OpenAICompatClient
from assistant.scheduler import Scheduler
from assistant.services.monitor import Monitor
from assistant.stt import build_stt
from assistant.web import build_web_app

log = logging.getLogger("assistant")


async def main() -> None:
    settings = get_settings()
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="replace")  # консоль Windows не всегда в UTF-8
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    for noisy in ("httpx", "httpx2", "huggingface_hub"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    if not settings.bot_token:
        sys.exit("В файле .env не задан BOT_TOKEN. Скопируйте .env.example в .env и заполните его.")

    engine, session_factory = create_engine_and_factory(settings.database_url)
    await init_db(engine)

    http = httpx.AsyncClient(timeout=20)
    bot = Bot(settings.bot_token, session=AiohttpSession(proxy=settings.telegram_proxy or None))

    async def notify_admins(text: str) -> None:
        """Оповещения о сбоях уходят всем администраторам из ADMIN_IDS."""
        for admin_id in settings.admin_id_set:
            try:
                await bot.send_message(admin_id, text)
            except Exception:  # noqa: BLE001 - администратор мог не начать диалог с ботом
                log.warning("Не удалось отправить оповещение администратору %s", admin_id)

    monitor = Monitor(notify_admins, settings.default_timezone)
    if not settings.admin_id_set:
        log.warning("ADMIN_IDS не задан — оповещения о сбоях и команды администратора отключены.")

    llm = None
    if settings.llm_api_key:
        llm = MonitoredLLM(
            OpenAICompatClient(
                settings.llm_api_key, settings.llm_base_url, settings.llm_model, settings.llm_aux_model, settings.llm_timeout
            ),
            monitor,
        )
    else:
        log.warning("LLM_API_KEY не задан — свободный диалог отключён, работают только команды.")

    deps = Deps(
        settings=settings,
        notifier=TelegramNotifier(bot),
        weather=WeatherService(http, monitor=monitor),
        diary=DiaryClient(settings.diary_base_url, http, monitor=monitor),
        google=GoogleClient(settings, http, monitor=monitor),
        llm=llm,
        stt=build_stt(settings),
        monitor=monitor,
    )
    if not deps.google.configured:
        log.warning("Google Календарь не настроен (GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET, PUBLIC_BASE_URL, SECRET_KEY).")

    async def on_google_connected(user_id: int) -> None:
        async with session_factory() as session:
            user = await session.get(User, user_id)
            await google_flow.send_status(bot, session, deps, user, prefix="✅ Google Календарь подключён.\n\n")
            await session.commit()

    web = uvicorn.Server(
        uvicorn.Config(
            build_web_app(deps, session_factory, on_google_connected),
            host=settings.web_host,
            port=settings.web_port,
            log_level="warning",
        )
    )
    dispatcher = build_dispatcher()
    await setup_commands(bot)
    me = await bot.me()
    log.info("Бот @%s запущен. Веб-сервер: http://%s:%s (дневник — /diary)", me.username, settings.web_host, settings.web_port)

    jobs = [
        asyncio.create_task(
            dispatcher.start_polling(
                bot, handle_signals=False, deps=deps, agent=Agent(deps), session_factory=session_factory
            ),
            name="polling",
        ),
        asyncio.create_task(web.serve(), name="web"),
        asyncio.create_task(Scheduler(session_factory, deps).run(), name="scheduler"),
    ]
    try:
        # Завершение любой части (обычно веб-сервер ловит Ctrl+C) останавливает всё приложение.
        done, _pending = await asyncio.wait(jobs, return_when=asyncio.FIRST_COMPLETED)
        for job in done:
            if not job.cancelled() and job.exception():
                log.error("Часть приложения «%s» упала", job.get_name(), exc_info=job.exception())
    finally:
        # Веб-серверу даём завершиться штатно, остальное отменяем.
        web.should_exit = True
        for job in jobs:
            if job.get_name() != "web":
                job.cancel()
        await asyncio.gather(*jobs, return_exceptions=True)
        await bot.session.close()
        await http.aclose()
        await engine.dispose()
        log.info("Остановлено.")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
