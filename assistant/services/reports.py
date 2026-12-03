"""Отчёты для родителя: выполнение заданий и результаты контрольных вопросов."""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from assistant.db.models import (
    OCC_CONFIRMED,
    OCC_DONE,
    OCC_MISSED,
    HomeworkSession,
    Notification,
    PhotoTask,
    Task,
    TaskOccurrence,
    User,
)
from assistant.deps import Deps
from assistant.integrations.diary import DiaryError
from assistant.services import grades, homework, prep, stars, tasks
from assistant.services.users import UserError
from assistant.timeutil import get_tz, local_today, to_local


@dataclass
class ChildReport:
    child: User
    days: int
    done: list[TaskOccurrence]
    missed: list[TaskOccurrence]
    pending: list[TaskOccurrence]
    sessions: list[HomeworkSession]
    notifications: int


async def build(session: AsyncSession, deps: Deps, child: User, days: int = 7) -> ChildReport:
    now = deps.now()
    tz = get_tz(child.timezone, deps.settings.default_timezone)
    since = now - dt.timedelta(days=days)
    since_date = local_today(since, tz)

    base = select(TaskOccurrence).join(Task, Task.id == TaskOccurrence.task_id).where(Task.assignee_id == child.id)
    done = await session.scalars(
        base.where(TaskOccurrence.status.in_([OCC_DONE, OCC_CONFIRMED]), TaskOccurrence.done_at >= since).order_by(
            TaskOccurrence.done_at.desc()
        )
    )
    missed = await session.scalars(
        base.where(TaskOccurrence.status == OCC_MISSED, TaskOccurrence.due_date >= since_date).order_by(
            TaskOccurrence.due_date.desc()
        )
    )
    notifications = await session.scalar(
        select(func.count(Notification.id)).where(
            Notification.family_id == child.family_id,
            Notification.created_at >= since,
            or_(Notification.kind.like("task_%"), Notification.kind == "homework_report"),
        )
    )
    return ChildReport(
        child=child,
        days=days,
        done=list(done),
        missed=list(missed),
        pending=await tasks.list_active(session, deps, child),
        sessions=await homework.recent_sessions(session, child, since),
        notifications=notifications or 0,
    )


def _status(occurrence: TaskOccurrence) -> str:
    if occurrence.status == OCC_CONFIRMED:
        return "подтверждено"
    return "ждёт подтверждения"


def render(report: ChildReport, tz) -> str:  # noqa: ANN001
    lines = [f"📊 Отчёт: {report.child.name}, последние {report.days} дн."]

    lines.append(f"\n✅ Выполнено заданий: {len(report.done)}")
    for occurrence in report.done[:15]:
        when = to_local(occurrence.done_at, tz)
        comment = f" · 💬 {occurrence.parent_comment}" if occurrence.parent_comment else ""
        lines.append(f"  • {occurrence.task.description} — {when:%d.%m %H:%M}, {_status(occurrence)}{comment}")

    if report.missed:
        lines.append(f"\n⚠️ Пропущено: {len(report.missed)}")
        for occurrence in report.missed[:10]:
            lines.append(f"  • {occurrence.task.description} — {occurrence.due_date:%d.%m}")

    lines.append(f"\n🕓 Сейчас в работе: {len(report.pending)}")
    for occurrence in report.pending[:10]:
        lines.append(f"  • {occurrence.task.description}")

    lines.append(f"\n📘 Контрольные вопросы: {len(report.sessions)}")
    for hw in report.sessions[:10]:
        result = hw.evaluation or {}
        when = to_local(hw.finished_at, tz)
        mistakes = sum(1 for item in result.get("items", []) if item["score"] < 1)
        lines.append(
            f"  • {hw.topic} — {result.get('score', 0):g} из {result.get('max_score', 0)}, "
            f"оценка {result.get('mark', '—')}, ошибок: {mistakes} ({when:%d.%m %H:%M})"
        )
    lines.append(f"\n🔔 Уведомлений о заданиях и домашке за период: {report.notifications}")
    return "\n".join(lines)


