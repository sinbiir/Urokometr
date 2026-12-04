"""Готовые тексты для команд и утренней сводки — без участия LLM, чтобы работали быстро и при любой погоде у модели."""

from __future__ import annotations

import datetime as dt
import re

from sqlalchemy.ext.asyncio import AsyncSession

from assistant.db.models import TASK_RECURRING, TaskOccurrence, User
from assistant.deps import Deps
from assistant.integrations import weather
from assistant.integrations.diary import DiaryError
from assistant.services import (
    calendar,
    checkins,
    grades,
    homework,
    recurrence,
    reminders,
    reports,
    shopping,
    stars,
    tasks,
    users,
)
from assistant.services.notifier import Buttons
from assistant.services.users import UserError
from assistant.timeutil import fmt_date, fmt_time, get_tz, local_today, to_local, to_utc

NO_CITY = "Город не указан. Родитель может задать его командой /city Москва."


def _tz(user: User, deps: Deps):
    return get_tz(user.timezone, deps.settings.default_timezone)


async def _weather_line(deps: Deps, user: User, day: dt.date) -> str | None:
    if not user.city or user.latitude is None:
        return None
    try:
        forecast = await deps.weather.forecast(user.latitude, user.longitude, day)
    except weather.WeatherError as exc:
        return f"🌤 Погода: {exc}"
    return weather.summary(user.city, forecast)


async def _show_child(session: AsyncSession, user: User) -> bool:
    return user.is_parent and len(await users.children(session, user.family_id)) > 1


def task_line(occurrence: TaskOccurrence, tz, now: dt.datetime) -> str:  # noqa: ANN001
    task = occurrence.task
    line = task.description
    if task.type == TASK_RECURRING:
        line += f" ({recurrence.describe(task.recurrence_rule, task.time_of_day)})"
    elif occurrence.due_at:
        due = to_local(occurrence.due_at, tz)
        days = (due.date() - local_today(now, tz)).days
        day = {0: "", 1: "завтра, "}.get(days, f"{due:%d.%m} ")
        line += f" — до {day}{due:%H:%M}"
        if occurrence.due_at < now:
            line += " ⚠️ срок прошёл"
    return line


async def today_text(session: AsyncSession, deps: Deps, user: User) -> str:
    tz = _tz(user, deps)
    today = local_today(deps.now(), tz)
    listing = await calendar.events_for_day(session, deps, user, today)
    lines = [f"📅 Сегодня, {fmt_date(today)}"]
    lines.append(calendar.format_events(listing.events, tz, await _show_child(session, user)) or "Событий нет.")
    lines += [f"⚠️ {warning}" for warning in listing.warnings]
    forecast = await _weather_line(deps, user, today)
    lines += ["", forecast or f"🌤 {NO_CITY}"]
    if user.is_child:
        active = await tasks.list_active(session, deps, user)
        if active:
            lines += ["", "📝 Задания:"] + [f"• {task_line(o, tz, deps.now())}" for o in active]
    return "\n".join(lines)


async def week_text(session: AsyncSession, deps: Deps, user: User) -> str:
    tz = _tz(user, deps)
    today = local_today(deps.now(), tz)
    listing = await calendar.events_for_day(session, deps, user, today, days=7)
    text = calendar.format_days(listing.events, tz, today, 7, await _show_child(session, user))
    if listing.warnings:
        text += "\n\n" + "\n".join(f"⚠️ {w}" for w in listing.warnings)
    return text


async def weather_text(deps: Deps, user: User) -> str:
    if not user.city or user.latitude is None:
        return f"🌤 {NO_CITY}"
    today = local_today(deps.now(), _tz(user, deps))
    parts = []
    for title, day in (("Сегодня", today), ("Завтра", today + dt.timedelta(days=1))):
        parts.append(f"{title}, {fmt_date(day)}\n{await _weather_line(deps, user, day)}")
    return "\n\n".join(parts)


