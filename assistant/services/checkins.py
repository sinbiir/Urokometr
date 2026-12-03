"""Отметки ребёнка «я в школе / дома / в пути» с уведомлением родителям.

Геолокация не запрашивается и не хранится: отметка — это нажатие кнопки или фраза ребёнка.

Дорога домой: ребёнок называет, через сколько минут придёт. Родители получают ожидаемое время.
Если к этому времени он не отметился дома, бот сначала напоминает самому ребёнку,
а ещё через пять минут предупреждает родителей.
"""

from __future__ import annotations

import datetime as dt
import re

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from assistant.db.models import PLACE_HOME, PLACE_ON_THE_WAY, PLACE_SCHOOL, CheckIn, User
from assistant.deps import Deps
from assistant.services.users import UserError, parents_of
from assistant.timeutil import fmt_datetime, fmt_time, get_tz

LABELS = {PLACE_SCHOOL: "🏫 в школе", PLACE_HOME: "🏠 дома", PLACE_ON_THE_WAY: "🚶 в пути"}
BUTTONS = [[("🏫 Я в школе", f"ci:{PLACE_SCHOOL}"), ("🚶 Я в пути", f"ci:{PLACE_ON_THE_WAY}"), ("🏠 Я дома", f"ci:{PLACE_HOME}")]]
ETA_BUTTONS = [
    [("10 мин", "eta:10"), ("15 мин", "eta:15"), ("20 мин", "eta:20")],
    [("30 мин", "eta:30"), ("45 мин", "eta:45"), ("1 час", "eta:60")],
    [("Не знаю", "eta:0")],
]
HOME_BUTTON = [[("🏠 Я дома", f"ci:{PLACE_HOME}")]]
NUDGE_BUTTONS = [[("🏠 Я дома", f"ci:{PLACE_HOME}"), ("⏳ Ещё 10 минут", "eta_more:10")]]

LATE_GRACE = dt.timedelta(minutes=5)  # сколько ждём после обещанного времени, прежде чем писать родителям
MAX_ETA = 240

# Короткие фразы, которые бот понимает без обращения к модели.
PHRASES = {
    "я в школе": PLACE_SCHOOL, "в школе": PLACE_SCHOOL, "я дошел до школы": PLACE_SCHOOL, "я дошла до школы": PLACE_SCHOOL,
    "я дома": PLACE_HOME, "дома": PLACE_HOME, "я пришел домой": PLACE_HOME, "я пришла домой": PLACE_HOME,
    "я в пути": PLACE_ON_THE_WAY, "в пути": PLACE_ON_THE_WAY, "я вышел из школы": PLACE_ON_THE_WAY,
    "я вышла из школы": PLACE_ON_THE_WAY, "иду домой": PLACE_ON_THE_WAY, "я иду домой": PLACE_ON_THE_WAY,
    "еду домой": PLACE_ON_THE_WAY, "я еду домой": PLACE_ON_THE_WAY,
}
_ETA = re.compile(r"через\s+(?:(\d{1,3})\s*)?(мин|час|полчаса)")


def _normalize(text: str) -> str:
    return text.strip().lower().replace("ё", "е").rstrip(".! ")


def place_from_phrase(text: str) -> str | None:
    return PHRASES.get(_normalize(text))


def parse_trip(text: str) -> int | None:
    """«Иду домой, буду через 20 минут» -> 20. None, если это не короткая фраза о дороге домой с временем."""
    phrase = _normalize(text)
    if len(phrase) > 70 or not any(phrase.startswith(key) for key, place in PHRASES.items() if place == PLACE_ON_THE_WAY):
        return None
    match = _ETA.search(phrase)
    if not match:
        return None
    number, unit = match.group(1), match.group(2)
    if unit == "полчаса":
        return 30
    minutes = int(number or 1) * (60 if unit == "час" else 1)
    return minutes if 1 <= minutes <= MAX_ETA else None


def minutes_text(minutes: int) -> str:
    if minutes % 60 == 0:
        hours = minutes // 60
        return "1 час" if hours == 1 else f"{hours} ч"
    return f"{minutes} мин"


async def _close_open(session: AsyncSession, child: User) -> None:
    """Новая отметка завершает прежнюю дорогу домой: следить за ней больше не нужно."""
    trips = await session.scalars(
        select(CheckIn).where(CheckIn.child_id == child.id, CheckIn.expected_at.is_not(None), CheckIn.closed.is_(False))
    )
    for trip in trips:
        trip.closed = True