def as_dict(report: ChildReport, tz) -> dict:  # noqa: ANN001
    """Данные отчёта для LLM."""
    return {
        "child": report.child.name,
        "days": report.days,
        "tasks_done": [
            {
                "description": o.task.description,
                "done_at": to_local(o.done_at, tz).strftime("%Y-%m-%dT%H:%M"),
                "confirmed": o.status == OCC_CONFIRMED,
                "comment": o.parent_comment,
            }
            for o in report.done[:20]
        ],
        "tasks_missed": [{"description": o.task.description, "date": o.due_date.isoformat()} for o in report.missed[:20]],
        "tasks_pending": [o.task.description for o in report.pending],
        "homework_sessions": [
            {
                "session_id": hw.id,
                "topic": hw.topic,
                "score": (hw.evaluation or {}).get("score"),
                "max_score": (hw.evaluation or {}).get("max_score"),
                "mark": (hw.evaluation or {}).get("mark"),
                "finished_at": to_local(hw.finished_at, tz).strftime("%Y-%m-%dT%H:%M"),
                "summary": (hw.evaluation or {}).get("summary"),
            }
            for hw in report.sessions[:10]
        ],
    }


# --------------------------------------------------------------------------- недельный отчёт родителю

_INSIGHT_SYSTEM = (
    "Ты помогаешь родителю школьника. По сводке за неделю напиши 2–3 коротких предложения: что получается хорошо "
    "и на что обратить внимание, с одним конкретным советом. Без приветствий, оценочных ярлыков и общих слов. "
    "Опирайся только на данные из сводки."
)


async def weekly_text(session: AsyncSession, deps: Deps, parent: User, child: User) -> str:
    """Итоги недели по ребёнку: задания, звёзды, контрольные вопросы, оценки, подготовка к контрольным."""
    tz = get_tz(parent.timezone, deps.settings.default_timezone)
    now = deps.now()
    today = local_today(now, tz)
    since = now - dt.timedelta(days=7)
    report = await build(session, deps, child, 7)

    lines = [f"🗓 Итоги недели — {child.name} ({today - dt.timedelta(days=6):%d.%m}–{today:%d.%m})", ""]
    task_line = f"✅ Задания: выполнено {len(report.done)}"
    if report.missed:
        task_line += f", пропущено {len(report.missed)}"
    if report.pending:
        task_line += f", в работе {len(report.pending)}"
    lines.append(task_line)
    lines += [f"   пропущено: {o.task.description} ({o.due_date:%d.%m})" for o in report.missed[:5]]

    earned = await stars.earned_since(session, child, since)
    lines.append(f"⭐ Звёзды: {earned:+d} за неделю, сейчас {await stars.balance(session, child)}")

    weak: list[str] = []
    if report.sessions:
        marks = [hw.evaluation["mark"] for hw in report.sessions if hw.evaluation]
        average = f"{sum(marks) / len(marks):.1f}".replace(".", ",")
        lines.append(f"📘 Контрольные вопросы: {len(report.sessions)}, средняя оценка {average}")
        weak = list(dict.fromkeys(hw.topic for hw in report.sessions if homework.mistakes(hw)))
        if weak:
            lines.append(f"   были ошибки в темах: {', '.join(weak[:5])}")
    else:
        lines.append("📘 Контрольные вопросы: не проходил(а)")

    photos = await session.scalar(
        select(func.count(PhotoTask.id)).where(PhotoTask.user_id == child.id, PhotoTask.created_at >= since)
    )
    if photos:
        lines.append(f"📷 Разобрано задач по фото: {photos}")

    try:
        entries = await grades.fetch(session, deps, child)
        week = [g for g in entries if g["date"] > (today - dt.timedelta(days=7)).isoformat()]
        summary = grades.summarize(entries, today)
        if week:
            row = ", ".join(f"{g['subject']} {g['value']}" for g in sorted(week, key=lambda g: g["date"])[:10])
            average = f"{summary.average:.1f}".replace(".", ",")
            lines.append(f"📊 Оценки за неделю: {row}")
            lines.append(f"   средний балл за месяц {average} — {grades.TREND_TEXT[summary.trend]}")
        else:
            lines.append("📊 Оценки за неделю: новых нет")
    except (DiaryError, UserError):
        pass  # дневник недоступен или класс не указан — отчёт всё равно полезен

    for item in [await prep.progress(session, deps, p, child) for p in await prep.active(session, deps, child)]:
        lines.append(f"📚 Готовится к контрольной: {prep.describe(item)}")

    if deps.llm is not None:
        await session.commit()  # перед долгим запросом к модели не держим блокировку базы
        try:
            reply = await deps.llm.chat(
                [{"role": "system", "content": _INSIGHT_SYSTEM}, {"role": "user", "content": "\n".join(lines)}], aux=True
            )
            if (reply.content or "").strip():
                lines += ["", f"💡 {reply.content.strip()}"]
        except Exception:  # noqa: BLE001 - без вывода модели отчёт остаётся полным
            pass
    return "\n".join(lines)