async def tasks_text(session: AsyncSession, deps: Deps, user: User) -> tuple[str, Buttons | None]:
    """Список заданий. Ребёнку — с кнопками «выполнено»."""
    now = deps.now()
    if user.is_child:
        tz = _tz(user, deps)
        active = await tasks.list_active(session, deps, user)
        done = await tasks.list_done_today(session, deps, user)
        lines = ["📝 Твои задания:"] if active else ["Активных заданий нет 🎉"]
        lines += [f"{i}. {task_line(o, tz, now)}" for i, o in enumerate(active, start=1)]
        if done:
            lines += ["", "Сегодня выполнено:"] + [f"✅ {o.task.description}" for o in done]
        buttons = [[(f"✅ {o.task.description[:40]}", f"done:{o.id}")] for o in active]
        return "\n".join(lines), buttons or None

    kids = await users.children(session, user.family_id)
    if not kids:
        return "В семье пока нет детей. Пригласите ребёнка командой /invite.", None
    tz = _tz(user, deps)
    blocks = []
    for kid in kids:
        active = await tasks.list_active(session, deps, kid)
        done = await tasks.list_done_today(session, deps, kid)
        lines = [f"📝 {kid.name}:"]
        lines += [f"• {task_line(o, tz, now)}" for o in active] or ["• активных заданий нет"]
        for occurrence in done:
            state = "подтверждено" if occurrence.confirmed_at else "ждёт подтверждения"
            lines.append(f"✅ {occurrence.task.description} — в {fmt_time(occurrence.done_at, tz)}, {state}")
        blocks.append("\n".join(lines))
    hint = "\n\nНовое задание можно дать обычной фразой: «Поручи Пете помыть посуду до 19:00»."
    return "\n\n".join(blocks) + hint, None


async def shopping_text(session: AsyncSession, user: User) -> tuple[str, Buttons | None]:
    items = await shopping.list_items(session, user)
    if not items:
        return "🛒 Список покупок пуст. Добавить: /shopping молоко, хлеб", None
    text = "🛒 Список покупок:\n" + "\n".join(f"• {item.title}" for item in items)
    buttons = [[(f"✅ {item.title[:40]}", f"buy:{item.id}")] for item in items]
    return text + "\n\nНажми на пункт, когда он куплен.", buttons


def _homework_item(subject: str, text: str) -> str:
    """Одно домашнее задание: если в тексте несколько пунктов («1) … 2) …»), каждый идёт с новой строки."""
    text = re.sub(r"\s+(?=\d{1,2}[.)]\s)", "\n", text.strip())
    first, *rest = text.split("\n")
    return "\n".join([f"• {subject}: {first}"] + [f"   {line}" for line in rest])


async def homework_text(session: AsyncSession, deps: Deps, user: User) -> str:
    kids = [user] if user.is_child else await users.children(session, user.family_id)
    if not kids:
        return "В семье пока нет детей. Пригласите ребёнка командой /invite."
    blocks = []
    for kid in kids:
        title = f"📚 Домашние задания — {kid.name}" + (f" ({kid.grade})" if kid.grade else "")
        if not kid.grade:
            blocks.append(f"{title}\nНе указан класс. Напиши боту: «я учусь в 5А».")
            continue
        try:
            entries = await homework.upcoming_from_diary(deps, kid)
        except DiaryError as exc:
            blocks.append(f"{title}\n{exc}")
            continue
        if not entries:
            blocks.append(f"{title}\nНа ближайшие дни ничего не задано.")
            continue
        days = []
        for due in sorted({e["due_date"] for e in entries}):
            items = [_homework_item(e["subject"], e["text"]) for e in entries if e["due_date"] == due]
            days.append(f"К {fmt_date(dt.date.fromisoformat(due))}:\n" + "\n\n".join(items))
        blocks.append(title + "\n\n" + "\n\n".join(days))
    if user.is_child:
        blocks.append("Если тема непонятна — напиши, например: «объясни обыкновенные дроби». Объясню и задам контрольные вопросы.")
    return "\n\n".join(blocks)


