"""Задания от родителей, их экземпляры (occurrence) и уведомления о выполнении."""

from __future__ import annotations

import datetime as dt

from sqlalchemy import or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from assistant.db.models import (
    OCC_CONFIRMED,
    OCC_DONE,
    OCC_MISSED,
    OCC_PENDING,
    OCC_SKIPPED,
    TASK_ACTIVE,
    TASK_CANCELLED,
    TASK_DONE,
    TASK_ONE_TIME,
    TASK_RECURRING,
    Task,
    TaskOccurrence,
    User,
)
from assistant.deps import Deps
from assistant.services import recurrence, reminders, stars, textmatch
from assistant.services.users import UserError, parents_of
from assistant.timeutil import (
    day_bounds_utc,
    fmt_datetime,
    fmt_time,
    get_tz,
    local_today,
    parse_time,
    to_utc,
)


def _tz(user: User, deps: Deps):
    return get_tz(user.timezone, deps.settings.default_timezone)


def _stars(value: int | None) -> int:
    return max(0, min(100, int(value if value is not None else 1)))


def _reward_note(task: Task) -> str:
    return f" — за выполнение {stars.plural(task.stars)}" if task.stars != 1 else ""


def _require_parent(user: User) -> None:
    if not user.is_parent:
        raise UserError("Это действие доступно только родителю.")


async def create_task(
    session: AsyncSession,
    deps: Deps,
    creator: User,
    assignee: User,
    description: str,
    deadline: dt.datetime | None = None,
    remind: bool = True,
    stars: int = 1,
) -> TaskOccurrence:
    _require_parent(creator)
    now = deps.now()
    tz = _tz(assignee, deps)
    task = Task(
        family_id=creator.family_id,
        description=description.strip(),
        assignee=assignee,
        creator=creator,
        deadline=deadline,
        type=TASK_ONE_TIME,
        remind=remind,
        stars=_stars(stars),
    )
    session.add(task)
    occurrence = TaskOccurrence(
        task=task,
        due_at=deadline,
        due_date=local_today(deadline, tz) if deadline else None,
    )
    session.add(occurrence)
    await session.flush()

    if deadline and remind:
        fire_at = deadline - dt.timedelta(minutes=deps.settings.task_reminder_minutes)
        if fire_at > now:
            await reminders.create(
                session,
                user_id=assignee.id,
                text=f"⏰ Напоминание: «{task.description}» — нужно успеть до {fmt_time(deadline, tz)}",
                fire_at=fire_at,
                kind="task",
                ref=f"occ:{occurrence.id}",
                created_by=creator.id,
            )

    due = f" (срок: {fmt_datetime(deadline, tz, local_today(now, tz))})" if deadline else ""
    await deps.notifier.send(
        session,
        assignee,
        f"📝 Новое задание от {creator.name}: {task.description}{due}{_reward_note(task)}",
        kind="task_new",
    )
    return occurrence


async def create_recurring_task(
    session: AsyncSession,
    deps: Deps,
    creator: User,
    assignee: User,
    description: str,
    rule: str,
    time_of_day: str | None = None,
    start_date: dt.date | None = None,
    remind: bool = True,
    stars: int = 1,
) -> Task:
    _require_parent(creator)
    if time_of_day:
        time_of_day = parse_time(time_of_day).strftime("%H:%M")
    today = local_today(deps.now(), _tz(assignee, deps))
    task = Task(
        family_id=creator.family_id,
        description=description.strip(),
        assignee=assignee,
        creator=creator,
        type=TASK_RECURRING,
        recurrence_rule=rule,
        time_of_day=time_of_day,
        start_date=start_date or today,
        remind=remind,
        stars=_stars(stars),
    )
    session.add(task)
    await session.flush()
    await ensure_occurrences(session, deps, task, today, today + dt.timedelta(days=1))
    await deps.notifier.send(
        session,
        assignee,
        f"🔁 Новое регулярное задание от {creator.name}: {task.description} "
        f"({recurrence.describe(rule, time_of_day)}){_reward_note(task)}",
        kind="task_new",
    )
    return task


