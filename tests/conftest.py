from __future__ import annotations

import datetime as dt

import httpx
import pytest

from assistant.config import Settings
from assistant.db import create_engine_and_factory, init_db
from assistant.db.models import ROLE_CHILD, ROLE_PARENT
from assistant.deps import Deps
from assistant.integrations.diary import DiaryError
from assistant.integrations.google import GoogleClient
from assistant.integrations.weather import DayForecast, Place
from assistant.llm.client import LLMReply, ToolCall
from assistant.services import users
from assistant.services.notifier import MemoryNotifier

# Пятница, 27 ноября 2026, 12:00 по Москве
NOW = dt.datetime(2026, 11, 27, 9, 0)


class Clock:
    def __init__(self, now: dt.datetime) -> None:
        self.now = now

    def __call__(self) -> dt.datetime:
        return self.now

    def advance(self, **kwargs) -> None:
        self.now += dt.timedelta(**kwargs)


class FakeWeather:
    def __init__(self) -> None:
        self.requests: list[tuple] = []

    async def geocode(self, city: str) -> Place | None:
        if city.lower().startswith("нет"):
            return None
        return Place(city.strip().title(), 55.75, 37.62, "Europe/Moscow")

    async def forecast(self, latitude: float, longitude: float, day: dt.date) -> DayForecast:
        self.requests.append((latitude, longitude, day))
        return DayForecast(day, t_min=8, t_max=12, precipitation_probability=70, precipitation_mm=3, wind_ms=4, code=61)


class FakeDiary:
    def __init__(self) -> None:
        self.available = True
        self.lessons = [
            {"number": 1, "subject": "Математика", "start": "08:30", "end": "09:15", "room": "12"},
            {"number": 2, "subject": "Русский язык", "start": "09:25", "end": "10:10", "room": "14"},
        ]
        self.students: dict[str, int] = {}
        self.marks: list[dict] = []
        self.entries = [
            {"subject": "Математика", "due_date": "2026-11-30", "text": "№ 245, 246; повторить таблицу умножения"},
            {"subject": "Русский язык", "due_date": "2026-11-28", "text": "Упражнение 112"},
        ]

    def _check(self, class_name: str) -> None:
        if not self.available:
            raise DiaryError("Электронный дневник сейчас недоступен.")
        if class_name != "5А":
            raise DiaryError("Класс не найден в дневнике. Есть классы: 5А.")

    async def classes(self) -> list[str]:
        return ["5А"]

    async def schedule(self, class_name: str, date_from: dt.date, date_to: dt.date) -> list[dict]:
        self._check(class_name)
        result, day = [], date_from
        while day <= date_to:
            if day.weekday() < 5:
                result += [{**lesson, "date": day.isoformat()} for lesson in self.lessons]
            day += dt.timedelta(days=1)
        return result

    async def enroll(self, class_name: str, name: str, external_id: str) -> int:
        self._check(class_name)
        self.students.setdefault(external_id, len(self.students) + 1)
        return self.students[external_id]

    async def grades(self, student_id, date_from=None, date_to=None, subject=None, since_id=None) -> list[dict]:
        if not self.available:
            raise DiaryError("Электронный дневник сейчас недоступен.")
        return [
            g
            for g in self.marks
            if (date_from is None or g["date"] >= date_from.isoformat())
            and (date_to is None or g["date"] <= date_to.isoformat())
            and (subject is None or subject.lower()[:5] in g["subject"].lower())
            and (since_id is None or g["id"] > since_id)
        ]

    def add_grade(self, subject: str, date: str, value: int, kind: str = "ответ на уроке", comment: str | None = None) -> dict:
        grade = {"id": len(self.marks) + 1, "subject": subject, "date": date, "value": value, "kind": kind, "comment": comment}
        self.marks.append(grade)
        return grade

    async def homework(self, class_name: str, date_from: dt.date, date_to: dt.date, subject: str | None = None) -> list[dict]:
        self._check(class_name)
        return [
            e
            for e in self.entries
            if date_from.isoformat() <= e["due_date"] <= date_to.isoformat()
            and (subject is None or subject.lower()[:5] in e["subject"].lower())
        ]


class FakeLLM:
    """Отдаёт заранее заготовленные ответы по очереди и запоминает запросы."""

    def __init__(self, *replies) -> None:
        self.replies = list(replies)
        self.aux_replies: list = []
        self.calls: list[dict] = []

    def queue(self, *replies) -> None:
        self.replies.extend(replies)

    def queue_aux(self, *replies) -> None:
        """Ответы на вспомогательные запросы (aux=True), которые идут параллельно с основным диалогом."""
        self.aux_replies.extend(replies)

    async def chat(self, messages, tools=None, aux=False) -> LLMReply:
        self.calls.append({"messages": [dict(m) for m in messages], "tools": tools, "aux": aux})
        source = self.aux_replies if aux and self.aux_replies else self.replies
        if not source:
            raise AssertionError("FakeLLM: закончились заготовленные ответы")
        reply = source.pop(0)
        if isinstance(reply, Exception):
            raise reply
        if isinstance(reply, str):
            return LLMReply(content=reply)
        return reply


def call(name: str, arguments: str = "{}", call_id: str | None = None) -> ToolCall:
    return ToolCall(id=call_id or f"call_{name}", name=name, arguments=arguments)


def tool_reply(*calls: ToolCall) -> LLMReply:
    return LLMReply(content=None, tool_calls=list(calls))


@pytest.fixture
def settings(tmp_path) -> Settings:
    return Settings(
        _env_file=None,
        database_url=f"sqlite+aiosqlite:///{tmp_path}/test.db",
        secret_key="test-secret",
        public_base_url="https://example.test",
        google_client_id="client-id",
        google_client_secret="client-secret",
        diary_db_path=str(tmp_path / "diary.db"),
    )


@pytest.fixture
async def session_factory(settings):
    engine, factory = create_engine_and_factory(settings.database_url)
    await init_db(engine)
    yield factory
    await engine.dispose()


@pytest.fixture
async def session(session_factory):
    async with session_factory() as s:
        yield s


@pytest.fixture
def clock() -> Clock:
    return Clock(NOW)


@pytest.fixture
def google_requests() -> list[httpx.Request]:
    return []


@pytest.fixture
def deps(settings, clock) -> Deps:
    http = httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(500)))
    return Deps(
        settings=settings,
        notifier=MemoryNotifier(),
        weather=FakeWeather(),
        diary=FakeDiary(),
        google=GoogleClient(settings, http),
        llm=FakeLLM(),
        clock=clock,
    )


@pytest.fixture
async def family(session, deps):
    """Семья: мама (родитель) и Петя (ребёнок, 5А)."""
    parent = await users.register_parent(session, deps, tg_id=1001, name="Мама")
    await users.set_city(session, deps, parent, "Москва")
    invite = await users.create_invite(session, deps, parent, ROLE_CHILD)
    child = await users.join_family(session, deps, tg_id=2001, name="Петя", code=invite.code)
    child.grade = "5А"
    await session.commit()
    getattr(deps.notifier, "sent", []).clear()
    return parent, child


def texts_for(deps: Deps, user) -> list[str]:
    return [m.text for m in deps.notifier.sent if m.tg_id == user.tg_id]


__all__ = ["NOW", "ROLE_PARENT", "FakeLLM", "call", "tool_reply", "texts_for"]