async def reports_text(session: AsyncSession, deps: Deps, user: User, days: int = 7) -> str:
    kids = await users.children(session, user.family_id)
    if not kids:
        return "В семье пока нет детей. Пригласите ребёнка командой /invite."
    tz = _tz(user, deps)
    return "\n\n".join([reports.render(await reports.build(session, deps, kid, days), tz) for kid in kids])


async def reminders_text(session: AsyncSession, deps: Deps, user: User) -> tuple[str, Buttons | None]:
    items = await reminders.scheduled_for(session, user.id)
    if not items:
        return "Запланированных напоминаний нет. Попроси, например: «поставь будильник на 7:00».", None
    tz = _tz(user, deps)
    lines = ["⏰ Запланировано:"] + [f"{i}. {reminders.describe(r, tz)}" for i, r in enumerate(items, start=1)]
    buttons = [[(f"Отменить {i}", f"rem_cancel:{r.id}")] for i, r in enumerate(items, start=1)]
    return "\n".join(lines), buttons


async def morning_digest(session: AsyncSession, deps: Deps, user: User) -> str:
    return f"☀️ Доброе утро, {user.name}!\n\n" + await today_text(session, deps, user)


# --------------------------------------------------------------------------- что взять завтра

# Что положить в портфель, если завтра есть такой урок.
GEAR = [
    ("физкульт", "спортивную форму и кроссовки"),
    ("изо", "альбом, краски и кисти"),
    ("технолог", "материалы для урока технологии"),
    ("геометр", "линейку, циркуль и транспортир"),
    ("географ", "атлас и контурные карты"),
    ("музык", "тетрадь по музыке"),
]


# Предметы, на которые учебники и тетради обычно не носят.
NO_BOOKS = ("физкульт", "изо", "технолог", "музык")


def gear_for(subjects: list[str]) -> list[str]:
    found = []
    for subject in subjects:
        for key, items in GEAR:
            if key in subject.lower() and items not in [g for g, _ in found]:
                found.append((items, subject))
    return [f"{items} — {subject.lower()}" for items, subject in found]


async def tomorrow_text(session: AsyncSession, deps: Deps, child: User, viewer: User | None = None) -> str | None:
    """Вечерний сбор: уроки и события на завтра, что взять, несделанная домашка, погода.

    Возвращает None, если завтра нет ни уроков, ни событий, — писать не о чем.
    """
    viewer = viewer or child
    tz = _tz(child, deps)
    day = local_today(deps.now(), tz) + dt.timedelta(days=1)
    lessons: list[dict] = []
    notes: list[str] = []
    if child.grade:
        try:
            lessons = await deps.diary.schedule(child.grade, day, day)
        except DiaryError as exc:
            notes.append(f"⚠️ Уроки из дневника не загрузились: {exc}")
    start = to_utc(dt.datetime.combine(day, dt.time.min), tz)
    listing = await calendar.get_events(session, deps, child, start, start + dt.timedelta(days=1), with_lessons=False)
    events = listing.events
    if not lessons and not events:
        return None

    title = f"🎒 Завтра, {fmt_date(day)}" + (f" — {child.name}" if viewer.id != child.id else "")
    lines = [title]
    if lessons:
        lines.append(f"Уроки с {lessons[0]['start']} до {lessons[-1]['end']}:")
        lines += [f"{lesson['number']}. {lesson['subject']}" for lesson in lessons]
        subjects = list(dict.fromkeys(lesson["subject"] for lesson in lessons))
        books = [subject for subject in subjects if not any(key in subject.lower() for key in NO_BOOKS)]
        lines += ["", "Что взять:"]
        if books:
            lines.append(f"• учебники и тетради: {', '.join(books)}")
        lines += [f"• {item}" for item in gear_for(subjects)]
    else:
        lines.append("Уроков нет.")
    if events:
        lines += ["", "События:", calendar.format_events(events, tz)]

    if child.grade and lessons:
        try:
            homework_due = await deps.diary.homework(child.grade, day, day)
        except DiaryError:
            homework_due = []
        if homework_due:
            lines += ["", "Домашка к завтра:"] + [f"• {e['subject']}: {e['text']}" for e in homework_due]
    active = await tasks.list_active(session, deps, child)
    if active:
        lines += ["", "Ещё не сделано:"] + [f"• {task_line(o, tz, deps.now())}" for o in active]
    forecast = await _weather_line(deps, child, day)
    if forecast:
        lines += ["", forecast]
    return "\n".join(lines + notes)


