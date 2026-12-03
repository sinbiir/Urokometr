"""Будильники и напоминания.

Таблица `reminder` — источник истины: планировщик раз в N секунд выбирает
наступившие записи, поэтому напоминания переживают перезапуск бота.
"""

from __future__ import annotations

import datetime as dt

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from assistant.db.models import (
    REM_CANCELLED,
    REM_MISSED,
    REM_SCHEDULED,
    REM_SENT,
    Reminder,
    User,
)
from assistant.deps import Deps
from assistant.services import recurrence
from assistant.services.users import UserError
from assistant.timeutil import fmt_time, get_tz, parse_time, to_local, to_utc

LATE_NOTE_AFTER = dt.timedelta(minutes=5)
DROP_AFTER = dt.timedelta(hours=24)


async def create(
    session: AsyncSession,
    *,
    user_id: int,
    text: str,
    fire_at: dt.datetime,
    kind: str = "reminder",
    rule: str | None = None,
    time_of_day: str | None = None,
    ref: str | None = None,
    created_by: int | None = None,
) -> Reminder:
    if ref:
        existing = await session.scalar(
            select(Reminder).where(
                Reminder.ref == ref, Reminder.user_id == user_id, Reminder.status == REM_SCHEDULED
            )
        )
        if existing is not None:
            existing.fire_at = fire_at
            existing.text = text
            return existing
    reminder = Reminder(
        user_id=user_id,
        text=text,
        fire_at=fire_at,
        kind=kind,
        rule=rule,
        time_of_day=time_of_day,
        ref=ref,
        created_by=created_by,
    )
    session.add(reminder)
    await session.flush()
    return reminder


def next_time(time_of_day: str, tz, now: dt.datetime, rule: str | None = None) -> dt.datetime:
    """Ближайший момент времени HH:MM (с учётом правила повторения) строго после `now`."""
    clock = parse_time(time_of_day)
    day = to_local(now, tz).date()
    for _ in range(9):
        candidate = to_utc(dt.datetime.combine(day, clock), tz)
        if candidate > now and (rule is None or recurrence.matches(rule, day)):
            return candidate
        day += dt.timedelta(days=1)
    return candidate


async def cancel_by_ref(session: AsyncSession, ref: str) -> None:
    await session.execute(
        update(Reminder)
        .where(Reminder.ref == ref, Reminder.status == REM_SCHEDULED)
        .values(status=REM_CANCELLED)
    )


async def cancel_by_prefix(session: AsyncSession, prefix: str) -> None:
    """Отменяет все запланированные напоминания, чей ключ начинается с prefix."""
    await session.execute(
        update(Reminder)
        .where(Reminder.ref.like(f"{prefix}%"), Reminder.status == REM_SCHEDULED)
        .values(status=REM_CANCELLED)
        .execution_options(synchronize_session=False)
    )


async def scheduled_for(session: AsyncSession, user_id: int) -> list[Reminder]:
    result = await session.scalars(
        select(Reminder)
        .where(Reminder.user_id == user_id, Reminder.status == REM_SCHEDULED)
        .order_by(Reminder.fire_at)
    )
    return list(result)


async def cancel(session: AsyncSession, user: User, reminder_id: int) -> Reminder:
    reminder = await session.get(Reminder, reminder_id)
    if reminder is None or reminder.status != REM_SCHEDULED or user.id not in (
        reminder.user_id,
        reminder.created_by,
    ):
        raise UserError("Напоминание не найдено.")
    reminder.status = REM_CANCELLED
    return reminder


async def send_due(session: AsyncSession, deps: Deps) -> int:
    """Отправляет наступившие напоминания. Возвращает число отправленных."""
    now = deps.now()
    due = await session.scalars(
        select(Reminder)
        .where(Reminder.status == REM_SCHEDULED, Reminder.fire_at <= now)
        .order_by(Reminder.fire_at)
    )
    sent = 0
    for reminder in list(due):
        user = await session.get(User, reminder.user_id)
        tz = get_tz(user.timezone if user else None, deps.settings.default_timezone)
        late = now - reminder.fire_at
        if user is not None and late <= DROP_AFTER:
            text = reminder.text
            if late > LATE_NOTE_AFTER:
                text += f"\n(с опозданием: было запланировано на {fmt_time(reminder.fire_at, tz)})"
            await deps.notifier.send(session, user, text, kind=reminder.kind)
            sent += 1
            delivered = True
        else:
            delivered = False

        if reminder.rule and reminder.time_of_day:
            reminder.fire_at = next_time(reminder.time_of_day, tz, now, reminder.rule)
        else:
            reminder.status = REM_SENT if delivered else REM_MISSED
            reminder.sent_at = now if delivered else None
        await session.commit()  # по одному: отправленное не повторится, база не занята на всю пачку
    return sent


def describe(reminder: Reminder, tz) -> str:
    when = to_local(reminder.fire_at, tz).strftime("%d.%m %H:%M")
    repeat = f", {recurrence.describe(reminder.rule)}" if reminder.rule else ""
    return f"{when}{repeat} — {reminder.text}"
