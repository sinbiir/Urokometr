import datetime as dt
from urllib.parse import parse_qsl

import httpx
import pytest
from sqlalchemy import select

from assistant.db.models import (
    APPROVAL_REJECTED,
    CAL_FAMILY,
    CalendarEvent,
    GoogleAccount,
    Reminder,
)
from assistant.integrations.google import GoogleAuthError, GoogleClient
from assistant.llm import tools
from assistant.services import calendar, google_accounts, reminders
from assistant.services.users import UserError
from tests.conftest import NOW, texts_for

FAMILY_CALENDAR = "family123@group.calendar.google.com"


def test_oauth_requests_only_required_calendar_scopes(settings):
    from urllib.parse import urlsplit

    client = GoogleClient(settings, None)
    params = dict(parse_qsl(urlsplit(client.auth_url("test-state")).query))
    assert set(params["scope"].split()) == {
        "https://www.googleapis.com/auth/calendar.app.created",
        "https://www.googleapis.com/auth/calendar.calendarlist.readonly",
        "https://www.googleapis.com/auth/calendar.events",
    }
    assert params["redirect_uri"] == "https://example.test/oauth/google/callback"
    assert params["state"] == "test-state"
    assert params["access_type"] == "offline"


class FakeGoogle:
    """Минимальная имитация OAuth-сервера и Calendar API Google."""

    def __init__(self) -> None:
        self.calendars = {"mom@example.com": {"summary": "Мама", "primary": True}, FAMILY_CALENDAR: {"summary": "Семья"}}
        self.events: dict[str, dict[str, dict]] = {cid: {} for cid in self.calendars}
        self.token_requests: list[dict] = []
        self.refresh_valid = True
        self._counter = 0

    def add_event(self, calendar_id: str, summary: str, start: str, end: str, **extra) -> str:
        self._counter += 1
        event_id = f"evt{self._counter}"
        self.events[calendar_id][event_id] = {
            "id": event_id, "summary": summary, "status": "confirmed",
            "start": {"dateTime": start}, "end": {"dateTime": end}, **extra,
        }
        return event_id

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.host == "oauth2.googleapis.com":
            form = dict(parse_qsl(request.content.decode()))
            self.token_requests.append(form)
            if form["grant_type"] == "authorization_code":
                return httpx.Response(200, json={"access_token": "at-1", "refresh_token": "rt-1", "expires_in": 3600})
            if not self.refresh_valid:
                return httpx.Response(400, json={"error": "invalid_grant"})
            return httpx.Response(200, json={"access_token": "at-2", "expires_in": 3600})

        assert request.headers["Authorization"] in ("Bearer at-1", "Bearer at-2")
        parts = request.url.path.removeprefix("/calendar/v3").strip("/").split("/")
        if parts == ["users", "me", "calendarList"]:
            items = [{"id": cid, **meta} for cid, meta in self.calendars.items()]
            return httpx.Response(200, json={"items": items})
        events = self.events[parts[1]]
        if len(parts) == 3 and request.method == "GET":
            low = dt.datetime.fromisoformat(request.url.params["timeMin"].replace("Z", "+00:00"))
            high = dt.datetime.fromisoformat(request.url.params["timeMax"].replace("Z", "+00:00"))
            found = [e for e in events.values() if low <= dt.datetime.fromisoformat(e["start"]["dateTime"]) < high]
            return httpx.Response(200, json={"items": sorted(found, key=lambda e: e["start"]["dateTime"])})
        if len(parts) == 3 and request.method == "POST":
            body = __import__("json").loads(request.content)
            event_id = self.add_event(parts[1], body["summary"], body["start"]["dateTime"], body["end"]["dateTime"])
            events[event_id].update(body, id=event_id)
            return httpx.Response(200, json=events[event_id])
        event = events.get(parts[3])
        if event is None:
            return httpx.Response(404, json={"error": {"message": "Not Found"}})
        if request.method == "PATCH":
            event.update(__import__("json").loads(request.content))
        if request.method == "DELETE":
            del events[parts[3]]
            return httpx.Response(204)
        return httpx.Response(200, json=event)


@pytest.fixture
def google(deps) -> FakeGoogle:
    fake = FakeGoogle()
    deps.google = GoogleClient(deps.settings, httpx.AsyncClient(transport=httpx.MockTransport(fake)))
    return fake


