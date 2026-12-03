"""Проверяет БД, веб-приложение и STT без Telegram polling и внешних запросов.

Создаёт базы/таблицы, если их ещё нет. Запускать с окружением и пользователем службы.
"""

import asyncio

import httpx

from assistant.config import Settings
from assistant.db import create_engine_and_factory, init_db
from assistant.deps import Deps
from assistant.integrations.diary import DiaryClient
from assistant.integrations.google import GoogleClient
from assistant.integrations.weather import WeatherService
from assistant.services.notifier import MemoryNotifier
from assistant.stt import build_stt
from assistant.web import build_web_app


async def main() -> None:
    settings = Settings()
    engine, factory = create_engine_and_factory(settings.database_url)
    try:
        await init_db(engine)
        print("Database initialization: OK", flush=True)
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(503))) as http:
            deps = Deps(
                settings=settings,
                notifier=MemoryNotifier(),
                weather=WeatherService(http),
                diary=DiaryClient(settings.diary_base_url, http),
                google=GoogleClient(settings, http),
            )
            app = build_web_app(deps, factory)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://localhost") as client:
                assert (await client.get("/health")).json() == {"status": "ok"}
                assert (await client.get("/diary/")).status_code == 200
                assert (await client.get("/diary/teacher")).status_code in (401, 404)
                assert (await client.get("/oauth/google/callback")).status_code == 400
            print("Web routes and teacher authentication: OK", flush=True)
        stt = build_stt(settings)
        if stt is None:
            raise RuntimeError("STT dependencies are missing")
        stt._model = stt._create(settings.whisper_device, settings.whisper_compute_type)
        import numpy as np

        stt._decode(np.zeros(16000, dtype=np.float32))
        print("STT offline load and inference: OK", flush=True)
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