async def add(session: AsyncSession, deps: Deps, child: User, place: str, eta_minutes: int | None = None) -> CheckIn:
    """Отметка ребёнка. Для дороги домой eta_minutes — через сколько минут он обещает прийти."""
    if not child.is_child:
        raise UserError("Отметки ставит ребёнок.")
    if place not in LABELS:
        raise UserError("Место должно быть school, home или on_the_way.")
    eta = int(eta_minutes) if eta_minutes and place == PLACE_ON_THE_WAY else None
    if eta is not None and not 1 <= eta <= MAX_ETA:
        raise UserError("Время в пути должно быть от 1 минуты до 4 часов.")

    await _close_open(session, child)
    now = deps.now()
    entry = CheckIn(
        family_id=child.family_id,
        child_id=child.id,
        place=place,
        eta_minutes=eta,
        expected_at=now + dt.timedelta(minutes=eta) if eta else None,
        created_at=now,
    )
    session.add(entry)
    await session.flush()
    for parent in await parents_of(session, child):
        tz = get_tz(parent.timezone, deps.settings.default_timezone)
        if eta:
            text = (
                f"🚶 {child.name} идёт домой, будет примерно через {minutes_text(eta)} — к {fmt_time(entry.expected_at, tz)}. "
                "Если отметки «дома» не будет, я напишу."
            )
        else:
            text = f"📍 {child.name}: {LABELS[place]}, {fmt_time(entry.created_at, tz)}"
        await deps.notifier.send(session, parent, text, kind="checkin")
    return entry


async def open_trip(session: AsyncSession, child: User) -> CheckIn | None:
    return await session.scalar(
        select(CheckIn)
        .where(CheckIn.child_id == child.id, CheckIn.expected_at.is_not(None), CheckIn.closed.is_(False))
        .order_by(CheckIn.id.desc())
    )


async def extend(session: AsyncSession, deps: Deps, child: User, minutes: int) -> CheckIn:
    """Ребёнок задерживается: ожидаемое время сдвигается, родители узнают об этом."""
    trip = await open_trip(session, child)
    if trip is None:
        raise UserError("Сейчас нет активной дороги домой. Нажми «Я в пути», когда выйдешь.")
    minutes = max(1, min(MAX_ETA, int(minutes)))
    now = deps.now()
    trip.expected_at = max(now, trip.expected_at) + dt.timedelta(minutes=minutes)
    trip.nudged_at = None
    trip.alerted_at = None
    for parent in await parents_of(session, child):
        tz = get_tz(parent.timezone, deps.settings.default_timezone)
        await deps.notifier.send(
            session, parent, f"⏳ {child.name} задерживается: будет дома примерно к {fmt_time(trip.expected_at, tz)}.", kind="checkin"
        )
    return trip


async def watch(session: AsyncSession, deps: Deps) -> int:
    """Плановая работа: следит за дорогой домой. Возвращает число предупреждений родителям."""
    now = deps.now()
    alerts = 0
    trips = await session.scalars(
        select(CheckIn).where(CheckIn.expected_at.is_not(None), CheckIn.closed.is_(False), CheckIn.expected_at <= now)
    )
    for trip in list(trips):
        child = await session.get(User, trip.child_id)
        if child is None:
            trip.closed = True
            continue
        if trip.nudged_at is None:
            trip.nudged_at = now
            await deps.notifier.send(
                session,
                child,
                "🏠 Ты уже дома? Отметься, чтобы родители не волновались.",
                kind="checkin_nudge",
                buttons=NUDGE_BUTTONS,
            )
        if trip.alerted_at is None and now >= trip.expected_at + LATE_GRACE:
            trip.alerted_at = now
            for parent in await parents_of(session, child):
                tz = get_tz(parent.timezone, deps.settings.default_timezone)
                late = int((now - trip.expected_at).total_seconds() // 60)
                await deps.notifier.send(
                    session,
                    parent,
                    f"⚠️ {child.name}: нет отметки «я дома». Время прибытия было {fmt_time(trip.expected_at, tz)}, "
                    f"прошло уже {late} мин. Свяжитесь с ребёнком.",
                    kind="checkin_alert",
                )
                alerts += 1
        await session.commit()
    return alerts


async def last(session: AsyncSession, child: User) -> CheckIn | None:
    return await session.scalar(select(CheckIn).where(CheckIn.child_id == child.id).order_by(CheckIn.id.desc()))


def describe(entry: CheckIn, tz, today=None) -> str:  # noqa: ANN001
    text = f"{LABELS[entry.place]} ({fmt_datetime(entry.created_at, tz, today)})"
    if entry.expected_at is not None and not entry.closed:
        text += f", ожидается дома к {fmt_time(entry.expected_at, tz)}"
        if entry.alerted_at is not None:
            text += " — отметки «дома» пока нет"
    return text