async def connect(session, deps, user) -> GoogleAccount:
    state = await google_accounts.create_state(session, deps, user)
    assert (await google_accounts.consume_state(session, deps, state)).id == user.id
    assert await google_accounts.consume_state(session, deps, state) is None  # одноразовый
    return await google_accounts.connect(session, deps, user, "auth-code")


# ----------------------------------------------------------------------------- встроенный календарь


async def test_child_moves_own_event_freely(session, deps, family):
    parent, child = family
    event = await calendar.create_event(session, deps, child, "school", "Рисование", NOW + dt.timedelta(hours=27))
    assert "Петя добавил(а) событие: «Рисование»" in texts_for(deps, parent)[-1]

    result = await calendar.change_event(session, deps, child, event.ref_id, "move", NOW + dt.timedelta(hours=28))
    assert result.status == "done"
    assert result.event.start == NOW + dt.timedelta(hours=28)
    assert result.event.end - result.event.start == dt.timedelta(hours=1)  # длительность сохранилась


async def test_child_needs_parent_approval_for_parents_event(session, deps, family):
    parent, child = family
    event = await calendar.create_event(session, deps, parent, "school", "Бассейн", NOW + dt.timedelta(hours=5))
    assert "Мама добавил(а) событие: «Бассейн» сегодня в 17:00 [Школьный]" in texts_for(deps, child)[-1]

    result = await calendar.change_event(session, deps, child, event.ref_id, "cancel")
    assert result.status == "pending_approval"
    request = [m for m in deps.notifier.sent if m.tg_id == parent.tg_id][-1]
    assert "Петя просит отменить «Бассейн»" in request.text
    approval_id = int(request.buttons[0][0][1].split(":")[1])
    assert await session.scalar(select(CalendarEvent)) is not None  # событие пока на месте

    with pytest.raises(UserError):
        await calendar.decide_approval(session, deps, child, approval_id, True)

    approval = await calendar.decide_approval(session, deps, parent, approval_id, False)
    assert approval.status == APPROVAL_REJECTED
    assert "не разрешил(а) отмену события «Бассейн»" in texts_for(deps, child)[-1]
    assert await session.scalar(select(CalendarEvent)) is not None

    # повторный запрос — теперь перенос, родитель соглашается
    result = await calendar.change_event(session, deps, child, event.ref_id, "move", NOW + dt.timedelta(hours=6))
    approval_id = int([m for m in deps.notifier.sent if m.tg_id == parent.tg_id][-1].buttons[0][0][1].split(":")[1])
    await calendar.decide_approval(session, deps, parent, approval_id, True)
    assert (await session.scalar(select(CalendarEvent))).start_at == NOW + dt.timedelta(hours=6)
    assert "разрешил(а) перенести «Бассейн» на сегодня в 18:00" in texts_for(deps, child)[-1]
    with pytest.raises(UserError, match="уже принято"):
        await calendar.decide_approval(session, deps, parent, approval_id, True)


async def test_tool_reports_pending_approval_and_diary_outage(session, deps, family):
    parent, child = family
    event = await calendar.create_event(session, deps, parent, "family", "Театр", NOW + dt.timedelta(hours=30))
    ctx = tools.ToolContext(session, deps, child)
    moved = await tools.execute(ctx, "move_calendar_event", f'{{"event_id": {event.ref_id}, "new_start": "2026-11-29T12:00"}}')
    assert moved["status"] == "pending_approval" and "родителю" in moved["note"]

    deps.diary.available = False
    listing = await tools.execute(ctx, "get_calendar_events", '{"date_from": "2026-11-28"}')
    assert [e["title"] for e in listing["events"]] == ["Театр"]  # события есть, даже если дневник лежит
    assert "Уроки из дневника не загрузились" in listing["warnings"][0]


