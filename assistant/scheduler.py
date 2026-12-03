"""Планировщик: напоминания, утренние сводки, экземпляры регулярных заданий, напоминания о событиях.

Всё состояние лежит в базе, поэтому после перезапуска бот продолжает с того же места:
пропущенные за простой напоминания уходят с пометкой об опоздании.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from assistant.db.models import User
from assistant.deps import Deps
from assistant.services import calendar, checkins, grades, prep, reminders, reports, tasks, users, views
from assistant.timeutil import get_tz, parse_time, to_local

log = logging.getLogger(__name__)

SLOW_JOBS_EVERY = dt.timedelta(minutes=5)
DIGEST_MAX_DELAY = dt.timedelta(hours=3)
EVENING_MAX_DELAY = dt.timedelta(hours=2)
GRADES_EVERY = dt.timedelta(seconds=55)
SUNDAY = 6


async def send_digests(session: AsyncSession, deps: Deps) -> int:
    """Утренняя сводка каждому, у кого она включена и чьё время уже наступило."""
    now = deps.now()
    sent = 0
    recipients = await session.scalars(select(User).where(User.digest_time.is_not(None)))
    for user in list(recipients):
        local = to_local(now, get_tz(user.timezone, deps.settings.default_timezone)).replace(tzinfo=None)
        if user.last_digest_date == local.date():
            continue
        planned = dt.datetime.combine(local.date(), parse_time(user.digest_time))
        if local < planned:
            continue
        if local - planned > DIGEST_MAX_DELAY:
            user.last_digest_date = local.date()  # бот был выключен всё утро — днём сводка уже не нужна
            await session.commit()
            continue
        # Сначала составляем текст (погода, календарь — внешние запросы), потом коротко записываем и отправляем.
        text = await views.morning_digest(session, deps, user)
        user.last_digest_date = local.date()
        await deps.notifier.send(session, user, text, kind="digest")
        await session.commit()
        sent += 1
    return sent


async def send_evening(session: AsyncSession, deps: Deps) -> int:
    """Вечерний сбор «что взять завтра» — каждому, у кого он включён. Если завтра ничего нет, не пишем."""
    now = deps.now()
    sent = 0
    recipients = await session.scalars(select(User).where(User.evening_time.is_not(None)))
    for user in list(recipients):
        local = to_local(now, get_tz(user.timezone, deps.settings.default_timezone)).replace(tzinfo=None)
        if user.last_evening_date == local.date():
            continue
        planned = dt.datetime.combine(local.date(), parse_time(user.evening_time))
        if local < planned:
            continue
        if local - planned > EVENING_MAX_DELAY:
            user.last_evening_date = local.date()  # бот был выключен весь вечер — ночью будить незачем
            await session.commit()
            continue
        kids = [user] if user.is_child else await users.children(session, user.family_id)
        texts = [await views.tomorrow_text(session, deps, kid, viewer=user) for kid in kids]
        user.last_evening_date = local.date()
        for text in texts:
            if text:
                await deps.notifier.send(session, user, text, kind="evening")
                sent += 1
        await session.commit()
    return sent


async def send_weekly_reports(session: AsyncSession, deps: Deps) -> int:
    """Воскресный отчёт родителю по каждому ребёнку."""
    now = deps.now()
    sent = 0
    parents = await session.scalars(select(User).where(User.weekly_time.is_not(None)))
    for parent in list(parents):
        local = to_local(now, get_tz(parent.timezone, deps.settings.default_timezone)).replace(tzinfo=None)
        if local.weekday() != SUNDAY or parent.last_weekly_date == local.date():
            continue
        if local < dt.datetime.combine(local.date(), parse_time(parent.weekly_time)):
            continue
        kids = await users.children(session, parent.family_id)
        texts = [await reports.weekly_text(session, deps, parent, kid) for kid in kids]
        parent.last_weekly_date = local.date()
        for text in texts:
            await deps.notifier.send(session, parent, text, kind="weekly")
            sent += 1
        await session.commit()
    return sent


class Scheduler:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession], deps: Deps) -> None:
        self._factory = session_factory
        self._deps = deps
        self._slow_jobs_at: dt.datetime | None = None
        self._grades_at: dt.datetime | None = None

    async def _job(self, name: str, job) -> None:  # noqa: ANN001
        """Каждая работа — в своей транзакции: сбой одной не мешает остальным."""
        component = f"Плановая работа «{name}»"
        try:
            async with self._factory() as session:
                await job(session, self._deps)
                await session.commit()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            log.exception("Сбой плановой работы «%s»", name)
            await self._deps.monitor.failure(component, f"{type(exc).__name__}: {exc}")
        else:
            await self._deps.monitor.success(component)

    async def tick(self) -> None:
        now = self._deps.now()
        if self._slow_jobs_at is None or now - self._slow_jobs_at >= SLOW_JOBS_EVERY:
            self._slow_jobs_at = now
            await self._job("экземпляры заданий", tasks.materialize)
            await self._job("напоминания о событиях", calendar.sync_event_reminders)
            await self._job("завершение подготовок", prep.close_finished)
        if self._grades_at is None or now - self._grades_at >= GRADES_EVERY:
            self._grades_at = now
            await self._job("новые оценки", grades.notify_new)
        await self._job("дорога домой", checkins.watch)
        await self._job("напоминания", reminders.send_due)
        await self._job("утренние сводки", send_digests)
        await self._job("вечерний сбор", send_evening)
        await self._job("недельные отчёты", send_weekly_reports)

    async def run(self) -> None:
        log.info("Планировщик запущен, шаг %s с", self._deps.settings.scheduler_interval_seconds)
        while True:
            await self.tick()
            await asyncio.sleep(self._deps.settings.scheduler_interval_seconds)
