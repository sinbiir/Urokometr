"""Дорога домой с ожидаемым временем, накладки в календаре, оповещения администратору о сбоях."""

import datetime as dt

import httpx
import pytest

from assistant.integrations.diary import DiaryClient, DiaryError
from assistant.integrations.google import GoogleAuthError, GoogleClient, GoogleError
from assistant.integrations.weather import WeatherError, WeatherService
from assistant.llm import tools
from assistant.llm.client import LLMError, MonitoredLLM
from assistant.scheduler import Scheduler
from assistant.services import calendar, checkins, views
from assistant.services.monitor import DIARY, GOOGLE, HANDLERS, LLM, Monitor
from assistant.services.users import UserError
from tests.conftest import NOW, Clock, FakeLLM, texts_for


def collector() -> tuple[list[str], callable]:
    sent: list[str] = []

    async def send(text: str) -> None:
        sent.append(text)

    return sent, send


def transport(handler) -> httpx.AsyncClient:  # noqa: ANN001
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


# ----------------------------------------------------------------------------- дорога домой


def test_trip_phrases():
    assert checkins.parse_trip("Иду домой, буду через 20 минут") == 20
    assert checkins.parse_trip("я вышел из школы через полчаса буду") == 30
    assert checkins.parse_trip("еду домой, через час") == 60
    assert checkins.parse_trip("иду домой") is None  # времени нет — бот спросит
    assert checkins.parse_trip("через 20 минут контрольная, я в пути") is None  # не про дорогу домой
    assert checkins.place_from_phrase("Иду домой") == "on_the_way"
    assert [checkins.minutes_text(m) for m in (15, 60, 120)] == ["15 мин", "1 час", "2 ч"]


async def test_way_home_nudges_child_then_alerts_parent(session, deps, family):
    parent, child = family
    trip = await checkins.add(session, deps, child, "on_the_way", 20)
    assert texts_for(deps, parent)[-1] == (
        "🚶 Петя идёт домой, будет примерно через 20 мин — к 12:20. Если отметки «дома» не будет, я напишу."
    )
    assert trip.expected_at == NOW + dt.timedelta(minutes=20)

    deps.clock.advance(minutes=19)
    assert await checkins.watch(session, deps) == 0
    assert not any("Ты уже дома" in t for t in texts_for(deps, child))

    deps.clock.advance(minutes=1)  # 12:20 — срок вышел: сначала напоминаем самому ребёнку
    assert await checkins.watch(session, deps) == 0
    nudge = [m for m in deps.notifier.sent if m.tg_id == child.tg_id][-1]
    assert nudge.text.startswith("🏠 Ты уже дома?")
    assert [data for _, data in nudge.buttons[0]] == ["ci:home", "eta_more:10"]

    deps.clock.advance(minutes=4)  # 12:24 — родителей ещё не тревожим
    assert await checkins.watch(session, deps) == 0
    deps.clock.advance(minutes=1)  # 12:25 — прошло пять минут после срока
    assert await checkins.watch(session, deps) == 1
    assert texts_for(deps, parent)[-1] == (
        "⚠️ Петя: нет отметки «я дома». Время прибытия было 12:20, прошло уже 5 мин. Свяжитесь с ребёнком."
    )

    deps.clock.advance(minutes=10)
    assert await checkins.watch(session, deps) == 0  # второй раз об одной дороге не пишем
    assert len([t for t in texts_for(deps, child) if "Ты уже дома" in t]) == 1
    text, _ = await views.checkin_text(session, deps, parent)
    assert "ожидается дома к 12:20 — отметки «дома» пока нет" in text

    await checkins.add(session, deps, child, "home")
    assert texts_for(deps, parent)[-1] == "📍 Петя: 🏠 дома, 12:35"
    assert trip.closed and await checkins.open_trip(session, child) is None
    deps.clock.advance(hours=1)
    assert await checkins.watch(session, deps) == 0


