"""Правила повторения — подмножество RRULE: FREQ=DAILY и FREQ=WEEKLY;BYDAY=MO,TU,..."""

from __future__ import annotations

import datetime as dt

DAY_CODES = ["MO", "TU", "WE", "TH", "FR", "SA", "SU"]
_DAY_NAMES_RU = ["пн", "вт", "ср", "чт", "пт", "сб", "вс"]
_ALIASES = {
    "mon": 0, "monday": 0, "mo": 0, "пн": 0, "понедельник": 0,
    "tue": 1, "tuesday": 1, "tu": 1, "вт": 1, "вторник": 1,
    "wed": 2, "wednesday": 2, "we": 2, "ср": 2, "среда": 2,
    "thu": 3, "thursday": 3, "th": 3, "чт": 3, "четверг": 3,
    "fri": 4, "friday": 4, "fr": 4, "пт": 4, "пятница": 4,
    "sat": 5, "saturday": 5, "sa": 5, "сб": 5, "суббота": 5,
    "sun": 6, "sunday": 6, "su": 6, "вс": 6, "воскресенье": 6,
}


def build_rule(frequency: str, weekdays: list[str] | None = None, start: dt.date | None = None) -> str:
    freq = (frequency or "").strip().lower()
    days: list[int] = []
    for name in weekdays or []:
        index = _ALIASES.get(str(name).strip().lower())
        if index is None:
            raise ValueError(f"Неизвестный день недели: {name}")
        days.append(index)
    days = sorted(set(days))

    if freq == "daily" and not days:
        return "FREQ=DAILY"
    if freq in ("daily", "weekly"):
        if not days:
            if start is None:
                raise ValueError("Для еженедельного повторения укажите дни недели.")
            days = [start.weekday()]
        return "FREQ=WEEKLY;BYDAY=" + ",".join(DAY_CODES[d] for d in days)
    raise ValueError("Частота повторения должна быть daily или weekly.")


def rule_days(rule: str) -> set[int] | None:
    """Дни недели правила; None означает «каждый день»."""
    parts = dict(p.split("=", 1) for p in rule.split(";") if "=" in p)
    if parts.get("FREQ") == "DAILY":
        return None
    return {DAY_CODES.index(code) for code in parts.get("BYDAY", "").split(",") if code in DAY_CODES}


def matches(rule: str, day: dt.date) -> bool:
    days = rule_days(rule)
    return days is None or day.weekday() in days


def describe(rule: str, time_of_day: str | None = None) -> str:
    days = rule_days(rule)
    text = "каждый день" if days is None else "по " + ", ".join(_DAY_NAMES_RU[d] for d in sorted(days))
    return f"{text} в {time_of_day}" if time_of_day else text


def next_match(rule: str, after: dt.date) -> dt.date:
    """Ближайшая дата строго после `after`, подходящая под правило."""
    day = after + dt.timedelta(days=1)
    for _ in range(8):
        if matches(rule, day):
            return day
        day += dt.timedelta(days=1)
    return day