async def ensure_occurrences(
    session: AsyncSession, deps: Deps, task: Task, first: dt.date, last: dt.date
) -> list[TaskOccurrence]:
    """Создаёт недостающие экземпляры повторяющегося задания на даты [first, last]."""
    if task.type != TASK_RECURRING or task.status != TASK_ACTIVE or not task.recurrence_rule:
        return []
    tz = _tz(task.assignee, deps)
    now = deps.now()
    existing = set(
        await session.scalars(
            select(TaskOccurrence.due_date).where(
                TaskOccurrence.task_id == task.id, TaskOccurrence.due_date.between(first, last)
            )
        )
    )
    created = []
    day = first
    while day <= last:
        fits = recurrence.matches(task.recurrence_rule, day) and (not task.start_date or day >= task.start_date)
        if fits and day not in existing:
            due_at = None
            if task.time_of_day:
                due_at = to_utc(dt.datetime.combine(day, parse_time(task.time_of_day)), tz)
            occurrence = TaskOccurrence(task=task, due_date=day, due_at=due_at)
            session.add(occurrence)
            await session.flush()
            created.append(occurrence)
            if task.remind and due_at and due_at > now:
                await reminders.create(
                    session,
                    user_id=task.assignee_id,
                    text=f"⏰ Пора: {task.description}",
                    fire_at=due_at,
                    kind="task",
                    ref=f"occ:{occurrence.id}",
                    created_by=task.creator_id,
                )
        day += dt.timedelta(days=1)
    return created


async def materialize(session: AsyncSession, deps: Deps, days_ahead: int = 1) -> None:
    """Плановая работа: экземпляры на ближайшие дни и отметка пропущенных."""
    now = deps.now()
    recurring = await session.scalars(
        select(Task).where(Task.type == TASK_RECURRING, Task.status == TASK_ACTIVE)
    )
    for task in list(recurring):
        today = local_today(now, _tz(task.assignee, deps))
        await ensure_occurrences(session, deps, task, today, today + dt.timedelta(days=days_ahead))
        await session.execute(
            update(TaskOccurrence)
            .where(
                TaskOccurrence.task_id == task.id,
                TaskOccurrence.status == OCC_PENDING,
                TaskOccurrence.due_date < today,
            )
            .values(status=OCC_MISSED)
        )


async def list_active(session: AsyncSession, deps: Deps, assignee: User) -> list[TaskOccurrence]:
    """Невыполненные задания ребёнка: разовые и сегодняшние экземпляры регулярных."""
    today = local_today(deps.now(), _tz(assignee, deps))
    recurring = await session.scalars(
        select(Task).where(
            Task.assignee_id == assignee.id, Task.type == TASK_RECURRING, Task.status == TASK_ACTIVE
        )
    )
    for task in list(recurring):
        await ensure_occurrences(session, deps, task, today, today)

    result = await session.scalars(
        select(TaskOccurrence)
        .join(Task, Task.id == TaskOccurrence.task_id)
        .where(
            Task.assignee_id == assignee.id,
            Task.status == TASK_ACTIVE,
            TaskOccurrence.status == OCC_PENDING,
            or_(Task.type == TASK_ONE_TIME, TaskOccurrence.due_date == today),
        )
        .order_by(TaskOccurrence.due_at.is_(None), TaskOccurrence.due_at, TaskOccurrence.id)
    )
    return list(result)


async def list_done_today(session: AsyncSession, deps: Deps, assignee: User) -> list[TaskOccurrence]:
    start, end = day_bounds_utc(local_today(deps.now(), _tz(assignee, deps)), _tz(assignee, deps))
    result = await session.scalars(
        select(TaskOccurrence)
        .join(Task, Task.id == TaskOccurrence.task_id)
        .where(
            Task.assignee_id == assignee.id,
            TaskOccurrence.status.in_([OCC_DONE, OCC_CONFIRMED]),
            TaskOccurrence.done_at >= start,
            TaskOccurrence.done_at < end,
        )
        .order_by(TaskOccurrence.done_at)
    )
    return list(result)


async def find_by_text(session: AsyncSession, deps: Deps, child: User, text: str) -> list[TaskOccurrence]:
    """Ищет активное задание по словам ребёнка. Несколько результатов — нужно уточнение."""
    active = await list_active(session, deps, child)
    ids = textmatch.best_matches(text, [(o.id, o.task.description) for o in active])
    return [o for o in active if o.id in ids]


async def _get_occurrence(session: AsyncSession, user: User, occurrence_id: int) -> TaskOccurrence:
    occurrence = await session.get(TaskOccurrence, occurrence_id)
    if occurrence is None or occurrence.task.family_id != user.family_id:
        raise UserError("Задание не найдено.")
    return occurrence