async def test_way_home_on_time_and_extension(session, deps, family):
    parent, child = family
    await checkins.add(session, deps, child, "on_the_way", 15)
    deps.clock.advance(minutes=10)
    await checkins.add(session, deps, child, "home")  # пришёл раньше срока
    deps.clock.advance(minutes=30)
    assert await checkins.watch(session, deps) == 0
    assert not any("Ты уже дома" in t for t in texts_for(deps, child))

    await checkins.add(session, deps, child, "on_the_way", 10)  # 12:40, ждём к 12:50
    deps.clock.advance(minutes=10)
    await checkins.watch(session, deps)
    await checkins.extend(session, deps, child, 10)  # «ещё 10 минут» — к 13:00
    assert texts_for(deps, parent)[-1] == "⏳ Петя задерживается: будет дома примерно к 13:00."
    deps.clock.advance(minutes=6)
    assert await checkins.watch(session, deps) == 0  # новый срок ещё не вышел
    deps.clock.advance(minutes=9)
    assert await checkins.watch(session, deps) == 1  # 13:05

    with pytest.raises(UserError, match="от 1 минуты до 4 часов"):
        await checkins.add(session, deps, child, "on_the_way", 900)
    plain = await checkins.add(session, deps, child, "on_the_way")  # без времени — обычная отметка без слежения
    assert plain.expected_at is None and texts_for(deps, parent)[-1].startswith("📍 Петя: 🚶 в пути")
    with pytest.raises(UserError, match="нет активной дороги"):
        await checkins.extend(session, deps, child, 10)

    ctx = tools.ToolContext(session, deps, child)
    told = await tools.execute(ctx, "check_in", '{"place": "on_the_way", "eta_minutes": 25}')
    assert told["expected_home_at"] == "2026-11-27T13:30"
    assert (await tools.execute(ctx, "extend_trip_home", '{"minutes": 15}'))["expected_home_at"] == "2026-11-27T13:45"
    seen = await tools.execute(tools.ToolContext(session, deps, parent), "get_last_checkin", "{}")
    assert seen["expected_home_at"] == "2026-11-27T13:45" and seen["overdue"] is False


# ----------------------------------------------------------------------------- накладки в календаре


async def test_calendar_warns_about_overlaps(session, deps, family):
    parent, child = family
    # Понедельник, 30 ноября: уроки в 08:30–09:15 и 09:25–10:10.
    dentist = await calendar.create_event(session, deps, parent, "family", "Стоматолог", dt.datetime(2026, 11, 30, 6, 0))
    assert [c.title for c in dentist.conflicts] == ["Математика (каб. 12)", "Русский язык (каб. 14)"]

    dinner = await calendar.create_event(session, deps, parent, "family", "Ужин", dt.datetime(2026, 11, 30, 16, 0))
    assert dinner.conflicts == []
    club = await calendar.create_event(session, deps, child, "school", "Шахматы", dt.datetime(2026, 11, 30, 16, 30))
    assert [c.title for c in club.conflicts] == ["Ужин"]  # 19:30–20:30 против 19:00–20:00

    moved = await calendar.change_event(session, deps, child, club.ref_id, "move", dt.datetime(2026, 11, 30, 18, 0))
    assert moved.status == "done" and moved.event.conflicts == []

    # Ребёнок просит перенести семейное событие на время уроков — родитель видит это в запросе.
    asked = await calendar.change_event(session, deps, child, dinner.ref_id, "move", dt.datetime(2026, 11, 30, 5, 45))
    assert asked.status == "pending_approval"
    request = texts_for(deps, parent)[-1]
    assert "⚠️ В новое время уже есть: Математика (каб. 12) 08:30–09:15 [Школьный]" in request
    assert "Стоматолог 09:00–10:00 [Семейный]" in request

    ctx = tools.ToolContext(session, deps, parent)
    created = await tools.execute(ctx, "create_calendar_event", '{"title": "Врач", "start": "2026-11-30T08:40", "calendar": "school"}')
    assert [c["title"] for c in created["conflicts"]] == ["Математика (каб. 12)", "Стоматолог", "Русский язык (каб. 14)"]
    assert "пересекается" in created["conflict_note"]
    free = await tools.execute(ctx, "create_calendar_event", '{"title": "Бассейн", "start": "2026-11-30T15:00", "calendar": "school"}')
    assert "conflicts" not in free


# ----------------------------------------------------------------------------- оповещения администратору


