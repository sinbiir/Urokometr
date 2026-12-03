"""Сводная статистика для администратора бота (/stats). Только числа, без личных данных."""

from __future__ import annotations

import datetime as dt

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from assistant.db.models import (
    HW_EVALUATED,
    OCC_CONFIRMED,
    OCC_DONE,
    ROLE_CHILD,
    ROLE_PARENT,
    ChatMessage,
    CheckIn,
    Family,
    GoogleAccount,
    HomeworkSession,
    PhotoTask,
    RewardClaim,
    StarEntry,
    Task,
    TaskOccurrence,
    TestPrep,
    User,
)
from assistant.deps import Deps


async def _count(session: AsyncSession, column, *conditions) -> int:  # noqa: ANN001
    return int(await session.scalar(select(func.count(column)).where(*conditions)) or 0)


async def collect(session: AsyncSession, deps: Deps) -> str:
    now = deps.now()
    day, week = now - dt.timedelta(days=1), now - dt.timedelta(days=7)

    sessions = list(
        await session.scalars(select(HomeworkSession).where(HomeworkSession.status == HW_EVALUATED))
    )
    marks = [hw.evaluation["mark"] for hw in sessions if hw.evaluation and hw.evaluation.get("mark")]
    average = f"{sum(marks) / len(marks):.1f}".replace(".", ",") if marks else "—"
    stars_given = await session.scalar(select(func.coalesce(func.sum(StarEntry.amount), 0)).where(StarEntry.amount > 0))

    done = (OCC_DONE, OCC_CONFIRMED)
    lines = [
        "📈 Статистика бота",
        "",
        f"Семей: {await _count(session, Family.id)}",
        f"Пользователей: {await _count(session, User.id)} "
        f"(родителей {await _count(session, User.id, User.role == ROLE_PARENT)}, "
        f"детей {await _count(session, User.id, User.role == ROLE_CHILD)})",
        f"Активны за сутки: {await _count(session, User.id, User.last_seen_at >= day)}, "
        f"за неделю: {await _count(session, User.id, User.last_seen_at >= week)}",
        "",
        f"Заданий создано: {await _count(session, Task.id)}, "
        f"выполнено: {await _count(session, TaskOccurrence.id, TaskOccurrence.status.in_(done))} "
        f"(за неделю {await _count(session, TaskOccurrence.id, TaskOccurrence.status.in_(done), TaskOccurrence.done_at >= week)})",
        f"Сессий с контрольными вопросами: {len(sessions)}, средняя оценка {average}",
        f"Задач разобрано по фото: {await _count(session, PhotoTask.id)}",
        f"Подготовок к контрольным: {await _count(session, TestPrep.id)}",
        f"Звёзд начислено: {int(stars_given or 0)}, наград запрошено: {await _count(session, RewardClaim.id)}",
        f"Отметок «в школе / дома»: {await _count(session, CheckIn.id)}",
        f"Подключено аккаунтов Google: {await _count(session, GoogleAccount.id, GoogleAccount.active.is_(True))}",
        f"Сообщений в диалогах с моделью: {await _count(session, ChatMessage.id, ChatMessage.payload['role'].as_string() == 'user')} "
        f"(за неделю {await _count(session, ChatMessage.id, ChatMessage.payload['role'].as_string() == 'user', ChatMessage.created_at >= week)})",
    ]
    return "\n".join(lines)