async def test_event_reminders_follow_changes(session, deps, family):
    parent, child = family
    event = await calendar.create_event(session, deps, child, "school", "Робототехника", NOW + dt.timedelta(hours=2))

    async def scheduled():
        rows = await session.scalars(select(Reminder).where(Reminder.kind == "event", Reminder.status == "scheduled"))
        return [(r.user_id, r.fire_at, r.text) for r in rows]

    await calendar.sync_event_reminders(session, deps)
    await calendar.sync_event_reminders(session, deps)  # повторный запуск не плодит дубли
    assert await scheduled() == [
        (child.id, NOW + dt.timedelta(minutes=90), "🔔 Через 30 мин: Робототехника в 14:00 [Школьный]")
    ]

    await calendar.change_event(session, deps, child, event.ref_id, "move", NOW + dt.timedelta(hours=3))
    await calendar.sync_event_reminders(session, deps)
    assert [(u, at) for u, at, _ in await scheduled()] == [(child.id, NOW + dt.timedelta(minutes=150))]

    deps.clock.advance(minutes=150)
    assert await reminders.send_due(session, deps) == 1
    await calendar.sync_event_reminders(session, deps)
    assert await scheduled() == []  # отправленное напоминание не создаётся заново


# ----------------------------------------------------------------------------- Google Календарь


async def test_google_connect_bind_and_event_roundtrip(session, deps, family, google):
    parent, child = family
    assert deps.google.configured
    assert "redirect_uri=https%3A%2F%2Fexample.test%2Foauth%2Fgoogle%2Fcallback" in deps.google.auth_url("s")

    account = await connect(session, deps, parent)
    assert "rt-1" not in account.refresh_token_enc  # токен лежит в базе зашифрованным
    calendars = await google_accounts.list_calendars(session, deps, account)
    assert [c["title"] for c in calendars] == ["Мама", "Семья"] and account.label == "mom@example.com"
    await google_accounts.bind(session, parent, CAL_FAMILY, None, account, FAMILY_CALENDAR, "Семья")

    created = await calendar.create_event(session, deps, parent, "family", "Ужин у бабушки", NOW + dt.timedelta(hours=7))
    stored = google.events[FAMILY_CALENDAR][created.external_id]
    assert stored["start"] == {"dateTime": "2026-11-27T19:00:00+03:00", "timeZone": "Europe/Moscow"}
    assert stored["extendedProperties"]["private"]["assistant_user_id"] == str(parent.id)

    # событие, созданное прямо в Google, бот тоже видит
    google.add_event(FAMILY_CALENDAR, "Стоматолог", "2026-11-27T15:00:00+03:00", "2026-11-27T16:00:00+03:00")
    listing = await calendar.events_for_day(session, deps, child, dt.date(2026, 11, 27))
    assert [(e.title, e.label, e.source) for e in listing.events if e.source != "diary"] == [
        ("Стоматолог", "Семейный", "google"),
        ("Ужин у бабушки", "Семейный", "google"),
    ]
    dentist = next(e for e in listing.events if e.title == "Стоматолог")

    # ребёнок не автор события — нужна санкция родителя, после неё событие исчезает из Google
    result = await calendar.change_event(session, deps, child, dentist.ref_id, "cancel")
    assert result.status == "pending_approval"
    approval_id = int([m for m in deps.notifier.sent if m.tg_id == parent.tg_id][-1].buttons[0][0][1].split(":")[1])
    await calendar.decide_approval(session, deps, parent, approval_id, True)
    assert [e["summary"] for e in google.events[FAMILY_CALENDAR].values()] == ["Ужин у бабушки"]


async def test_google_token_refresh_and_revocation(session, deps, family, google):
    parent, _ = family
    account = await connect(session, deps, parent)
    await google_accounts.bind(session, parent, CAL_FAMILY, None, account, FAMILY_CALENDAR, "Семья")

    deps.clock.advance(hours=2)  # токен доступа истёк
    await calendar.events_for_day(session, deps, parent, dt.date(2026, 11, 27))
    assert google.token_requests[-1]["grant_type"] == "refresh_token"
    assert google.token_requests[-1]["refresh_token"] == "rt-1"

    google.refresh_valid = False  # пользователь отозвал доступ или истекли 7 дней режима Testing
    deps.clock.advance(hours=2)
    listing = await calendar.events_for_day(session, deps, parent, dt.date(2026, 11, 27))
    assert "подключите его заново командой /google" in listing.warnings[0]
    assert account.active is False
    with pytest.raises(GoogleAuthError):
        await google_accounts.access_token(session, deps, account)

    assert await google_accounts.disconnect(session, parent) is True
    assert await google_accounts.find_binding(session, parent.family_id, CAL_FAMILY, None) is None
