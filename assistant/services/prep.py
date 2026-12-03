"""Подготовка к контрольной: план до даты, ежедневные напоминания и занятия с упором на прошлые ошибки."""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from assistant.db.models import HW_EVALUATED, PREP_ACTIVE, PREP_CANCELLED, PREP_DONE, HomeworkSession, TestPrep, User
from assistant.deps import Deps
from assistant.services import homework, reminders, users
from assistant.services.users import UserError
from assistant.timeutil import fmt_date, get_tz, local_today, parse_time, to_utc

DEFAULT_TIME = "17:00"
GOOD_LUCK_TIME = dt.time(7, 15)
MAX_DAYS_AHEAD = 60
FINAL_QUESTIONS = 5


@dataclass
class Progress:
    prep: TestPrep
    sessions: int
    last_mark: int | None
    days_left: int


def _tz(user: User, deps: Deps):
    return get_tz(user.timezone, deps.settings.default_timezone)


def _days_word(days: int) -> str:
    if days % 10 == 1 and days % 100 != 11:
        return f"{days} день"
    if days % 10 in (2, 3, 4) and days % 100 not in (12, 13, 14):
        return f"{days} дня"
    return f"{days} дней"


async def create(
    session: AsyncSession,
    deps: Deps,
    creator: User,
    child: User,
    topic: str,
    test_date: dt.date,
    subject: str | None = None,
    practice_time: str | None = None,
) -> tuple[TestPrep, list[dt.date]]:
    """Создаёт подготовку и напоминания на каждый день до контрольной. Возвращает (подготовка, дни занятий)."""
    tz = _tz(child, deps)
    now = deps.now()
    today = local_today(now, tz)
    if test_date <= today:
        raise UserError("Контрольная должна быть не раньше завтрашнего дня — иначе готовиться уже некогда.")
    if (test_date - today).days > MAX_DAYS_AHEAD:
        raise UserError("Слишком далёкая дата. Подготовку можно запланировать не больше чем на два месяца вперёд.")
    clock = parse_time(practice_time or DEFAULT_TIME)

    prep = TestPrep(
        family_id=child.family_id,
        child_id=child.id,
        topic=topic.strip()[:256],
        subject=subject,
        test_date=test_date,
        practice_time=clock.strftime("%H:%M"),
        created_at=now,
    )
    session.add(prep)
    await session.flush()

    days = []
    day = today
    while day < test_date:
        fire_at = to_utc(dt.datetime.combine(day, clock), tz)
        if fire_at > now:
            left = (test_date - day).days
            await reminders.create(
                session,
                user_id=child.id,
                text=f"📚 Подготовка к контрольной «{prep.topic}»: до неё {_days_word(left)}. "
                "Напиши «готовимся к контрольной» — задам вопросы.",
                fire_at=fire_at,
                kind="prep",
                ref=f"prep:{prep.id}:{day.isoformat()}",
                created_by=creator.id,
            )
            days.append(day)
        day += dt.timedelta(days=1)
    await reminders.create(
        session,
        user_id=child.id,
        text=f"🍀 Сегодня контрольная: «{prep.topic}». Ты готовился — всё получится. Удачи!",
        fire_at=to_utc(dt.datetime.combine(test_date, GOOD_LUCK_TIME), tz),
        kind="prep",
        ref=f"prep:{prep.id}:test",
        created_by=creator.id,
    )

    when = fmt_date(test_date)
    if creator.id == child.id:
        for parent in await users.parents_of(session, child):
            await deps.notifier.send(
                session, parent, f"📚 {child.name} готовится к контрольной «{prep.topic}» ({when}). Буду напоминать каждый день в {prep.practice_time}.", kind="prep"
            )
    else:
        await deps.notifier.send(
            session,
            child,
            f"📚 {creator.name} попросил(а) подготовиться к контрольной «{prep.topic}» ({when}). "
            f"Буду напоминать каждый день в {prep.practice_time}. Начать можно сейчас: напиши «готовимся к контрольной».",
            kind="prep",
        )
    return prep, days


