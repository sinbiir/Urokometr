"""Инструменты, которые LLM может вызывать.

Правила:
  * пользователь и его роль берутся из контекста Telegram, а не из аргументов модели;
  * права проверяются дважды: по роли здесь и ещё раз в сервисах;
  * уведомления родителю отправляют сервисы — модель не может «забыть» их отправить.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
from dataclasses import dataclass
from typing import Awaitable, Callable

from sqlalchemy.ext.asyncio import AsyncSession

from assistant.db.models import (
    ROLE_CHILD,
    ROLE_PARENT,
    TASK_RECURRING,
    TaskOccurrence,
    User,
)
from assistant.deps import Deps
from assistant.integrations.diary import DiaryError
from assistant.integrations.google import GoogleError
from assistant.integrations.weather import WeatherError, recommend
from assistant.llm.client import LLMError
from assistant.services import calendar as cal
from assistant.services import (
    checkins,
    grades,
    homework,
    prep,
    reminders,
    reports,
    shopping,
    stars,
    tasks,
    users,
    views,
)
from assistant.services import recurrence as rules
from assistant.services.users import UserError
from assistant.timeutil import (
    day_bounds_utc,
    get_tz,
    iso_local,
    local_today,
    parse_date,
    parse_local_datetime,
    parse_time,
    to_utc,
)

log = logging.getLogger(__name__)

BOTH = (ROLE_PARENT, ROLE_CHILD)
PARENT = (ROLE_PARENT,)
CHILD = (ROLE_CHILD,)


@dataclass
class ToolContext:
    session: AsyncSession
    deps: Deps
    user: User

    @property
    def tz(self):  # noqa: ANN201
        return get_tz(self.user.timezone, self.deps.settings.default_timezone)

    @property
    def today(self) -> dt.date:
        return local_today(self.deps.now(), self.tz)


@dataclass
class Tool:
    name: str
    description: str
    parameters: dict
    handler: Callable[..., Awaitable[dict]]
    roles: tuple[str, ...]


REGISTRY: dict[str, Tool] = {}


def tool(name: str, description: str, properties: dict | None = None, required: tuple[str, ...] = (), roles=BOTH):
    def decorator(handler):
        REGISTRY[name] = Tool(
            name=name,
            description=description,
            parameters={"type": "object", "properties": properties or {}, "required": list(required)},
            handler=handler,
            roles=roles,
        )
        return handler

    return decorator


def schemas_for(role: str) -> list[dict]:
    return [
        {"type": "function", "function": {"name": t.name, "description": t.description, "parameters": t.parameters}}
        for t in REGISTRY.values()
        if role in t.roles
    ]


async def execute(ctx: ToolContext, name: str, arguments: str) -> dict:
    """Выполняет инструмент. Ошибки возвращаются модели текстом, чтобы она объяснила их пользователю."""
    spec = REGISTRY.get(name)
    if spec is None or ctx.user.role not in spec.roles:
        return {"error": f"Инструмент {name} недоступен для этого пользователя."}
    try:
        args = json.loads(arguments or "{}")
    except ValueError:
        return {"error": "Аргументы инструмента — некорректный JSON."}
    if not isinstance(args, dict):
        return {"error": "Аргументы инструмента должны быть объектом."}
    known = spec.parameters["properties"]
    # Пустые значения модель иногда присылает вместо пропуска необязательного аргумента.
    args = {key: value for key, value in args.items() if key in known and value not in (None, "")}
    missing = [key for key in spec.parameters["required"] if key not in args]
    if missing:
        return {"error": f"Не хватает обязательных аргументов: {', '.join(missing)}."}
    # Модели иногда присылают одиночное значение там, где ожидается список.
    for key, value in args.items():
        if known[key].get("type") == "array" and not isinstance(value, list):
            args[key] = [value]
    try:
        return await spec.handler(ctx, **args)
    except (UserError, ValueError, WeatherError, DiaryError, GoogleError, LLMError) as exc:
        return {"error": str(exc)}
    except Exception:  # noqa: BLE001
        log.exception("Сбой инструмента %s", name)
        # После сбоя на уровне базы сессию нужно откатить, иначе следующий инструмент не сможет с ней работать.
        await ctx.session.rollback()
        await ctx.session.refresh(ctx.user)
        return {"error": "Внутренняя ошибка инструмента. Сообщи пользователю, что действие не выполнено."}


# --------------------------------------------------------------------------- описания параметров


def _s(description: str, **extra) -> dict:
    return {"type": "string", "description": description, **extra}


def _i(description: str) -> dict:
    return {"type": "integer", "description": description}


def _b(description: str) -> dict:
    return {"type": "boolean", "description": description}


def _list(description: str, item_type: str = "string", **item_extra) -> dict:
    return {"type": "array", "description": description, "items": {"type": item_type, **item_extra}}


DATE = "Дата в формате YYYY-MM-DD; допустимо today или tomorrow."
DATETIME = "Местные дата и время в формате YYYY-MM-DDTHH:MM."
CHILD_NAME = _s("Имя ребёнка. Указывай, только если в семье несколько детей.")
CALENDAR = _s("school — школьный/личный календарь ребёнка, family — семейный.", enum=["school", "family"])
WEEKDAYS = _list("Дни недели для weekly.", enum=["mon", "tue", "wed", "thu", "fri", "sat", "sun"])
STARS = _i("Сколько звёзд ребёнок получит за выполнение. По умолчанию 1.")
REPEAT = _s("Повторение: once — один раз, daily — каждый день, weekly — по дням недели.", enum=["once", "daily", "weekly"])


def _rule(repeat: str | None, weekdays: list[str] | None, start: dt.date) -> str | None:
    if not repeat or repeat == "once":
        return None
    return rules.build_rule(repeat, weekdays, start)


# --------------------------------------------------------------------------- календари


@tool(
    "get_calendar_events",
    "События и уроки из школьного и семейного календарей за день или период. "
    "Результат уже отсортирован по времени; у каждого события указан календарь.",
    {
        "date_from": _s(DATE + " По умолчанию сегодня."),
        "date_to": _s(DATE + " Последний день периода включительно. По умолчанию равен date_from."),
        "calendars": _list("Какие календари показать. По умолчанию оба.", enum=["school", "family"]),
        "child": CHILD_NAME,
    },
)
async def get_calendar_events(
    ctx: ToolContext,
    date_from: str = "today",
    date_to: str | None = None,
    calendars: list[str] | None = None,
    child: str | None = None,
) -> dict:
    first = parse_date(date_from, ctx.today)
    last = parse_date(date_to, ctx.today) if date_to else first
    if last < first or (last - first).days > 31:
        raise UserError("Период должен быть от 1 до 31 дня.")
    start, _ = day_bounds_utc(first, ctx.tz)
    _, end = day_bounds_utc(last, ctx.tz)
    listing = await cal.get_events(ctx.session, ctx.deps, ctx.user, start, end, calendars, child)
    result = {
        "date_from": first.isoformat(),
        "date_to": last.isoformat(),
        "events": [cal.to_dict(e, ctx.tz, ctx.user) for e in listing.events],
    }
    if listing.warnings:
        result["warnings"] = listing.warnings
    return result


@tool(
    "create_calendar_event",
    "Создать событие в календаре (кружок, секция, поездка, визит к врачу).",
    {
        "title": _s("Название события."),
        "start": _s(DATETIME + " Начало."),
        "end": _s(DATETIME + " Конец. По умолчанию через час после начала."),
        "calendar": CALENDAR,
        "child": CHILD_NAME,
    },
    required=("title", "start", "calendar"),
)
async def create_calendar_event(
    ctx: ToolContext, title: str, start: str, calendar: str, end: str | None = None, child: str | None = None
) -> dict:
    event = await cal.create_event(
        ctx.session,
        ctx.deps,
        ctx.user,
        calendar,
        title,
        parse_local_datetime(start, ctx.tz),
        parse_local_datetime(end, ctx.tz) if end else None,
        child,
    )
    return {"status": "created", "event": cal.to_dict(event, ctx.tz, ctx.user), **_conflicts(ctx, event)}


def _conflicts(ctx: ToolContext, event) -> dict:  # noqa: ANN001
    """Накладки по времени: модель должна сказать о них и предложить другое время."""
    if not event.conflicts:
        return {}
    return {
        "conflicts": [cal.to_dict(other, ctx.tz, ctx.user) for other in event.conflicts[:5]],
        "conflict_note": "Событие сохранено, но пересекается по времени с перечисленными. "
        "Скажи об этом пользователю и предложи выбрать другое время.",
    }


def _change_result(ctx: ToolContext, result: cal.ChangeResult) -> dict:
    data = {"status": result.status, "event": cal.to_dict(result.event, ctx.tz, ctx.user), **_conflicts(ctx, result.event)}
    if result.status == "pending_approval":
        data["note"] = "Событие создал не ребёнок, поэтому запрос отправлен родителю. Изменение вступит в силу после его согласия."
    return data


@tool(
    "move_calendar_event",
    "Перенести событие на другое время. event_id бери из get_calendar_events. Уроки из дневника переносить нельзя.",
    {
        "event_id": _i("Номер события."),
        "new_start": _s(DATETIME + " Новое начало."),
        "new_end": _s(DATETIME + " Новый конец. По умолчанию длительность сохраняется."),
    },
    required=("event_id", "new_start"),
)
async def move_calendar_event(ctx: ToolContext, event_id: int, new_start: str, new_end: str | None = None) -> dict:
    result = await cal.change_event(
        ctx.session,
        ctx.deps,
        ctx.user,
        int(event_id),
        "move",
        parse_local_datetime(new_start, ctx.tz),
        parse_local_datetime(new_end, ctx.tz) if new_end else None,
    )
    return _change_result(ctx, result)


@tool(
    "cancel_calendar_event",
    "Отменить (удалить) событие. event_id бери из get_calendar_events.",
    {"event_id": _i("Номер события.")},
    required=("event_id",),
)
async def cancel_calendar_event(ctx: ToolContext, event_id: int) -> dict:
    result = await cal.change_event(ctx.session, ctx.deps, ctx.user, int(event_id), "cancel")
    data = _change_result(ctx, result)
    if result.status == "done":
        data["status"] = "cancelled"
    return data


# --------------------------------------------------------------------------- электронный дневник


@tool(
    "get_homework",
    "Домашние задания из электронного дневника. Без даты возвращает задания к ближайшим урокам. "
    "for_lesson_on — дата урока, к которому задание нужно сделать.",
    {
        "subject": _s("Предмет по-русски, например «математика». Без него — по всем предметам."),
        "date": _s(DATE + " К какому дню задано."),
        "child": CHILD_NAME,
    },
)
async def get_homework(
    ctx: ToolContext, subject: str | None = None, date: str | None = None, child: str | None = None
) -> dict:
    pupil = await users.resolve_child(ctx.session, ctx.user, child)
    if not pupil.grade:
        raise UserError("В профиле не указан класс. Его можно задать фразой «я учусь в 5А».")
    if date:
        day = parse_date(date, ctx.today)
        entries = await ctx.deps.diary.homework(pupil.grade, day, day, subject)
    else:
        entries = await homework.upcoming_from_diary(ctx.deps, pupil, subject, days=1 if subject else 2)
    return {
        "class": pupil.grade,
        "homework": [
            {"subject": e["subject"], "for_lesson_on": e["due_date"], "task": e["text"]} for e in entries
        ],
    }


# --------------------------------------------------------------------------- задания


def _task_dict(ctx: ToolContext, occurrence: TaskOccurrence) -> dict:
    task = occurrence.task
    data = {
        "occurrence_id": occurrence.id,
        "task_id": task.id,
        "description": task.description,
        "assignee": task.assignee.name,
        "from": task.creator.name,
        "status": occurrence.status,
    }
    if occurrence.due_at:
        data["deadline"] = iso_local(occurrence.due_at, ctx.tz)
    if task.type == TASK_RECURRING:
        data["repeat"] = rules.describe(task.recurrence_rule, task.time_of_day)
    if occurrence.parent_comment:
        data["parent_comment"] = occurrence.parent_comment
    data["stars"] = task.stars
    return data


@tool(
    "get_tasks",
    "Задания от родителей: активные на сегодня (разовые и сегодняшние экземпляры регулярных) и уже выполненные сегодня.",
    {"child": CHILD_NAME},
)
async def get_tasks(ctx: ToolContext, child: str | None = None) -> dict:
    if ctx.user.is_child or child:
        kids = [await users.resolve_child(ctx.session, ctx.user, child)]
    else:
        kids = await users.children(ctx.session, ctx.user.family_id)
    active, done, series = [], [], []
    for kid in kids:
        active += [_task_dict(ctx, o) for o in await tasks.list_active(ctx.session, ctx.deps, kid)]
        done += [_task_dict(ctx, o) for o in await tasks.list_done_today(ctx.session, ctx.deps, kid)]
        series += [
            {
                "task_id": t.id,
                "description": t.description,
                "assignee": kid.name,
                "repeat": rules.describe(t.recurrence_rule, t.time_of_day),
            }
            for t in await tasks.recurring_tasks(ctx.session, kid)
        ]
    return {"active": active, "done_today": done, "recurring_series": series}


@tool(
    "create_task",
    "Создать разовое задание для ребёнка. Ребёнок сразу получит уведомление.",
    {
        "description": _s("Что нужно сделать."),
        "assignee": _s("Имя ребёнка-исполнителя. Указывай, только если детей несколько."),
        "deadline": _s(DATETIME + " Срок выполнения, если он назван."),
        "remind": _b("Напомнить ребёнку перед сроком. По умолчанию да."),
        "stars": STARS,
    },
    required=("description",),
    roles=PARENT,
)
async def create_task(
    ctx: ToolContext,
    description: str,
    assignee: str | None = None,
    deadline: str | None = None,
    remind: bool = True,
    stars: int = 1,
) -> dict:
    kid = await users.resolve_child(ctx.session, ctx.user, assignee)
    due = parse_local_datetime(deadline, ctx.tz) if deadline else None
    occurrence = await tasks.create_task(ctx.session, ctx.deps, ctx.user, kid, description, due, bool(remind), int(stars))
    return {"status": "created", "task": _task_dict(ctx, occurrence)}


@tool(
    "create_recurring_task",
    "Создать повторяющееся задание: каждый день или по дням недели. На каждую дату создаётся отдельный экземпляр.",
    {
        "description": _s("Что нужно делать."),
        "assignee": _s("Имя ребёнка-исполнителя. Указывай, только если детей несколько."),
        "recurrence": _s("daily — каждый день, weekly — по дням недели.", enum=["daily", "weekly"]),
        "weekdays": WEEKDAYS,
        "time": _s("Время выполнения HH:MM. В это время ребёнок получит напоминание."),
        "start_date": _s(DATE + " С какого дня действует. По умолчанию сегодня."),
        "reminder": _b("Присылать напоминание в указанное время. По умолчанию да."),
        "stars": STARS,
    },
    required=("description", "recurrence"),
    roles=PARENT,
)
async def create_recurring_task(
    ctx: ToolContext,
    description: str,
    recurrence: str,  # noqa: A002 - имя параметра задано ТЗ
    assignee: str | None = None,
    weekdays: list[str] | None = None,
    time: str | None = None,
    start_date: str | None = None,
    reminder: bool = True,
    stars: int = 1,
) -> dict:
    kid = await users.resolve_child(ctx.session, ctx.user, assignee)
    start = parse_date(start_date, ctx.today) if start_date else ctx.today
    rule = rules.build_rule(recurrence, weekdays, start)
    task = await tasks.create_recurring_task(
        ctx.session, ctx.deps, ctx.user, kid, description, rule, time, start, bool(reminder), int(stars)
    )
    return {
        "status": "created",
        "task_id": task.id,
        "description": task.description,
        "assignee": kid.name,
        "repeat": rules.describe(rule, task.time_of_day),
    }


@tool(
    "mark_task_done",
    "Отметить задание выполненным. Родители получат уведомление автоматически. "
    "occurrence_id бери из списка активных заданий; если неясно, какое задание имеется в виду, — уточни у ребёнка.",
    {"occurrence_id": _i("Номер экземпляра задания.")},
    required=("occurrence_id",),
    roles=CHILD,
)
async def mark_task_done(ctx: ToolContext, occurrence_id: int) -> dict:
    occurrence = await tasks.mark_done(ctx.session, ctx.deps, ctx.user, int(occurrence_id))
    return {
        "status": "done",
        "task": _task_dict(ctx, occurrence),
        "parents_notified": True,
        "stars_earned": occurrence.task.stars,
        "stars_balance": await stars.balance(ctx.session, ctx.user),
    }


@tool(
    "confirm_task_done",
    "Подтвердить выполнение задания ребёнком, при желании с комментарием. Ребёнок получит уведомление.",
    {"occurrence_id": _i("Номер экземпляра задания."), "comment": _s("Комментарий для ребёнка.")},
    required=("occurrence_id",),
    roles=PARENT,
)
async def confirm_task_done(ctx: ToolContext, occurrence_id: int, comment: str | None = None) -> dict:
    occurrence = await tasks.confirm_done(ctx.session, ctx.deps, ctx.user, int(occurrence_id), comment)
    return {"status": "confirmed", "task": _task_dict(ctx, occurrence)}


@tool(
    "comment_task",
    "Оставить комментарий к заданию без подтверждения. Ребёнок получит уведомление.",
    {"occurrence_id": _i("Номер экземпляра задания."), "comment": _s("Текст комментария.")},
    required=("occurrence_id", "comment"),
    roles=PARENT,
)
async def comment_task(ctx: ToolContext, occurrence_id: int, comment: str) -> dict:
    occurrence = await tasks.add_comment(ctx.session, ctx.deps, ctx.user, int(occurrence_id), comment)
    return {"status": "commented", "task": _task_dict(ctx, occurrence)}


@tool(
    "skip_task_occurrence",
    "Разрешить пропустить один экземпляр задания (например, сегодняшний), не отменяя серию.",
    {"occurrence_id": _i("Номер экземпляра задания.")},
    required=("occurrence_id",),
    roles=PARENT,
)
async def skip_task_occurrence(ctx: ToolContext, occurrence_id: int) -> dict:
    occurrence = await tasks.skip_occurrence(ctx.session, ctx.deps, ctx.user, int(occurrence_id))
    return {"status": "skipped", "task": _task_dict(ctx, occurrence)}


@tool(
    "cancel_task",
    "Отменить задание целиком: разовое или всю серию повторяющегося. task_id бери из get_tasks.",
    {"task_id": _i("Номер задания (серии).")},
    required=("task_id",),
    roles=PARENT,
)
async def cancel_task(ctx: ToolContext, task_id: int) -> dict:
    task = await tasks.cancel_task(ctx.session, ctx.deps, ctx.user, int(task_id))
    return {"status": "cancelled", "task_id": task.id, "description": task.description}


@tool(
    "change_task_recurrence",
    "Изменить правило или время повторяющегося задания.",
    {
        "task_id": _i("Номер задания (серии)."),
        "recurrence": _s("daily или weekly.", enum=["daily", "weekly"]),
        "weekdays": WEEKDAYS,
        "time": _s("Новое время HH:MM."),
    },
    required=("task_id",),
    roles=PARENT,
)
async def change_task_recurrence(
    ctx: ToolContext,
    task_id: int,
    recurrence: str | None = None,  # noqa: A002
    weekdays: list[str] | None = None,
    time: str | None = None,
) -> dict:
    rule = rules.build_rule(recurrence, weekdays, ctx.today) if recurrence else None
    task = await tasks.change_recurrence(ctx.session, ctx.deps, ctx.user, int(task_id), rule, time)
    return {
        "status": "changed",
        "task_id": task.id,
        "description": task.description,
        "repeat": rules.describe(task.recurrence_rule, task.time_of_day),
    }


# --------------------------------------------------------------------------- покупки


def _items(found, missing) -> dict:  # noqa: ANN001
    data = {"items": [item.title for item in found]}
    if missing:
        data["not_found"] = missing
    return data


@tool("get_shopping_list", "Общий список покупок семьи.")
async def get_shopping_list(ctx: ToolContext) -> dict:
    items = await shopping.list_items(ctx.session, ctx.user)
    return {"items": [{"item_id": item.id, "title": item.title} for item in items]}


@tool(
    "add_to_shopping_list",
    "Добавить пункты в список покупок.",
    {"items": _list("Названия покупок, каждая отдельным элементом.")},
    required=("items",),
)
async def add_to_shopping_list(ctx: ToolContext, items: list[str]) -> dict:
    titles = [part for item in items for part in str(item).split(",")]
    added = await shopping.add_items(ctx.session, ctx.user, titles)
    return {"status": "added", "items": [item.title for item in added]}


_SELECT = {
    "item_ids": _list("Номера пунктов из get_shopping_list.", "integer"),
    "names": _list("Названия пунктов, если номера неизвестны."),
}


@tool("mark_shopping_done", "Отметить пункты списка покупок купленными.", _SELECT)
async def mark_shopping_done(ctx: ToolContext, item_ids: list[int] | None = None, names: list[str] | None = None) -> dict:
    found, missing = await shopping.mark_bought(ctx.session, ctx.deps, ctx.user, item_ids, names)
    return {"status": "bought", **_items(found, missing)}


@tool("remove_from_shopping_list", "Удалить пункты из списка покупок.", _SELECT)
async def remove_from_shopping_list(
    ctx: ToolContext, item_ids: list[int] | None = None, names: list[str] | None = None
) -> dict:
    found, missing = await shopping.remove_items(ctx.session, ctx.user, item_ids, names)
    return {"status": "removed", **_items(found, missing)}


# --------------------------------------------------------------------------- будильники и напоминания


def _reminder_dict(ctx: ToolContext, reminder) -> dict:  # noqa: ANN001
    data = {"reminder_id": reminder.id, "text": reminder.text, "at": iso_local(reminder.fire_at, ctx.tz)}
    if reminder.rule:
        data["repeat"] = rules.describe(reminder.rule, reminder.time_of_day)
    return data


@tool(
    "set_alarm",
    "Поставить будильник. Без даты сработает в ближайшее наступление указанного времени.",
    {
        "time": _s("Время HH:MM."),
        "date": _s(DATE + " Нужна только для разового будильника на конкретный день."),
        "label": _s("Подпись будильника."),
        "repeat": REPEAT,
        "weekdays": WEEKDAYS,
    },
    required=("time",),
)
async def set_alarm(
    ctx: ToolContext,
    time: str,
    date: str | None = None,
    label: str | None = None,
    repeat: str = "once",
    weekdays: list[str] | None = None,
) -> dict:
    clock = parse_time(time)
    now = ctx.deps.now()
    rule = _rule(repeat, weekdays, ctx.today)
    if date and not rule:
        fire_at = to_utc(dt.datetime.combine(parse_date(date, ctx.today), clock), ctx.tz)
        if fire_at <= now:
            raise UserError("Это время уже прошло.")
    else:
        fire_at = reminders.next_time(clock.strftime("%H:%M"), ctx.tz, now, rule)
    reminder = await reminders.create(
        ctx.session,
        user_id=ctx.user.id,
        text="⏰ Будильник" + (f": {label}" if label else "!"),
        fire_at=fire_at,
        kind="alarm",
        rule=rule,
        time_of_day=clock.strftime("%H:%M") if rule else None,
        created_by=ctx.user.id,
    )
    return {"status": "scheduled", **_reminder_dict(ctx, reminder)}


@tool(
    "set_reminder",
    "Поставить напоминание с текстом на конкретное время. Родитель может поставить напоминание ребёнку.",
    {
        "text": _s("О чём напомнить."),
        "at": _s(DATETIME + " Когда напомнить (для повторяющихся — первое срабатывание)."),
        "repeat": REPEAT,
        "weekdays": WEEKDAYS,
        "child": _s("Имя ребёнка, если родитель ставит напоминание ему, а не себе."),
    },
    required=("text", "at"),
)
async def set_reminder(
    ctx: ToolContext,
    text: str,
    at: str,
    repeat: str = "once",
    weekdays: list[str] | None = None,
    child: str | None = None,
) -> dict:
    target = ctx.user
    if child and ctx.user.is_parent:
        target = await users.resolve_child(ctx.session, ctx.user, child)
    fire_at = parse_local_datetime(at, ctx.tz)
    now = ctx.deps.now()
    local = fire_at.replace(tzinfo=dt.timezone.utc).astimezone(ctx.tz)
    rule = _rule(repeat, weekdays, local.date())
    if fire_at <= now:
        if not rule:
            raise UserError("Это время уже прошло. Уточни дату и время напоминания.")
        fire_at = reminders.next_time(local.strftime("%H:%M"), ctx.tz, now, rule)
    prefix = f"🔔 Напоминание от {ctx.user.name}: " if target.id != ctx.user.id else "🔔 Напоминание: "
    reminder = await reminders.create(
        ctx.session,
        user_id=target.id,
        text=prefix + text.strip(),
        fire_at=fire_at,
        rule=rule,
        time_of_day=local.strftime("%H:%M") if rule else None,
        created_by=ctx.user.id,
    )
    return {"status": "scheduled", "for": target.name, **_reminder_dict(ctx, reminder)}


@tool("list_reminders", "Запланированные будильники и напоминания пользователя.")
async def list_reminders(ctx: ToolContext) -> dict:
    items = await reminders.scheduled_for(ctx.session, ctx.user.id)
    return {"reminders": [_reminder_dict(ctx, r) for r in items]}


@tool(
    "cancel_reminder",
    "Отменить будильник или напоминание. reminder_id бери из list_reminders.",
    {"reminder_id": _i("Номер напоминания.")},
    required=("reminder_id",),
)
async def cancel_reminder(ctx: ToolContext, reminder_id: int) -> dict:
    reminder = await reminders.cancel(ctx.session, ctx.user, int(reminder_id))
    return {"status": "cancelled", "text": reminder.text}


# --------------------------------------------------------------------------- помощь с домашними заданиями


@tool(
    "explain_homework_topic",
    "Начать разбор школьной темы: открывает учебную сессию и возвращает класс ученика и правила объяснения. "
    "Само объяснение пишешь ты. Вызывай вместе с generate_control_questions.",
    {
        "topic": _s("Тема, которую нужно объяснить."),
        "subject": _s("Школьный предмет, если понятен."),
        "grade": _s("Класс, если ребёнок назвал другой, чем в профиле."),
    },
    required=("topic",),
    roles=CHILD,
)
async def explain_homework_topic(
    ctx: ToolContext, topic: str, subject: str | None = None, grade: str | None = None
) -> dict:
    hw = await homework.start_session(ctx.session, ctx.deps, ctx.user, topic, subject, grade)
    result = {
        "session_id": hw.id,
        "topic": hw.topic,
        "grade": hw.grade or "не указан",
        "guidelines": homework.GUIDELINES,
    }
    if subject and ctx.user.grade:
        try:
            entries = await ctx.deps.diary.homework(
                ctx.user.grade, ctx.today, ctx.today + dt.timedelta(days=7), subject
            )
            result["current_homework_do_not_solve"] = [e["text"] for e in entries[:2]]
        except DiaryError:
            pass
    return result


@tool(
    "generate_control_questions",
    "Составить 2–5 контрольных вопросов по теме для проверки понимания. Вопросы сохраняются в сессии; "
    "задай их ребёнку после объяснения, дословно и с номерами.",
    {
        "topic": _s("Тема."),
        "count": _i("Сколько вопросов, от 2 до 5. По умолчанию 3."),
        "session_id": _i("Номер сессии, если она уже открыта."),
    },
    required=("topic",),
    roles=CHILD,
)
async def generate_control_questions(
    ctx: ToolContext, topic: str, count: int = 3, session_id: int | None = None
) -> dict:
    hw = await homework.generate_questions(ctx.session, ctx.deps, ctx.user, topic, count, session_id)
    return {
        "session_id": hw.id,
        "questions": [q["question"] for q in hw.questions],
        "note": "Эталонные ответы ребёнку не показывай. Когда он ответит на все вопросы, вызови evaluate_control_answers.",
    }


@tool(
    "evaluate_control_answers",
    "Проверить ответы ребёнка на контрольные вопросы. Сохраняет результат и сам отправляет отчёт родителям.",
    {
        "session_id": _i("Номер сессии."),
        "answers": _list("Ответы ребёнка в порядке вопросов, дословно. Если ответа нет — «не знаю»."),
    },
    required=("session_id", "answers"),
    roles=CHILD,
)
async def evaluate_control_answers(ctx: ToolContext, session_id: int, answers: list[str]) -> dict:
    hw = await homework.evaluate(ctx.session, ctx.deps, ctx.user, int(session_id), answers)
    result = hw.evaluation
    return {
        "session_id": hw.id,
        "score": result["score"],
        "max_score": result["max_score"],
        "mark": result["mark"],
        "items": [
            {"question": q["question"], "answer": a, "score": item["score"], "comment": item["comment"]}
            for q, a, item in zip(hw.questions, hw.answers, result["items"])
        ],
        "summary": result["summary"],
        "recommendations": result["recommendations"],
        "report_sent_to_parents": hw.report_sent_at is not None,
        "stars_earned": result.get("stars", 0),
        "stars_balance": await stars.balance(ctx.session, ctx.user),
    }


@tool(
    "send_homework_report_to_parent",
    "Отправить родителям отчёт о проверенной сессии. После evaluate_control_answers отчёт уже отправлен; "
    "вызывай только по прямой просьбе отправить ещё раз.",
    {"session_id": _i("Номер сессии.")},
    required=("session_id",),
    roles=CHILD,
)
async def send_homework_report_to_parent(ctx: ToolContext, session_id: int) -> dict:
    hw = await homework.get_session(ctx.session, ctx.user, int(session_id))
    recipients = await homework.send_report(ctx.session, ctx.deps, hw, force=True)
    return {"status": "sent", "recipients": recipients}


# --------------------------------------------------------------------------- погода и профиль


@tool(
    "get_weather",
    "Прогноз погоды на день и рекомендации по одежде. По умолчанию — город из профиля.",
    {"date": _s(DATE + " По умолчанию сегодня."), "location": _s("Город, если нужен не тот, что в профиле.")},
)
async def get_weather(ctx: ToolContext, date: str = "today", location: str | None = None) -> dict:
    day = parse_date(date, ctx.today)
    user = ctx.user
    same_city = not location or (user.city and location.strip().lower() == user.city.lower())
    if same_city:
        if not user.city or user.latitude is None:
            raise UserError("В профиле не указан город. Родитель может задать его фразой «наш город — Казань».")
        city, latitude, longitude = user.city, user.latitude, user.longitude
    else:
        place = await ctx.deps.weather.geocode(location)
        if place is None:
            raise UserError(f"Не нашёл город «{location}».")
        city, latitude, longitude = place.name, place.latitude, place.longitude
    forecast = await ctx.deps.weather.forecast(latitude, longitude, day)
    # В модель уходит только название города — без координат и адреса.
    return {
        "city": city,
        "date": day.isoformat(),
        "description": forecast.description,
        "temperature_min": round(forecast.t_min),
        "temperature_max": round(forecast.t_max),
        "precipitation_probability": forecast.precipitation_probability,
        "wind_m_s": round(forecast.wind_ms),
        "recommendations": recommend(forecast),
    }


@tool(
    "set_city",
    "Задать или изменить город семьи для прогноза погоды и часового пояса.",
    {"city": _s("Название города или населённого пункта.")},
    required=("city",),
    roles=PARENT,
)
async def set_city(ctx: ToolContext, city: str) -> dict:
    name = await users.set_city(ctx.session, ctx.deps, ctx.user, city)
    return {"status": "saved", "city": name, "timezone": ctx.user.timezone}


@tool(
    "update_profile",
    "Изменить имя или класс в профиле. Родитель может указать класс ребёнка.",
    {"name": _s("Как обращаться к пользователю."), "grade": _s("Класс, например 5А."), "child": CHILD_NAME},
)
async def update_profile(
    ctx: ToolContext, name: str | None = None, grade: str | None = None, child: str | None = None
) -> dict:
    target = ctx.user
    if grade and ctx.user.is_parent:
        target = await users.resolve_child(ctx.session, ctx.user, child)
    if grade:
        target.grade = users.normalize_grade(grade)
        grades.reset_student(target)
    if name:
        ctx.user.name = name.strip()[:64]
    return {"status": "saved", "name": ctx.user.name, "grade": target.grade}


@tool(
    "set_morning_digest",
    "Настроить утреннюю сводку (расписание, задания и погода на день): время или отключение.",
    {"time": _s("Время HH:MM."), "enabled": _b("false — отключить сводку.")},
)
async def set_morning_digest(ctx: ToolContext, time: str | None = None, enabled: bool = True) -> dict:
    if not enabled:
        ctx.user.digest_time = None
    else:
        ctx.user.digest_time = parse_time(time or ctx.user.digest_time or "07:30").strftime("%H:%M")
    return {"status": "saved", "digest_time": ctx.user.digest_time}


@tool(
    "get_reports",
    "Отчёт для родителя: выполненные и пропущенные задания, результаты контрольных вопросов.",
    {"child": CHILD_NAME, "days": _i("За сколько последних дней. По умолчанию 7.")},
    roles=PARENT,
)
async def get_reports(ctx: ToolContext, child: str | None = None, days: int = 7) -> dict:
    days = max(1, min(60, int(days)))
    if child:
        kids = [await users.resolve_child(ctx.session, ctx.user, child)]
    else:
        kids = await users.children(ctx.session, ctx.user.family_id)
    if not kids:
        raise UserError("В семье пока нет детей. Пригласите ребёнка командой /invite.")
    return {
        "reports": [
            reports.as_dict(await reports.build(ctx.session, ctx.deps, kid, days), ctx.tz) for kid in kids
        ]
    }


@tool(
    "reject_task_done",
    "Не засчитать выполнение: вернуть задание ребёнку на доработку. Звёзды за него снимаются, ребёнок получит уведомление.",
    {"occurrence_id": _i("Номер экземпляра задания."), "comment": _s("Что нужно доделать.")},
    required=("occurrence_id",),
    roles=PARENT,
)
async def reject_task_done(ctx: ToolContext, occurrence_id: int, comment: str | None = None) -> dict:
    occurrence = await tasks.reject_done(ctx.session, ctx.deps, ctx.user, int(occurrence_id), comment)
    return {"status": "returned", "task": _task_dict(ctx, occurrence)}


# --------------------------------------------------------------------------- звёзды и награды


def _rewards(items) -> list[dict]:  # noqa: ANN001
    return [{"reward_id": r.id, "title": r.title, "cost": r.cost} for r in items]


@tool(
    "get_stars",
    "Баланс звёзд, последние начисления и список наград, которые можно получить за звёзды.",
    {"child": CHILD_NAME},
)
async def get_stars(ctx: ToolContext, child: str | None = None) -> dict:
    if ctx.user.is_child or child:
        kids = [await users.resolve_child(ctx.session, ctx.user, child)]
    else:
        kids = await users.children(ctx.session, ctx.user.family_id)
    balances = []
    for kid in kids:
        recent = await stars.history(ctx.session, kid, 5)
        balances.append(
            {
                "child": kid.name,
                "stars": await stars.balance(ctx.session, kid),
                "recent": [{"amount": e.amount, "reason": e.reason} for e in recent],
            }
        )
    return {"balances": balances, "rewards": _rewards(await stars.rewards(ctx.session, ctx.user.family_id))}


@tool(
    "give_stars",
    "Вручную добавить ребёнку звёзды (бонус) или снять их (отрицательное число). Ребёнок получит уведомление.",
    {"amount": _i("Сколько звёзд: положительное — добавить, отрицательное — снять."), "reason": _s("За что."), "child": CHILD_NAME},
    required=("amount", "reason"),
    roles=PARENT,
)
async def give_stars(ctx: ToolContext, amount: int, reason: str, child: str | None = None) -> dict:
    kid = await users.resolve_child(ctx.session, ctx.user, child)
    total = await stars.give(ctx.session, ctx.deps, ctx.user, kid, int(amount), reason)
    return {"status": "saved", "child": kid.name, "stars_balance": total}


@tool(
    "add_reward",
    "Добавить награду, которую ребёнок может получить за звёзды.",
    {"title": _s("Название награды, например «поход в кино»."), "cost": _i("Цена в звёздах.")},
    required=("title", "cost"),
    roles=PARENT,
)
async def add_reward(ctx: ToolContext, title: str, cost: int) -> dict:
    reward = await stars.add_reward(ctx.session, ctx.user, title, int(cost))
    return {"status": "added", "reward_id": reward.id, "title": reward.title, "cost": reward.cost}


@tool(
    "remove_reward",
    "Убрать награду из списка. reward_id бери из get_stars.",
    {"reward_id": _i("Номер награды.")},
    required=("reward_id",),
    roles=PARENT,
)
async def remove_reward(ctx: ToolContext, reward_id: int) -> dict:
    reward = await stars.remove_reward(ctx.session, ctx.user, int(reward_id))
    return {"status": "removed", "title": reward.title}


@tool(
    "claim_reward",
    "Попросить награду за звёзды. Звёзды списываются сразу, родитель подтверждает выдачу. reward_id бери из get_stars.",
    {"reward_id": _i("Номер награды.")},
    required=("reward_id",),
    roles=CHILD,
)
async def claim_reward(ctx: ToolContext, reward_id: int) -> dict:
    request = await stars.claim(ctx.session, ctx.deps, ctx.user, int(reward_id))
    return {
        "status": "requested",
        "title": request.title,
        "cost": request.cost,
        "stars_balance": await stars.balance(ctx.session, ctx.user),
        "note": "Родителям отправлен запрос. Если они откажут, звёзды вернутся.",
    }


# --------------------------------------------------------------------------- оценки


@tool(
    "get_grades",
    "Оценки из электронного дневника: по предметам, средний балл и динамика (последние две недели против предыдущих).",
    {
        "subject": _s("Предмет по-русски. Без него — по всем."),
        "days": _i("За сколько последних дней. По умолчанию 28."),
        "child": CHILD_NAME,
    },
)
async def get_grades(ctx: ToolContext, subject: str | None = None, days: int = 28, child: str | None = None) -> dict:
    kid = await users.resolve_child(ctx.session, ctx.user, child)
    days = max(7, min(120, int(days)))
    entries = await grades.fetch(ctx.session, ctx.deps, kid, days, subject)
    return grades.as_dict(kid, grades.summarize(entries, ctx.today, days))


# --------------------------------------------------------------------------- вечерний сбор и отчёты по расписанию


@tool(
    "get_tomorrow_checklist",
    "Что завтра: уроки, события, что взять с собой (форма, альбом и т. п.), несделанная домашка и погода.",
    {"child": CHILD_NAME},
)
async def get_tomorrow_checklist(ctx: ToolContext, child: str | None = None) -> dict:
    kid = await users.resolve_child(ctx.session, ctx.user, child)
    text = await views.tomorrow_text(ctx.session, ctx.deps, kid, viewer=ctx.user)
    return {"checklist": text or "Завтра нет ни уроков, ни событий."}


@tool(
    "set_evening_reminder",
    "Настроить вечернее сообщение «что взять завтра»: время или отключение.",
    {"time": _s("Время HH:MM. По умолчанию 20:00."), "enabled": _b("false — отключить.")},
)
async def set_evening_reminder(ctx: ToolContext, time: str | None = None, enabled: bool = True) -> dict:
    if not enabled:
        ctx.user.evening_time = None
    else:
        ctx.user.evening_time = parse_time(time or ctx.user.evening_time or users.DEFAULT_EVENING).strftime("%H:%M")
    return {"status": "saved", "evening_time": ctx.user.evening_time}


@tool(
    "set_weekly_report",
    "Настроить воскресный отчёт об итогах недели ребёнка: время или отключение.",
    {"time": _s("Время HH:MM в воскресенье. По умолчанию 19:00."), "enabled": _b("false — отключить.")},
    roles=PARENT,
)
async def set_weekly_report(ctx: ToolContext, time: str | None = None, enabled: bool = True) -> dict:
    if not enabled:
        ctx.user.weekly_time = None
    else:
        ctx.user.weekly_time = parse_time(time or ctx.user.weekly_time or users.DEFAULT_WEEKLY).strftime("%H:%M")
    return {"status": "saved", "weekly_time": ctx.user.weekly_time}


# --------------------------------------------------------------------------- подготовка к контрольной


async def _prep_dict(ctx: ToolContext, item, kid: User) -> dict:  # noqa: ANN001
    state = await prep.progress(ctx.session, ctx.deps, item, kid)
    return {
        "prep_id": item.id,
        "topic": item.topic,
        "subject": item.subject,
        "test_date": item.test_date.isoformat(),
        "days_left": state.days_left,
        "practice_time": item.practice_time,
        "practices_done": state.sessions,
        "last_mark": state.last_mark,
    }


@tool(
    "plan_test_prep",
    "Запланировать подготовку к контрольной: ежедневные напоминания до даты и занятия с вопросами по теме.",
    {
        "topic": _s("Тема контрольной."),
        "test_date": _s(DATE + " День контрольной."),
        "subject": _s("Предмет, если понятен."),
        "time": _s("Во сколько напоминать о занятии, HH:MM. По умолчанию 17:00."),
        "child": CHILD_NAME,
    },
    required=("topic", "test_date"),
)
async def plan_test_prep(
    ctx: ToolContext, topic: str, test_date: str, subject: str | None = None, time: str | None = None, child: str | None = None
) -> dict:
    kid = await users.resolve_child(ctx.session, ctx.user, child)
    item, days = await prep.create(
        ctx.session, ctx.deps, ctx.user, kid, topic, parse_date(test_date, ctx.today), subject, time
    )
    return {
        "status": "planned",
        **await _prep_dict(ctx, item, kid),
        "practice_days": [day.isoformat() for day in days],
        "note": "Каждый день придёт напоминание. Начать можно сразу — через start_prep_practice.",
    }


@tool("get_test_preps", "Идущие подготовки к контрольным и прогресс по ним.", {"child": CHILD_NAME})
async def get_test_preps(ctx: ToolContext, child: str | None = None) -> dict:
    kid = await users.resolve_child(ctx.session, ctx.user, child)
    items = await prep.active(ctx.session, ctx.deps, kid)
    return {"preps": [await _prep_dict(ctx, item, kid) for item in items]}


@tool(
    "start_prep_practice",
    "Начать занятие по подготовке к контрольной: возвращает новые вопросы, в первую очередь по прошлым ошибкам. "
    "Задай их ребёнку дословно, ответы проверь через evaluate_control_answers с полученным session_id.",
    {"prep_id": _i("Номер подготовки."), "count": _i("Сколько вопросов, от 2 до 5.")},
    required=("prep_id",),
    roles=CHILD,
)
async def start_prep_practice(ctx: ToolContext, prep_id: int, count: int | None = None) -> dict:
    hw = await prep.practice(ctx.session, ctx.deps, ctx.user, int(prep_id), count)
    return {
        "session_id": hw.id,
        "topic": hw.topic,
        "questions": [q["question"] for q in hw.questions],
        "note": "Эталонные ответы ребёнку не показывай.",
    }


@tool(
    "cancel_test_prep",
    "Отменить подготовку к контрольной вместе с напоминаниями.",
    {"prep_id": _i("Номер подготовки.")},
    required=("prep_id",),
)
async def cancel_test_prep(ctx: ToolContext, prep_id: int) -> dict:
    item = await prep.cancel(ctx.session, ctx.deps, ctx.user, int(prep_id))
    return {"status": "cancelled", "topic": item.topic}


# --------------------------------------------------------------------------- отметки «я в школе / дома»


@tool(
    "check_in",
    "Отметить, где сейчас ребёнок: в школе, дома или в пути домой. Родители получат уведомление. "
    "Для дороги домой передай eta_minutes — через сколько минут он будет дома; если ребёнок не сказал, спроси. "
    "Если к этому времени он не отметится дома, бот предупредит родителей.",
    {
        "place": _s("Где ребёнок.", enum=["school", "home", "on_the_way"]),
        "eta_minutes": _i("Только для on_the_way: через сколько минут ребёнок будет дома."),
    },
    required=("place",),
    roles=CHILD,
)
async def check_in(ctx: ToolContext, place: str, eta_minutes: int | None = None) -> dict:
    entry = await checkins.add(ctx.session, ctx.deps, ctx.user, place, eta_minutes)
    result = {"status": "saved", "place": checkins.LABELS[entry.place], "parents_notified": True}
    if entry.expected_at:
        result["expected_home_at"] = iso_local(entry.expected_at, ctx.tz)
        result["note"] = "Напомни ребёнку отметиться, когда придёт: иначе родители получат предупреждение."
    return result


@tool(
    "extend_trip_home",
    "Ребёнок в пути домой задерживается: сдвинуть ожидаемое время прихода и сообщить родителям.",
    {"minutes": _i("На сколько минут позже он придёт.")},
    required=("minutes",),
    roles=CHILD,
)
async def extend_trip_home(ctx: ToolContext, minutes: int) -> dict:
    trip = await checkins.extend(ctx.session, ctx.deps, ctx.user, int(minutes))
    return {"status": "saved", "expected_home_at": iso_local(trip.expected_at, ctx.tz), "parents_notified": True}


@tool("get_last_checkin", "Последняя отметка ребёнка: где он и когда отметился.", {"child": CHILD_NAME}, roles=PARENT)
async def get_last_checkin(ctx: ToolContext, child: str | None = None) -> dict:
    kid = await users.resolve_child(ctx.session, ctx.user, child)
    entry = await checkins.last(ctx.session, kid)
    if entry is None:
        return {"child": kid.name, "checkin": None}
    result = {"child": kid.name, "place": checkins.LABELS[entry.place], "at": iso_local(entry.created_at, ctx.tz)}
    if entry.expected_at and not entry.closed:
        result["expected_home_at"] = iso_local(entry.expected_at, ctx.tz)
        result["overdue"] = entry.alerted_at is not None
    return result


__all__ = ["REGISTRY", "ToolContext", "execute", "schemas_for"]
