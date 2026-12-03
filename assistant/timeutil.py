"""Работа со временем.

В базе все моменты времени хранятся как «наивный» UTC. В часовой пояс
пользователя они переводятся только на границах: при разборе аргументов
инструментов и при выводе.
"""

from __future__ import annotations

import datetime as dt
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

WEEKDAYS_RU = ["понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье"]
WEEKDAYS_SHORT = ["пн", "вт", "ср", "чт", "пт", "сб", "вс"]
MONTHS_GEN = [
    "января", "февраля", "марта", "апреля", "мая", "июня",
    "июля", "августа", "сентября", "октября", "ноября", "декабря",
]


def utcnow() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)


def get_tz(name: str | None, default: str = "Europe/Moscow") -> ZoneInfo:
    try:
        return ZoneInfo(name or default)
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo(default)


def to_local(utc_naive: dt.datetime, tz: ZoneInfo) -> dt.datetime:
    return utc_naive.replace(tzinfo=dt.timezone.utc).astimezone(tz)


def to_utc(value: dt.datetime, tz: ZoneInfo) -> dt.datetime:
    """Местное время (наивное или с поясом) -> наивный UTC."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=tz)
    return value.astimezone(dt.timezone.utc).replace(tzinfo=None)


def local_today(now_utc: dt.datetime, tz: ZoneInfo) -> dt.date:
    return to_local(now_utc, tz).date()


def day_bounds_utc(day: dt.date, tz: ZoneInfo) -> tuple[dt.datetime, dt.datetime]:
    start = to_utc(dt.datetime.combine(day, dt.time.min), tz)
    end = to_utc(dt.datetime.combine(day + dt.timedelta(days=1), dt.time.min), tz)
    return start, end


def parse_date(value: str, today: dt.date) -> dt.date:
    """Принимает YYYY-MM-DD, а также today / tomorrow / сегодня / завтра."""
    text = value.strip().lower()
    if text in ("today", "сегодня"):
        return today
    if text in ("tomorrow", "завтра"):
        return today + dt.timedelta(days=1)
    if text in ("yesterday", "вчера"):
        return today - dt.timedelta(days=1)
    try:
        return dt.date.fromisoformat(text[:10])
    except ValueError as exc:
        raise ValueError(f"Не удалось разобрать дату «{value}». Нужен формат YYYY-MM-DD.") from exc


def parse_local_datetime(value: str, tz: ZoneInfo) -> dt.datetime:
    """ISO-строка в местном времени пользователя -> наивный UTC."""
    text = value.strip().replace(" ", "T")
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(text)
    except ValueError as exc:
        raise ValueError(
            f"Не удалось разобрать дату и время «{value}». Нужен формат YYYY-MM-DDTHH:MM."
        ) from exc
    return to_utc(parsed, tz)


def parse_time(value: str) -> dt.time:
    text = value.strip().replace(".", ":")
    try:
        parts = [int(p) for p in text.split(":")]
        if len(parts) == 1:
            parts.append(0)
        return dt.time(parts[0], parts[1])
    except (ValueError, IndexError) as exc:
        raise ValueError(f"Не удалось разобрать время «{value}». Нужен формат HH:MM.") from exc


def fmt_time(utc_naive: dt.datetime, tz: ZoneInfo) -> str:
    return to_local(utc_naive, tz).strftime("%H:%M")


def fmt_date(day: dt.date) -> str:
    return f"{WEEKDAYS_SHORT[day.weekday()]}, {day.day} {MONTHS_GEN[day.month - 1]}"


def fmt_datetime(utc_naive: dt.datetime, tz: ZoneInfo, today: dt.date | None = None) -> str:
    local = to_local(utc_naive, tz)
    if today is not None:
        if local.date() == today:
            return f"сегодня в {local:%H:%M}"
        if local.date() == today + dt.timedelta(days=1):
            return f"завтра в {local:%H:%M}"
    return f"{fmt_date(local.date())} в {local:%H:%M}"


def iso_local(utc_naive: dt.datetime, tz: ZoneInfo) -> str:
    return to_local(utc_naive, tz).strftime("%Y-%m-%dT%H:%M")