async def _get_task(session: AsyncSession, user: User, task_id: int) -> Task:
    task = await session.get(Task, task_id)
    if task is None or task.family_id != user.family_id:
        raise UserError("Задание не найдено.")
    return task


async def mark_done(session: AsyncSession, deps: Deps, child: User, occurrence_id: int) -> TaskOccurrence:
    occurrence = await _get_occurrence(session, child, occurrence_id)
    task = occurrence.task
    if task.assignee_id != child.id:
        raise UserError("Отметить выполнение может только тот, кому поручено задание.")
    if occurrence.status in (OCC_DONE, OCC_CONFIRMED):
        raise UserError(f"Задание «{task.description}» уже отмечено выполненным.")
    if occurrence.status != OCC_PENDING or task.status == TASK_CANCELLED:
        raise UserError(f"Задание «{task.description}» уже неактуально.")

    occurrence.status = OCC_DONE
    occurrence.done_at = deps.now()
    if task.type == TASK_ONE_TIME:
        task.status = TASK_DONE
    await reminders.cancel_by_ref(session, f"occ:{occurrence.id}")
    await stars.award_once(session, deps, child, task.stars, f"Задание: {task.description}", f"occ:{occurrence.id}")
    await notify_parent_task_done(session, deps, child, occurrence)
    return occurrence


async def notify_parent_task_done(
    session: AsyncSession, deps: Deps, child: User, occurrence: TaskOccurrence
) -> None:
    """Уведомление связанным родителям. Вызывается кодом, а не моделью, поэтому гарантировано."""
    for parent in await parents_of(session, child):
        when = fmt_time(occurrence.done_at, _tz(parent, deps))
        await deps.notifier.send(
            session,
            parent,
            f"✅ {child.name} отметил(а) выполнение: {occurrence.task.description}, {when}",
            kind="task_done",
            buttons=[
                [
                    ("👍 Подтвердить", f"occ_confirm:{occurrence.id}"),
                    ("💬 Комментарий", f"occ_comment:{occurrence.id}"),
                ],
                [("↩️ Вернуть на доработку", f"occ_reject:{occurrence.id}")],
            ],
        )


async def confirm_done(
    session: AsyncSession, deps: Deps, parent: User, occurrence_id: int, comment: str | None = None
) -> TaskOccurrence:
    _require_parent(parent)
    occurrence = await _get_occurrence(session, parent, occurrence_id)
    task = occurrence.task
    if occurrence.status not in (OCC_PENDING, OCC_DONE, OCC_CONFIRMED):
        raise UserError("Это задание пропущено или отменено.")
    now = deps.now()
    if occurrence.done_at is None:
        occurrence.done_at = now
        await reminders.cancel_by_ref(session, f"occ:{occurrence.id}")
    occurrence.status = OCC_CONFIRMED
    occurrence.confirmed_by = parent.id
    occurrence.confirmed_at = now
    if comment:
        occurrence.parent_comment = comment.strip()
    if task.type == TASK_ONE_TIME:
        task.status = TASK_DONE
    await stars.award_once(session, deps, task.assignee, task.stars, f"Задание: {task.description}", f"occ:{occurrence.id}")
    text = f"👍 {parent.name} подтвердил(а) выполнение: {task.description}"
    if comment:
        text += f"\n💬 {comment.strip()}"
    await deps.notifier.send(session, task.assignee, text, kind="task_confirmed")
    return occurrence


async def reject_done(
    session: AsyncSession, deps: Deps, parent: User, occurrence_id: int, comment: str | None = None
) -> TaskOccurrence:
    """Родитель не засчитывает выполнение: задание снова активно, звёзды за него снимаются."""
    _require_parent(parent)
    occurrence = await _get_occurrence(session, parent, occurrence_id)
    task = occurrence.task
    if occurrence.status not in (OCC_DONE, OCC_CONFIRMED):
        raise UserError("Вернуть можно только задание, отмеченное выполненным.")
    occurrence.status = OCC_PENDING
    occurrence.done_at = None
    occurrence.confirmed_by = None
    occurrence.confirmed_at = None
    if comment:
        occurrence.parent_comment = comment.strip()
    if task.type == TASK_ONE_TIME:
        task.status = TASK_ACTIVE
    taken = await stars.revoke(session, deps, task.assignee, f"Возврат: {task.description}", f"occ:{occurrence.id}")
    text = f"↩️ {parent.name} вернул(а) задание на доработку: {task.description}"
    if comment:
        text += f"\n💬 {comment.strip()}"
    if taken:
        text += f"\nЗвёзды за него пока сняты ({taken}); вернутся, когда доделаешь."
    await deps.notifier.send(session, task.assignee, text, kind="task_rejected")
    return occurrence