async def get(session: AsyncSession, user: User, prep_id: int) -> TestPrep:
    prep = await session.get(TestPrep, prep_id)
    if prep is None or prep.family_id != user.family_id or (user.is_child and prep.child_id != user.id):
        raise UserError("Подготовка к контрольной не найдена.")
    return prep


async def active(session: AsyncSession, deps: Deps, child: User) -> list[TestPrep]:
    today = local_today(deps.now(), _tz(child, deps))
    result = await session.scalars(
        select(TestPrep)
        .where(TestPrep.child_id == child.id, TestPrep.status == PREP_ACTIVE, TestPrep.test_date >= today)
        .order_by(TestPrep.test_date, TestPrep.id)
    )
    return list(result)


async def sessions_of(session: AsyncSession, prep: TestPrep) -> list[HomeworkSession]:
    result = await session.scalars(
        select(HomeworkSession)
        .where(HomeworkSession.prep_id == prep.id, HomeworkSession.status == HW_EVALUATED)
        .order_by(HomeworkSession.id)
    )
    return list(result)


async def progress(session: AsyncSession, deps: Deps, prep: TestPrep, child: User) -> Progress:
    done = await sessions_of(session, prep)
    today = local_today(deps.now(), _tz(child, deps))
    last_mark = (done[-1].evaluation or {}).get("mark") if done else None
    return Progress(prep=prep, sessions=len(done), last_mark=last_mark, days_left=(prep.test_date - today).days)


async def practice(session: AsyncSession, deps: Deps, child: User, prep_id: int, count: int | None = None) -> HomeworkSession:
    """Занятие по подготовке: новые вопросы по теме, в первую очередь по прошлым ошибкам."""
    prep = await get(session, child, prep_id)
    if prep.status != PREP_ACTIVE:
        raise UserError("Эта подготовка уже завершена.")
    today = local_today(deps.now(), _tz(child, deps))
    done = await sessions_of(session, prep)
    weak = [question for hw in done[-3:] for question in homework.mistakes(hw)]
    if count is None:
        count = FINAL_QUESTIONS if (prep.test_date - today).days <= 1 else 3
    hw = HomeworkSession(
        family_id=child.family_id,
        child_id=child.id,
        topic=prep.topic,
        subject=prep.subject,
        grade=child.grade,
        prep_id=prep.id,
        created_at=deps.now(),
    )
    session.add(hw)
    await session.flush()
    return await homework.fill_questions(session, deps, hw, count, focus=weak)


async def cancel(session: AsyncSession, deps: Deps, user: User, prep_id: int) -> TestPrep:
    prep = await get(session, user, prep_id)
    if prep.status != PREP_ACTIVE:
        raise UserError("Эта подготовка уже завершена.")
    prep.status = PREP_CANCELLED
    await reminders.cancel_by_prefix(session, f"prep:{prep.id}:")
    return prep


async def close_finished(session: AsyncSession, deps: Deps) -> None:
    """Плановая работа: подготовки, чья контрольная уже прошла, закрываются."""
    yesterday = deps.now().date() - dt.timedelta(days=1)
    await session.execute(
        update(TestPrep)
        .where(TestPrep.status == PREP_ACTIVE, TestPrep.test_date < yesterday)
        .values(status=PREP_DONE)
        .execution_options(synchronize_session=False)
    )


def describe(item: Progress) -> str:
    prep = item.prep
    left = "сегодня" if item.days_left == 0 else "завтра" if item.days_left == 1 else f"через {_days_word(item.days_left)}"
    line = f"«{prep.topic}» — {fmt_date(prep.test_date)} ({left}); занятий: {item.sessions}"
    if item.last_mark:
        line += f", последняя оценка {item.last_mark}"
    return line
