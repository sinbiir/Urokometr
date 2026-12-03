"""Веб-сервер бота: возврат после входа через Google и демо-дневник на /diary.

На VPS HTTPS завершает Caddy; PUBLIC_BASE_URL содержит публичный адрес приложения.
"""

from __future__ import annotations

import html
import logging
from typing import Awaitable, Callable

from fastapi import FastAPI
from fastapi.responses import HTMLResponse
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from assistant.deps import Deps
from assistant.integrations.google import CALLBACK_PATH, GoogleError
from assistant.services import google_accounts
from diary_site import create_app as create_diary_app

log = logging.getLogger(__name__)

_PAGE = """<!doctype html><html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>{title}</title>
<style>body{{font:17px/1.5 system-ui,sans-serif;max-width:32rem;margin:18vh auto;padding:0 20px;
background:#f4f1ea;color:#23262b}}@media(prefers-color-scheme:dark){{body{{background:#17191c;color:#e8e6e1}}}}
h1{{font-size:24px}}</style></head><body><h1>{title}</h1><p>{text}</p></body></html>"""


def _page(title: str, text: str, status: int = 200) -> HTMLResponse:
    return HTMLResponse(_PAGE.format(title=html.escape(title), text=html.escape(text)), status_code=status)


def build_web_app(
    deps: Deps,
    session_factory: async_sessionmaker[AsyncSession],
    on_google_connected: Callable[[int], Awaitable[None]] | None = None,
) -> FastAPI:
    app = FastAPI(title="AI School Assistant", docs_url=None, redoc_url=None, openapi_url=None)

    @app.get("/", response_class=HTMLResponse)
    async def index() -> HTMLResponse:
        text = 'Веб-сервер бота запущен. Демо-дневник: <a href="diary/">открыть</a>.'
        return HTMLResponse(_PAGE.format(title="Ассистент работает", text=text))

    @app.get("/health")
    async def health() -> dict:
        return {"status": "ok"}

    @app.get(CALLBACK_PATH, response_class=HTMLResponse)
    async def google_callback(code: str | None = None, state: str | None = None, error: str | None = None) -> HTMLResponse:
        if error or not code or not state:
            return _page("Доступ не выдан", "Вернитесь в Telegram и отправьте боту /google, чтобы попробовать ещё раз.", 400)
        async with session_factory() as session:
            user = await google_accounts.consume_state(session, deps, state)
            if user is None:
                await session.commit()
                return _page("Ссылка устарела", "Вернитесь в Telegram и отправьте боту /google ещё раз.", 400)
            try:
                await google_accounts.connect(session, deps, user, code)
            except GoogleError as exc:
                await session.commit()
                log.warning("Не удалось подключить Google: %s", exc)
                return _page("Не получилось подключить Google", str(exc), 502)
            await session.commit()
            user_id = user.id
        if on_google_connected is not None:
            try:
                await on_google_connected(user_id)
            except Exception:  # noqa: BLE001 - аккаунт уже подключён, сбой сообщения не критичен
                log.exception("Не удалось сообщить пользователю о подключении Google")
        return _page("Google Календарь подключён", "Вернитесь в Telegram: бот предложит выбрать календари.")

    app.mount("/diary", create_diary_app(deps.settings.diary_db_path, deps.settings.diary_teacher_password))
    return app