async def add_comment(
    session: AsyncSession, deps: Deps, parent: User, occurrence_id: int, comment: str
) -> TaskOccurrence:
    _require_parent(parent)
    occurrence = await _get_occurrence(session, parent, occurrence_id)
    occurrence.parent_comment = comment.strip()
    await deps.notifier.send(
        session,
        occurrence.task.assignee,
        f"💬 Комментарий от {parent.name} к заданию «{occurrence.task.description}»: {comment.strip()}",
        kind="task_comment",
    )
    return occurrence


async def skip_occurrence(session: AsyncSession, deps: Deps, parent: User, occurrence_id: int) -> TaskOccurrence:
    _require_parent(parent)
    occurrence = await _get_occurrence(session, parent, occurrence_id)
    if occurrence.status != OCC_PENDING:
        raise UserError("Пропустить можно только невыполненное задание.")
    occurrence.status = OCC_SKIPPED
    if occurrence.task.type == TASK_ONE_TIME:
        occurrence.task.status = TASK_CANCELLED
    await reminders.cancel_by_ref(session, f"occ:{occurrence.id}")
    await deps.notifier.send(
        session,
        occurrence.task.assignee,
        f"➖ {parent.name} разрешил(а) пропустить: {occurrence.task.description}",
        kind="task_skipped",
    )
    return occurrence


async def _drop_pending(session: AsyncSession, task: Task, from_date: dt.date | None) -> None:
    """Снимает невыполненные экземпляры (все или начиная с даты) вместе с напоминаниями."""
    query = select(TaskOccurrence).where(
        TaskOccurrence.task_id == task.id, TaskOccurrence.status == OCC_PENDING
    )
    if from_date is not None:
        query = query.where(TaskOccurrence.due_date >= from_date)
    for occurrence in list(await session.scalars(query)):
        await reminders.cancel_by_ref(session, f"occ:{occurrence.id}")
        if from_date is None:
            occurrence.status = OCC_SKIPPED
        else:
            await session.delete(occurrence)
    await session.flush()


async def cancel_task(session: AsyncSession, deps: Deps, parent: User, task_id: int) -> Task:
    """Отменяет разовое задание или всю серию повторяющегося."""
    _require_parent(parent)
    task = await _get_task(session, parent, task_id)
    if task.status != TASK_ACTIVE:
        raise UserError("Задание уже завершено или отменено.")
    task.status = TASK_CANCELLED
    await _drop_pending(session, task, None)
    await deps.notifier.send(
        session, task.assignee, f"🚫 {parent.name} отменил(а) задание: {task.description}", kind="task_cancelled"
    )
    return task


async def change_recurrence(
    session: AsyncSession,
    deps: Deps,
    parent: User,
    task_id: int,
    rule: str | None = None,
    time_of_day: str | None = None,
) -> Task:
    _require_parent(parent)
    task = await _get_task(session, parent, task_id)
    if task.type != TASK_RECURRING or task.status != TASK_ACTIVE:
        raise UserError("Изменить правило можно только у активного повторяющегося задания.")
    if rule:
        task.recurrence_rule = rule
    if time_of_day:
        task.time_of_day = parse_time(time_of_day).strftime("%H:%M")
    today = local_today(deps.now(), _tz(task.assignee, deps))
    await _drop_pending(session, task, today)
    await ensure_occurrences(session, deps, task, today, today + dt.timedelta(days=1))
    await deps.notifier.send(
        session,
        task.assignee,
        f"🔁 Задание «{task.description}» теперь "
        f"{recurrence.describe(task.recurrence_rule, task.time_of_day)}",
        kind="task_changed",
    )
    return task


async def recurring_tasks(session: AsyncSession, assignee: User) -> list[Task]:
    result = await session.scalars(
        select(Task).where(
            Task.assignee_id == assignee.id, Task.type == TASK_RECURRING, Task.status == TASK_ACTIVE
        )
    )
    return list(result)
