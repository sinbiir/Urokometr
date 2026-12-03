"""Оценки из электронного дневника: динамика для ребёнка и уведомления родителям о новых оценках."""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from assistant.db.models import ROLE_CHILD, User
from assistant.deps import Deps
from assistant.integrations.diary import DiaryError
from assistant.services.users import UserError, parents_of
from assistant.timeutil import get_tz, local_today, to_local

HALF_WINDOW = 14  # динамика: последние две недели против двух предыдущих
QUIET_FROM, QUIET_TO = 21, 8  # ночью уведомления об оценках не шлём
TREND_STEP = 0.15


@dataclass
class SubjectStats:
    subject: str
    values: list[int] = field(default_factory=list)  # в порядке дат
    recent: list[int] = field(default_factory=list)
    previous: list[int] = field(default_factory=list)

    @property
    def average(self) -> float:
        return sum(self.values) / len(self.values)

    @property
    def trend(self) -> str:
        return _trend(self.recent, self.previous)


@dataclass
class Summary:
    days: int
    subjects: list[SubjectStats]
    average: float | None
    trend: str
    latest: list[dict]
    count: int


def _mean(values: list[int]) -> float | None:
    return sum(values) / len(values) if values else None


def _trend(recent: list[int], previous: list[int]) -> str:
    """up / down / flat; пустая строка — данных для сравнения мало."""
    now, before = _mean(recent), _mean(previous)
    if now is None or before is None:
        return ""
    if now - before >= TREND_STEP:
        return "up"
    if before - now >= TREND_STEP:
        return "down"
    return "flat"


TREND_MARK = {"up": "↗", "down": "↘", "flat": "→", "": ""}
TREND_TEXT = {"up": "стало лучше", "down": "стало хуже", "flat": "без изменений", "": "мало данных для сравнения"}


async def ensure_student(session: AsyncSession, deps: Deps, child: User) -> int:
    """Номер ученика в дневнике; при первом обращении ребёнок записывается в свой класс."""
    if not child.grade:
        raise UserError("В профиле не указан класс. Его можно задать фразой «я учусь в 5А».")
    if child.diary_student_id is None:
        child.diary_student_id = await deps.diary.enroll(child.grade, child.name, f"bot:{child.id}")
        # Оценки, которые уже стоят в дневнике, новыми не считаем — о них не уведомляем.
        existing = await deps.diary.grades(child.diary_student_id)
        child.last_grade_id = max((g["id"] for g in existing), default=0)
    return child.diary_student_id


def reset_student(child: User) -> None:
    """После смены класса ученика нужно записать заново."""
    child.diary_student_id = None
    child.last_grade_id = None


async def fetch(
    session: AsyncSession, deps: Deps, child: User, days: int = 2 * HALF_WINDOW, subject: str | None = None
) -> list[dict]:
    student_id = await ensure_student(session, deps, child)
    today = local_today(deps.now(), get_tz(child.timezone, deps.settings.default_timezone))
    return await deps.diary.grades(student_id, today - dt.timedelta(days=days), today, subject)


def summarize(entries: list[dict], today: dt.date, days: int = 2 * HALF_WINDOW) -> Summary:
    border = (today - dt.timedelta(days=HALF_WINDOW)).isoformat()
    ordered = sorted(entries, key=lambda g: (g["date"], g["id"]))
    by_subject: dict[str, SubjectStats] = {}
    for grade in ordered:
        stats = by_subject.setdefault(grade["subject"], SubjectStats(grade["subject"]))
        stats.values.append(grade["value"])
        (stats.recent if grade["date"] > border else stats.previous).append(grade["value"])
    values = [g["value"] for g in ordered]
    recent = [g["value"] for g in ordered if g["date"] > border]
    previous = [g["value"] for g in ordered if g["date"] <= border]
    return Summary(
        days=days,
        subjects=sorted(by_subject.values(), key=lambda s: s.subject),
        average=_mean(values),
        trend=_trend(recent, previous),
        latest=list(reversed(ordered))[:5],
        count=len(values),
    )


def _num(value: float) -> str:
    return f"{value:.1f}".replace(".", ",")


def render(child: User, summary: Summary, for_child: bool) -> str:
    title = "📊 Твои оценки" if for_child else f"📊 Оценки — {child.name}"
    if not summary.count:
        return f"{title}\nЗа последние {summary.days} дн. оценок в дневнике нет."
    lines = [f"{title} за {summary.days} дн.", f"Средний балл: {_num(summary.average)} {TREND_MARK[summary.trend]}".rstrip()]
    if summary.trend:
        lines.append(f"За последние две недели {TREND_TEXT[summary.trend]} по сравнению с предыдущими двумя.")
    lines.append("")
    for stats in summary.subjects:
        marks = " ".join(str(v) for v in stats.values[-8:])
        lines.append(f"{stats.subject}: {marks} — ср. {_num(stats.average)} {TREND_MARK[stats.trend]}".rstrip())
    lines += ["", "Последние:"]
    for grade in summary.latest:
        day = dt.date.fromisoformat(grade["date"])
        lines.append(f"• {day:%d.%m} {grade['subject']} — {grade['value']} ({grade['kind']})")
    return "\n".join(lines)


def as_dict(child: User, summary: Summary) -> dict:
    """Данные об оценках для LLM."""
    return {
        "child": child.name,
        "period_days": summary.days,
        "average": round(summary.average, 2) if summary.average is not None else None,
        "trend": TREND_TEXT[summary.trend],
        "subjects": [
            {
                "subject": s.subject,
                "grades": s.values,
                "average": round(s.average, 2),
                "trend": TREND_TEXT[s.trend],
            }
            for s in summary.subjects
        ],
        "latest": [
            {"date": g["date"], "subject": g["subject"], "grade": g["value"], "for": g["kind"], "comment": g.get("comment")}
            for g in summary.latest
        ],
    }


async def notify_new(session: AsyncSession, deps: Deps) -> int:
    """Плановая работа: сообщает родителям об оценках, появившихся в дневнике. Возвращает число уведомлений."""
    now = deps.now()
    sent = 0
    children = await session.scalars(select(User).where(User.role == ROLE_CHILD, User.grade.is_not(None)))
    for child in list(children):
        hour = to_local(now, get_tz(child.timezone, deps.settings.default_timezone)).hour
        if hour >= QUIET_FROM or hour < QUIET_TO:
            continue
        try:
            student_id = await ensure_student(session, deps, child)
            fresh = await deps.diary.grades(student_id, since_id=child.last_grade_id or 0)
        except (DiaryError, UserError):
            continue  # дневник недоступен или класса нет в дневнике — попробуем в следующий раз
        if not fresh:
            continue
        child.last_grade_id = max(g["id"] for g in fresh)
        if len(fresh) == 1:
            grade = fresh[0]
            note = f" — {grade['comment']}" if grade.get("comment") else ""
            text = f"📊 {child.name} — новая оценка: {grade['subject']} — {grade['value']} ({grade['kind']}){note}"
        else:
            rows = [f"• {g['subject']} — {g['value']} ({g['kind']})" for g in fresh[:8]]
            text = f"📊 {child.name} — новые оценки:\n" + "\n".join(rows)
        for parent in await parents_of(session, child):
            await deps.notifier.send(session, parent, text, kind="grade")
            sent += 1
        await session.commit()
    return sent
