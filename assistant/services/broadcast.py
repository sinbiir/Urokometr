"""Рассылка служебного сообщения всем зарегистрированным пользователям."""

from __future__ import annotations

import asyncio

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from assistant.db.models import User
from assistant.deps import Deps


async def recipients(session: AsyncSession) -> list[User]:
    return list(await session.scalars(select(User).order_by(User.id)))


async def send_to_all(session: AsyncSession, deps: Deps, text: str) -> tuple[int, int]:
    """Отправляет текст каждому пользователю. Возвращает (доставлено, не доставлено).

    Сбой доставки одному человеку (например, он заблокировал бота) рассылку не прерывает.
    Пауза между сообщениями держит темп ниже ограничения Telegram на частоту отправки.
    """
    delivered = failed = 0
    for user in await recipients(session):
        if await deps.notifier.send(session, user, text, kind="broadcast"):
            delivered += 1
        else:
            failed += 1
        await asyncio.sleep(deps.settings.broadcast_pause_seconds)
    return delivered, failed