async def test_monitor_alerts_once_and_reports_recovery():
    sent, send = collector()
    clock = Clock(NOW)
    monitor = Monitor(send, "Europe/Moscow", clock=clock)

    await monitor.success(LLM)
    assert sent == []
    await monitor.failure(LLM, "Connection error")
    await monitor.failure(LLM, "Connection error")  # повтор в пределах получаса — молчим
    assert sent == ["🚨 Не работает: Языковая модель\nConnection error"]

    clock.advance(minutes=31)
    await monitor.failure(LLM, "timeout")
    assert sent[-1] == "🚨 Не работает: Языковая модель (с 12:00)\ntimeout"
    assert "🚨 Языковая модель — не отвечает с 12:00: timeout" in monitor.status()

    clock.advance(minutes=9)
    await monitor.success(LLM)
    assert sent[-1] == "✅ Снова работает: Языковая модель. Сбой длился около 40 мин."
    await monitor.success(LLM)
    assert len(sent) == 3

    status = monitor.status({GOOGLE: "не настроен"})
    assert "✅ Языковая модель — работает (последний успешный запрос только что)" in status
    assert "⚪ Google Календарь — не настроен" in status and "⚪ Электронный дневник — запросов ещё не было" in status

    await monitor.incident(HANDLERS, "KeyError: 'x'")
    await monitor.incident(HANDLERS, "KeyError: 'x'")
    assert sent[-1] == "🚨 Ошибка: Обработка сообщений\nKeyError: 'x'" and len(sent) == 4

    async def broken(text: str) -> None:
        raise RuntimeError("telegram down")

    await Monitor(broken).failure(DIARY, "x")  # сбой самого оповещения не роняет вызывающий код


async def test_clients_report_failures_and_recovery(settings):
    sent, send = collector()
    monitor = Monitor(send)
    today = dt.date(2026, 11, 27)

    llm = MonitoredLLM(FakeLLM(LLMError("502 Bad Gateway"), "ok"), monitor)
    with pytest.raises(LLMError):
        await llm.chat([{"role": "user", "content": "?"}])
    assert (await llm.chat([{"role": "user", "content": "?"}])).content == "ok"
    assert sent[0] == "🚨 Не работает: Языковая модель\n502 Bad Gateway"
    assert sent[1].startswith("✅ Снова работает: Языковая модель")

    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    with pytest.raises(DiaryError):
        await DiaryClient("http://diary", transport(refuse), monitor=monitor).classes()
    assert sent[-1] == "🚨 Не работает: Электронный дневник\nConnectError: http://diary"
    missing = DiaryClient("http://diary", transport(lambda r: httpx.Response(404, json={"detail": "Класс не найден"})), monitor=monitor)
    with pytest.raises(DiaryError, match="Класс не найден"):
        await missing.schedule("9Я", today, today)
    assert sent[-1].startswith("✅ Снова работает: Электронный дневник")  # дневник ответил — это не сбой

    weather = WeatherService(transport(lambda r: httpx.Response(429, json={})), monitor=monitor)
    with pytest.raises(WeatherError):
        await weather.forecast(55.75, 37.62, today)
    assert sent[-1] == "🚨 Не работает: Сервис погоды\nHTTP 429: исчерпан лимит запросов"

    with pytest.raises(GoogleError):
        await GoogleClient(settings, transport(lambda r: httpx.Response(503)), monitor=monitor).api("t", "GET", "/users/me/calendarList")
    assert sent[-1] == "🚨 Не работает: Google Календарь\nHTTP 503"
    with pytest.raises(GoogleAuthError):  # отказ одному пользователю — не сбой сервиса
        await GoogleClient(settings, transport(lambda r: httpx.Response(401)), monitor=monitor).api("t", "GET", "/users/me/calendarList")
    assert sent[-1].startswith("✅ Снова работает: Google Календарь")


async def test_scheduler_reports_failed_jobs(session, deps, family, session_factory):
    sent, send = collector()
    deps.monitor = Monitor(send, clock=deps.clock)

    async def boom(*args, **kwargs):
        raise RuntimeError("diary exploded")

    deps.diary.grades = boom
    scheduler = Scheduler(session_factory, deps)
    await scheduler.tick()
    assert sent == ["🚨 Не работает: Плановая работа «новые оценки»\nRuntimeError: diary exploded"]
    await scheduler.tick()
    assert len(sent) == 1  # остальные работы идут как обычно, повторного сообщения нет
