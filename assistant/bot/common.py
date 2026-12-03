"""Общее для обработчиков: клавиатуры, отправка длинных сообщений, фильтр регистрации, уведомления."""

from __future__ import annotations

import asyncio
import datetime as dt
from typing import Any, Awaitable, Callable

from aiogram import BaseMiddleware, Bot
from aiogram.exceptions import TelegramRetryAfter
from aiogram.filters import BaseFilter
from aiogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    TelegramObject,
)

from assistant.db.models import User
from assistant.services import users
from assistant.services.notifier import Buttons, Notifier
from assistant.timeutil import utcnow

MESSAGE_LIMIT = 4000
SEEN_EVERY = dt.timedelta(minutes=5)


def markup(buttons: Buttons | None) -> InlineKeyboardMarkup | None:
    """Ряды (подпись, данные) -> клавиатура. Данные, начинающиеся с http, становятся кнопкой-ссылкой."""
    if not buttons:
        return None
    rows = []
    for row in buttons:
        rows.append(
            [
                InlineKeyboardButton(text=text, url=data)
                if data.startswith(("http://", "https://"))
                else InlineKeyboardButton(text=text, callback_data=data)
                for text, data in row
            ]
        )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def split_text(text: str, limit: int = MESSAGE_LIMIT) -> list[str]:
    """Режет длинный текст по границам строк: у Telegram предел 4096 символов на сообщение."""
    chunks = []
    while len(text) > limit:
        cut = text.rfind("\n", 0, limit)
        cut = cut if cut > limit // 2 else limit
        chunks.append(text[:cut])
        text = text[cut:].lstrip("\n")
    if text or not chunks:
        chunks.append(text or "…")
    return chunks


async def answer(message: Message, text: str, buttons: Buttons | None = None) -> None:
    chunks = split_text(text)
    for index, chunk in enumerate(chunks):
        await message.answer(chunk, reply_markup=markup(buttons) if index == len(chunks) - 1 else None)


class TelegramNotifier(Notifier):
    def __init__(self, bot: Bot) -> None:
        self._bot = bot

    async def _deliver(self, tg_id: int, text: str, buttons: Buttons | None) -> bool:
        chunks = split_text(text)
        for index, chunk in enumerate(chunks):
            keyboard = markup(buttons) if index == len(chunks) - 1 else None
            try:
                await self._bot.send_message(tg_id, chunk, reply_markup=keyboard)
            except TelegramRetryAfter as limit:
                # Telegram попросил притормозить (бывает при рассылке) — ждём и повторяем один раз.
                await asyncio.sleep(limit.retry_after + 1)
                await self._bot.send_message(tg_id, chunk, reply_markup=keyboard)
        return True


class DbMiddleware(BaseMiddleware):
    """Открывает сессию БД на одно обновление и находит пользователя по Telegram ID.

    Кто пользователь и какая у него роль, определяется здесь, на сервере, —
    ни текст сообщения, ни модель на это повлиять не могут.
    """

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        async with data["session_factory"]() as session:
            tg_user = data.get("event_from_user")
            data["session"] = session
            user = await users.get_by_tg(session, tg_user.id) if tg_user else None
            data["user"] = user
            now = utcnow()
            if user is not None and (user.last_seen_at is None or now - user.last_seen_at > SEEN_EVERY):
                # Время активности (для статистики) пишем сразу и отдельно. Если оставить запись «висеть»
                # до конца обработчика, база будет заблокирована всё время, пока отвечает модель.
                user.last_seen_at = now
                await session.commit()
            try:
                result = await handler(event, data)
                await session.commit()
                return result
            except Exception:
                await session.rollback()
                raise


class Registered(BaseFilter):
    async def __call__(self, event: TelegramObject, user: User | None = None) -> bool:
        return user is not None


class IsParent(BaseFilter):
    async def __call__(self, event: TelegramObject, user: User | None = None) -> bool:
        return user is not None and user.is_parent


async def done_text(session, user: User, occurrence) -> str:  # noqa: ANN001
    """Ответ ребёнку после отметки задания: что отмечено и сколько звёзд получено."""
    from assistant.services import stars

    text = f"✅ Отметил: {occurrence.task.description}. Родителям отправил уведомление."
    if occurrence.task.stars:
        text += f"\n⭐ +{stars.plural(occurrence.task.stars)}, всего {await stars.balance(session, user)}."
    return text
