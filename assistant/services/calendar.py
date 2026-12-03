"""Календари семьи: школьный (у каждого ребёнка свой) и семейный.

Источники событий:
  * Google Календарь, если он привязан (см. google_accounts);
  * встроенный календарь в базе — пока Google не привязан;
  * уроки из электронного дневника — подмешиваются к школьному календарю при чтении
    и доступны только для чтения.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from assistant.db.models import (
    APPROVAL_APPROVED,
    APPROVAL_PENDING,
    APPROVAL_REJECTED,
    CAL_FAMILY,
    CAL_SCHOOL,
    Approval,
    CalendarBinding,
    CalendarEvent,
    EventRef,
    Reminder,
    User,
)
from assistant.deps import Deps
from assistant.integrations.diary import DiaryError
from assistant.integrations.google import (
    GoogleAuthError,
    GoogleError,
    calendar_path,
    event_path,
)
from assistant.services import google_accounts, reminders, users
from assistant.services.users import UserError
from assistant.timeutil import (
    fmt_datetime,
    get_tz,
    local_today,
    parse_time,
    to_local,
    to_utc,
)

LABELS = {CAL_SCHOOL: "Школьный", CAL_FAMILY: "Семейный"}
PROVIDER_LOCAL = "local"
PROVIDER_GOOGLE = "google"
SOURCE_DIARY = "diary"
_PRIVATE_KEY = "assistant_user_id"


@dataclass
class Event:
    calendar: str
    title: str
    start: dt.datetime  # наивный UTC
    end: dt.datetime
    source: str = PROVIDER_LOCAL
    external_id: str | None = None
    ref_id: int | None = None  # короткий номер для инструментов; у уроков из дневника его нет
    all_day: bool = False
    created_by: int | None = None
    child_id: int | None = None
    child_name: str | None = None
    # События и уроки, с которыми это событие пересекается по времени (заполняется при создании и переносе).
    conflicts: list[Event] = field(default_factory=list)

    @property
    def label(self) -> str:
        return LABELS[self.calendar]


@dataclass
class EventList:
    events: list[Event] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


@dataclass
class ChangeResult:
    status: str  # "done" или "pending_approval"
    event: Event


# --------------------------------------------------------------------------- провайдеры


class _LocalCalendar:
    provider = PROVIDER_LOCAL

    def __init__(self, session: AsyncSession, family_id: int, kind: str, child: User | None) -> None:
        self._session = session
        self._family_id = family_id
        self._kind = kind
        self._child = child

    def _event(self, row: CalendarEvent) -> Event:
        return Event(
            calendar=self._kind,
            title=row.title,
            start=row.start_at,
            end=row.end_at,
            source=PROVIDER_LOCAL,
            external_id=str(row.id),
            created_by=row.created_by,
        )

    async def _row(self, external_id: str) -> CalendarEvent:
        row = await self._session.get(CalendarEvent, int(external_id))
        if row is None or row.family_id != self._family_id:
            raise UserError("Событие не найдено: возможно, его уже отменили.")
        return row

    async def list(self, start: dt.datetime, end: dt.datetime) -> list[Event]:
        child_id = self._child.id if self._child else None
        query = select(CalendarEvent).where(
            CalendarEvent.family_id == self._family_id,
            CalendarEvent.calendar == self._kind,
            CalendarEvent.start_at < end,
            CalendarEvent.end_at > start,
            CalendarEvent.child_id.is_(None) if child_id is None else CalendarEvent.child_id == child_id,
        )
        return [self._event(row) for row in await self._session.scalars(query)]

    async def get(self, external_id: str) -> Event:
        return self._event(await self._row(external_id))

    async def create(self, title: str, start: dt.datetime, end: dt.datetime, created_by: int) -> Event:
        row = CalendarEvent(
            family_id=self._family_id,
            calendar=self._kind,
            child_id=self._child.id if self._child else None,
            title=title,
            start_at=start,
            end_at=end,
            created_by=created_by,
        )
        self._session.add(row)
        await self._session.flush()
        return self._event(row)

    async def move(self, external_id: str, start: dt.datetime, end: dt.datetime) -> Event:
        row = await self._row(external_id)
        row.start_at, row.end_at = start, end
        return self._event(row)

    async def delete(self, external_id: str) -> None:
        await self._session.delete(await self._row(external_id))
        await self._session.flush()


class _GoogleCalendar:
    provider = PROVIDER_GOOGLE

    def __init__(self, session: AsyncSession, deps: Deps, binding: CalendarBinding, tz) -> None:  # noqa: ANN001
        self._session = session
        self._deps = deps
        self._binding = binding
        self._tz = tz

    async def _call(self, method: str, path: str, **kwargs) -> dict:
        return await google_accounts.call(self._session, self._deps, self._binding.account, method, path, **kwargs)

    def _event(self, item: dict) -> Event | None:
        if item.get("status") == "cancelled" or "start" not in item:
            return None
        start, end = item["start"], item.get("end", item["start"])
        all_day = "dateTime" not in start
        if all_day:
            begin = to_utc(dt.datetime.combine(dt.date.fromisoformat(start["date"]), dt.time.min), self._tz)
            finish = to_utc(dt.datetime.combine(dt.date.fromisoformat(end["date"]), dt.time.min), self._tz)
        else:
            begin = to_utc(dt.datetime.fromisoformat(start["dateTime"]), self._tz)
            finish = to_utc(dt.datetime.fromisoformat(end["dateTime"]), self._tz)
        author = item.get("extendedProperties", {}).get("private", {}).get(_PRIVATE_KEY)
        return Event(
            calendar=self._binding.kind,
            title=item.get("summary") or "(без названия)",
            start=begin,
            end=finish,
            source=PROVIDER_GOOGLE,
            external_id=item["id"],
            all_day=all_day,
            created_by=int(author) if author and str(author).isdigit() else None,
        )

    def _when(self, moment: dt.datetime) -> dict:
        return {"dateTime": to_local(moment, self._tz).isoformat(), "timeZone": self._tz.key}

    async def list(self, start: dt.datetime, end: dt.datetime) -> list[Event]:
        data = await self._call(
            "GET",
            calendar_path(self._binding.google_calendar_id, "/events"),
            params={
                "timeMin": start.isoformat() + "Z",
                "timeMax": end.isoformat() + "Z",
                "singleEvents": "true",
                "orderBy": "startTime",
                "maxResults": 250,
            },
        )
        events = (self._event(item) for item in data.get("items", []))
        return [e for e in events if e is not None]

    async def get(self, external_id: str) -> Event:
        item = await self._call("GET", event_path(self._binding.google_calendar_id, external_id))
        event = self._event(item)
        if event is None:
            raise UserError("Событие не найдено: возможно, его уже отменили.")
        return event

    async def create(self, title: str, start: dt.datetime, end: dt.datetime, created_by: int) -> Event:
        item = await self._call(
            "POST",
            calendar_path(self._binding.google_calendar_id, "/events"),
            json={
                "summary": title,
                "start": self._when(start),
                "end": self._when(end),
                "extendedProperties": {"private": {_PRIVATE_KEY: str(created_by)}},
            },
        )
        return self._event(item)

    async def move(self, external_id: str, start: dt.datetime, end: dt.datetime) -> Event:
        item = await self._call(
            "PATCH",
            event_path(self._binding.google_calendar_id, external_id),
            json={"start": self._when(start), "end": self._when(end)},
        )
        return self._event(item)

    async def delete(self, external_id: str) -> None:
        await self._call("DELETE", event_path(self._binding.google_calendar_id, external_id))


# --------------------------------------------------------------------------- вспомогательное


def _tz(user: User, deps: Deps):
    return get_tz(user.timezone, deps.settings.default_timezone)


async def _provider(session: AsyncSession, deps: Deps, user: User, kind: str, child: User | None):
    binding = await google_accounts.find_binding(session, user.family_id, kind, child.id if child else None)
    if binding is not None:
        return _GoogleCalendar(session, deps, binding, _tz(child or user, deps))
    return _LocalCalendar(session, user.family_id, kind, child)


async def _assign_ref(session: AsyncSession, family_id: int, event: Event) -> None:
    query = select(EventRef).where(
        EventRef.family_id == family_id,
        EventRef.calendar == event.calendar,
        EventRef.provider == event.source,
        EventRef.external_id == event.external_id,
        EventRef.child_id.is_(None) if event.child_id is None else EventRef.child_id == event.child_id,
    )
    ref = await session.scalar(query)
    if ref is None:
        ref = EventRef(
            family_id=family_id,
            calendar=event.calendar,
            child_id=event.child_id,
            provider=event.source,
            external_id=event.external_id,
        )
        session.add(ref)
        await session.flush()
    event.ref_id = ref.id


async def _targets(
    session: AsyncSession, user: User, calendars: list[str] | None, child: str | None
) -> list[tuple[str, User | None]]:
    kinds = calendars or [CAL_SCHOOL, CAL_FAMILY]
    unknown = [k for k in kinds if k not in LABELS]
    if unknown:
        raise UserError(f"Неизвестный календарь: {unknown[0]}. Есть school и family.")
    targets: list[tuple[str, User | None]] = []
    if CAL_SCHOOL in kinds:
        if user.is_child:
            targets.append((CAL_SCHOOL, user))
        elif child:
            targets.append((CAL_SCHOOL, await users.resolve_child(session, user, child)))
        else:
            targets.extend((CAL_SCHOOL, kid) for kid in await users.children(session, user.family_id))
    if CAL_FAMILY in kinds:
        targets.append((CAL_FAMILY, None))
    return targets


async def _lessons(deps: Deps, child: User, start: dt.datetime, end: dt.datetime) -> list[Event]:
    tz = _tz(child, deps)
    first = to_local(start, tz).date()
    last = to_local(end - dt.timedelta(seconds=1), tz).date()
    events = []
    for lesson in await deps.diary.schedule(child.grade, first, last):
        day = dt.date.fromisoformat(lesson["date"])
        begin = to_utc(dt.datetime.combine(day, parse_time(lesson["start"])), tz)
        finish = to_utc(dt.datetime.combine(day, parse_time(lesson["end"])), tz)
        if begin < end and finish > start:
            title = lesson["subject"] + (f" (каб. {lesson['room']})" if lesson.get("room") else "")
            events.append(Event(calendar=CAL_SCHOOL, title=title, start=begin, end=finish, source=SOURCE_DIARY))
    return events


# --------------------------------------------------------------------------- чтение


async def get_events(
    session: AsyncSession,
    deps: Deps,
    user: User,
    start: dt.datetime,
    end: dt.datetime,
    calendars: list[str] | None = None,
    child: str | None = None,
    with_lessons: bool = True,
    targets: list[tuple[str, User | None]] | None = None,
) -> EventList:
    """События из выбранных календарей, отсортированные по времени, с пометкой календаря."""
    result = EventList()
    for kind, owner in targets if targets is not None else await _targets(session, user, calendars, child):
        found: list[Event] = []
        try:
            provider = await _provider(session, deps, user, kind, owner)
            found = await provider.list(start, end)
        except GoogleAuthError:
            result.warnings.append(
                f"{LABELS[kind]} календарь Google отключился — подключите его заново командой /google."
            )
        except GoogleError as exc:
            result.warnings.append(f"{LABELS[kind]} календарь: {exc}")
        if owner is not None and owner.grade and with_lessons:
            try:
                found.extend(await _lessons(deps, owner, start, end))
            except DiaryError as exc:
                result.warnings.append(f"Уроки из дневника не загрузились: {exc}")
        for event in found:
            if owner is not None:
                event.child_id, event.child_name = owner.id, owner.name
            if event.source != SOURCE_DIARY:
                await _assign_ref(session, user.family_id, event)
        result.events.extend(found)
    result.events.sort(key=lambda e: (e.start, e.end, e.title))
    result.warnings = list(dict.fromkeys(result.warnings))
    return result


async def events_for_day(
    session: AsyncSession, deps: Deps, user: User, day: dt.date, days: int = 1
) -> EventList:
    tz = _tz(user, deps)
    start = to_utc(dt.datetime.combine(day, dt.time.min), tz)
    end = to_utc(dt.datetime.combine(day + dt.timedelta(days=days), dt.time.min), tz)
    return await get_events(session, deps, user, start, end)


async def find_conflicts(
    session: AsyncSession,
    deps: Deps,
    user: User,
    kind: str,
    owner: User | None,
    start: dt.datetime,
    end: dt.datetime,
    exclude_ref: int | None = None,
) -> list[Event]:
    """События и уроки, которые пересекаются по времени с интервалом [start, end).

    Для события в школьном календаре ребёнка проверяются его уроки, его события и семейный календарь.
    Для семейного события — семейный календарь и школьные календари детей.
    """
    if kind == CAL_SCHOOL:
        targets: list[tuple[str, User | None]] = [(CAL_SCHOOL, owner), (CAL_FAMILY, None)]
    else:
        kids = [user] if user.is_child else await users.children(session, user.family_id)
        targets = [(CAL_FAMILY, None)] + [(CAL_SCHOOL, kid) for kid in kids]
    listing = await get_events(session, deps, user, start, end, targets=targets)
    return [
        event
        for event in listing.events
        if not event.all_day and (exclude_ref is None or event.ref_id != exclude_ref)
    ]


def conflicts_text(conflicts: list[Event], tz, show_child: bool = False) -> str:  # noqa: ANN001
    return "; ".join(
        f"{event.title} {to_local(event.start, tz):%H:%M}–{to_local(event.end, tz):%H:%M} "
        f"[{event.label}{' · ' + event.child_name if show_child and event.child_name else ''}]"
        for event in conflicts[:5]
    )


# --------------------------------------------------------------------------- запись


async def create_event(
    session: AsyncSession,
    deps: Deps,
    user: User,
    calendar: str,
    title: str,
    start: dt.datetime,
    end: dt.datetime | None = None,
    child: str | None = None,
) -> Event:
    if calendar not in LABELS:
        raise UserError("Календарь должен быть school (школьный) или family (семейный).")
    end = end or start + dt.timedelta(hours=1)
    if end <= start:
        raise UserError("Событие должно заканчиваться позже, чем начинается.")
    owner = await users.resolve_child(session, user, child) if calendar == CAL_SCHOOL else None
    provider = await _provider(session, deps, user, calendar, owner)
    try:
        event = await provider.create(title.strip(), start, end, user.id)
    except GoogleError as exc:
        raise UserError(_google_message(exc)) from exc
    if owner is not None:
        event.child_id, event.child_name = owner.id, owner.name
    await _assign_ref(session, user.family_id, event)
    event.conflicts = await find_conflicts(session, deps, user, calendar, owner, start, end, exclude_ref=event.ref_id)
    await _announce(session, deps, user, owner, "добавил(а)", event)
    return event


def _google_message(exc: GoogleError) -> str:
    if isinstance(exc, GoogleAuthError):
        return "Google Календарь отключился — подключите его заново командой /google."
    return str(exc)


def _when(moment: dt.datetime, tz, deps: Deps) -> str:  # noqa: ANN001
    """«сегодня в 17:00», «завтра в 9:00» или полная дата — в часовом поясе получателя."""
    return fmt_datetime(moment, tz, local_today(deps.now(), tz))


def _describe(event: Event, tz, deps: Deps) -> str:  # noqa: ANN001
    return f"«{event.title}» {_when(event.start, tz, deps)} [{event.label}]"


async def _announce(
    session: AsyncSession, deps: Deps, actor: User, owner: User | None, verb: str, event: Event
) -> None:
    """Сообщает об изменении календаря остальным: родителям — о действиях ребёнка, ребёнку — о его календаре."""
    recipients: dict[int, User] = {}
    if actor.is_child:
        for parent in await users.parents_of(session, actor):
            recipients[parent.id] = parent
    elif owner is not None:
        recipients[owner.id] = owner
    for recipient in recipients.values():
        text = f"📅 {actor.name} {verb} событие: {_describe(event, _tz(recipient, deps), deps)}"
        await deps.notifier.send(session, recipient, text, kind="calendar")


async def _load(session: AsyncSession, deps: Deps, user: User, ref_id: int):
    ref = await session.get(EventRef, ref_id)
    if ref is None or ref.family_id != user.family_id:
        raise UserError("Событие не найдено. Сначала запросите список событий.")
    owner = await session.get(User, ref.child_id) if ref.child_id else None
    if user.is_child and owner is not None and owner.id != user.id:
        raise UserError("Это событие из чужого календаря.")
    if ref.provider == PROVIDER_GOOGLE:
        provider = await _provider(session, deps, user, ref.calendar, owner)
        if provider.provider != PROVIDER_GOOGLE:
            raise UserError("Google Календарь больше не привязан, событие недоступно.")
    else:
        provider = _LocalCalendar(session, user.family_id, ref.calendar, owner)
    try:
        event = await provider.get(ref.external_id)
    except GoogleError as exc:
        raise UserError(_google_message(exc)) from exc
    event.ref_id = ref.id
    if owner is not None:
        event.child_id, event.child_name = owner.id, owner.name
    return provider, event, owner


async def change_event(
    session: AsyncSession,
    deps: Deps,
    user: User,
    ref_id: int,
    action: str,
    new_start: dt.datetime | None = None,
    new_end: dt.datetime | None = None,
) -> ChangeResult:
    """Перенос (action="move") или отмена (action="cancel") события.

    Ребёнок свободно меняет только события, которые создал сам; для остальных
    бот запрашивает подтверждение у родителя.
    """
    provider, event, owner = await _load(session, deps, user, ref_id)
    if action == "move":
        if new_start is None:
            raise UserError("Укажите новое время события.")
        new_end = new_end or new_start + (event.end - event.start)
        if new_end <= new_start:
            raise UserError("Событие должно заканчиваться позже, чем начинается.")
    elif action != "cancel":
        raise UserError("Действие должно быть move или cancel.")

    conflicts: list[Event] = []
    if action == "move":
        conflicts = await find_conflicts(session, deps, user, event.calendar, owner, new_start, new_end, exclude_ref=ref_id)

    parents = await users.parents_of(session, user) if user.is_child else []
    if user.is_child and event.created_by != user.id and parents:
        approval = Approval(
            family_id=user.family_id,
            requester_id=user.id,
            kind=f"event_{action}",
            payload={
                "ref_id": ref_id,
                "title": event.title,
                "new_start": new_start.isoformat() if new_start else None,
                "new_end": new_end.isoformat() if new_end else None,
            },
        )
        session.add(approval)
        await session.flush()
        for parent in parents:
            tz = _tz(parent, deps)
            if action == "move":
                ask = (
                    f"🔁 {user.name} просит перенести {_describe(event, tz, deps)} "
                    f"на {_when(new_start, tz, deps)}."
                )
            else:
                ask = f"🚫 {user.name} просит отменить {_describe(event, tz, deps)}."
            if conflicts:
                ask += f"\n⚠️ В новое время уже есть: {conflicts_text(conflicts, tz)}."
            await deps.notifier.send(
                session,
                parent,
                ask,
                kind="approval_request",
                buttons=[[("✅ Разрешить", f"appr:{approval.id}:y"), ("❌ Отклонить", f"appr:{approval.id}:n")]],
            )
        event.conflicts = conflicts
        return ChangeResult("pending_approval", event)

    event = await _apply(provider, event, action, new_start, new_end)
    event.conflicts = conflicts
    verb = "перенёс(ла)" if action == "move" else "отменил(а)"
    await _announce(session, deps, user, owner, verb, event)
    return ChangeResult("done", event)


async def _apply(provider, event: Event, action: str, new_start, new_end) -> Event:  # noqa: ANN001
    try:
        if action == "cancel":
            await provider.delete(event.external_id)
            return event
        moved = await provider.move(event.external_id, new_start, new_end)
    except GoogleError as exc:
        raise UserError(_google_message(exc)) from exc
    moved.ref_id, moved.child_id, moved.child_name = event.ref_id, event.child_id, event.child_name
    return moved


async def decide_approval(session: AsyncSession, deps: Deps, parent: User, approval_id: int, approve: bool) -> Approval:
    if not parent.is_parent:
        raise UserError("Подтверждать изменения может только родитель.")
    approval = await session.get(Approval, approval_id)
    if approval is None or approval.family_id != parent.family_id:
        raise UserError("Запрос не найден.")
    if approval.status != APPROVAL_PENDING:
        raise UserError("По этому запросу уже принято решение.")
    requester = await session.get(User, approval.requester_id)
    payload = approval.payload
    action = approval.kind.removeprefix("event_")
    tz = _tz(requester, deps)

    if approve:
        provider, event, _owner = await _load(session, deps, parent, payload["ref_id"])
        new_start = dt.datetime.fromisoformat(payload["new_start"]) if payload.get("new_start") else None
        new_end = dt.datetime.fromisoformat(payload["new_end"]) if payload.get("new_end") else None
        await _apply(provider, event, action, new_start, new_end)
        if action == "move":
            text = f"✅ {parent.name} разрешил(а) перенести «{payload['title']}» на {_when(new_start, tz, deps)}."
        else:
            text = f"✅ {parent.name} разрешил(а) отменить «{payload['title']}»."
    else:
        what = "перенос" if action == "move" else "отмену"
        text = f"❌ {parent.name} не разрешил(а) {what} события «{payload['title']}»."

    approval.status = APPROVAL_APPROVED if approve else APPROVAL_REJECTED
    approval.decided_by = parent.id
    approval.decided_at = deps.now()
    await deps.notifier.send(session, requester, text, kind="approval_result")
    return approval


# --------------------------------------------------------------------------- напоминания о событиях


async def sync_event_reminders(session: AsyncSession, deps: Deps, horizon_hours: int = 3) -> None:
    """Создаёт напоминания за N минут до ближайших событий и снимает их для отменённых и перенесённых."""
    now = deps.now()
    horizon = now + dt.timedelta(hours=horizon_hours)
    lead = dt.timedelta(minutes=deps.settings.event_reminder_minutes)
    everyone = list(await session.scalars(select(User).order_by(User.id)))

    for user in everyone:
        tz = _tz(user, deps)
        calendars = None if user.is_child else [CAL_FAMILY]
        listing = await get_events(session, deps, user, now, horizon + lead, calendars, with_lessons=False)
        if listing.warnings:
            continue  # календарь временно недоступен — ничего не трогаем
        wanted: dict[str, Event] = {
            f"event:{e.ref_id}:{e.start.isoformat()}": e for e in listing.events if not e.all_day and e.start > now
        }
        existing = list(
            await session.scalars(
                select(Reminder).where(Reminder.user_id == user.id, Reminder.kind == "event", Reminder.fire_at >= now - lead)
            )
        )
        known = {r.ref for r in existing}
        for stale in existing:
            if stale.status == "scheduled" and stale.ref not in wanted:
                stale.status = "cancelled"
        for ref, event in wanted.items():
            fire_at = event.start - lead
            if ref in known or fire_at <= now:
                continue
            local = to_local(event.start, tz)
            await reminders.create(
                session,
                user_id=user.id,
                text=f"🔔 Через {deps.settings.event_reminder_minutes} мин: {event.title} в {local:%H:%M} [{event.label}]",
                fire_at=fire_at,
                kind="event",
                ref=ref,
            )
        await session.commit()  # по одному пользователю: запросы к Google идут без блокировки базы


# --------------------------------------------------------------------------- вывод


def format_events(events: list[Event], tz, show_child: bool = False) -> str:  # noqa: ANN001
    lines = []
    for event in events:
        if event.all_day:
            when = "весь день  "
        else:
            when = f"{to_local(event.start, tz):%H:%M}–{to_local(event.end, tz):%H:%M}"
        owner = f" · {event.child_name}" if show_child and event.child_name else ""
        lines.append(f"{when}  {event.title} [{event.label}{owner}]")
    return "\n".join(lines)


def format_days(events: list[Event], tz, first: dt.date, days: int, show_child: bool = False) -> str:  # noqa: ANN001
    """Расписание по дням для /schedule."""
    from assistant.timeutil import fmt_date

    blocks = []
    for offset in range(days):
        day = first + dt.timedelta(days=offset)
        todays = [e for e in events if to_local(e.start, tz).date() == day]
        body = format_events(todays, tz, show_child) if todays else "— событий нет"
        blocks.append(f"📅 {fmt_date(day).capitalize()}\n{body}")
    return "\n\n".join(blocks)


def to_dict(event: Event, tz, viewer: User) -> dict:  # noqa: ANN001
    """Представление события для LLM (время — местное)."""
    data = {
        "event_id": event.ref_id,
        "calendar": event.calendar,
        "calendar_label": event.label,
        "title": event.title,
        "start": to_local(event.start, tz).strftime("%Y-%m-%dT%H:%M"),
        "end": to_local(event.end, tz).strftime("%Y-%m-%dT%H:%M"),
        "kind": "lesson" if event.source == SOURCE_DIARY else "event",
    }
    if event.all_day:
        data["all_day"] = True
    if event.child_name and viewer.is_parent:
        data["child"] = event.child_name
    if event.source != SOURCE_DIARY:
        data["created_by_me"] = event.created_by == viewer.id
    return data


def today_of(user: User, deps: Deps) -> dt.date:
    return local_today(deps.now(), _tz(user, deps))