# --------------------------------------------------------------------------- звёзды, оценки, отметки


async def stars_text(session: AsyncSession, deps: Deps, user: User) -> tuple[str, Buttons | None]:
    offers = await stars.rewards(session, user.family_id)
    if user.is_child:
        have = await stars.balance(session, user)
        lines = [f"⭐ У тебя {stars.plural(have)}."]
        recent = await stars.history(session, user, 5)
        if recent:
            lines += ["", "Последние:"] + [f"{'+' if e.amount > 0 else '−'}{abs(e.amount)} — {e.reason}" for e in recent]
        if offers:
            lines += ["", "Награды:"] + [f"• {r.title} — {stars.plural(r.cost)}" for r in offers]
        else:
            lines += ["", "Наград пока нет. Попроси родителей добавить, например: «награда кино за 20 звёзд»."]
        buttons = [[(f"🎁 {r.title[:30]} ({r.cost})", f"claim:{r.id}")] for r in offers if r.cost <= have]
        return "\n".join(lines), buttons or None

    kids = await users.children(session, user.family_id)
    if not kids:
        return "В семье пока нет детей. Пригласите ребёнка командой /invite.", None
    lines = ["⭐ Звёзды:"] + [f"• {kid.name}: {await stars.balance(session, kid)}" for kid in kids]
    lines += ["", "Награды:"] + ([f"• {r.title} — {stars.plural(r.cost)}" for r in offers] or ["• пока нет"])
    lines += [
        "",
        "Добавить награду: «награда поход в кино за 20 звёзд».",
        "Задание со своей ценой: «поручи Пете убрать комнату за 3 звезды».",
        "Бонус вручную: «дай Пете 5 звёзд за пятёрку».",
    ]
    return "\n".join(lines), None


async def grades_text(session: AsyncSession, deps: Deps, user: User) -> str:
    kids = [user] if user.is_child else await users.children(session, user.family_id)
    if not kids:
        return "В семье пока нет детей. Пригласите ребёнка командой /invite."
    blocks = []
    for kid in kids:
        today = local_today(deps.now(), _tz(kid, deps))
        try:
            entries = await grades.fetch(session, deps, kid)
        except (DiaryError, UserError) as exc:
            blocks.append(f"📊 Оценки — {kid.name}\n{exc}")
            continue
        blocks.append(grades.render(kid, grades.summarize(entries, today), for_child=user.is_child))
    return "\n\n".join(blocks)


async def checkin_text(session: AsyncSession, deps: Deps, user: User) -> tuple[str, Buttons | None]:
    if user.is_child:
        return "Где ты сейчас? Родители получат уведомление.", checkins.BUTTONS
    kids = await users.children(session, user.family_id)
    if not kids:
        return "В семье пока нет детей. Пригласите ребёнка командой /invite.", None
    tz = _tz(user, deps)
    today = local_today(deps.now(), tz)
    lines = ["📍 Последние отметки:"]
    for kid in kids:
        entry = await checkins.last(session, kid)
        lines.append(f"• {kid.name}: {checkins.describe(entry, tz, today) if entry else 'отметок пока нет'}")
    return "\n".join(lines), None
