"""Сквозные тесты бота: обновления Telegram подаются в диспетчер, исходящие запросы перехватываются."""

from __future__ import annotations

import asyncio
import datetime as dt
import itertools
import re

import httpx
import pytest
from aiogram import Bot
from aiogram.client.session.base import BaseSession
from aiogram.exceptions import TelegramForbiddenError, TelegramRetryAfter
from aiogram.methods import (
    AnswerCallbackQuery,
    EditMessageText,
    GetFile,
    GetMe,
    SendMessage,
)
from aiogram.types import Chat, File, Message
from aiogram.types import User as TgUser
from sqlalchemy import select

from assistant.bot.app import build_dispatcher
from assistant.bot.common import TelegramNotifier, split_text
from assistant.db.models import OCC_CONFIRMED, GoogleAccount, Notification, User
from assistant.integrations.google import GoogleClient
from assistant.llm.agent import Agent
from assistant.llm.client import LLMReply
from assistant.scheduler import Scheduler, send_digests
from assistant.services import google_accounts, homework, shopping, stars, tasks, users
from assistant.services.monitor import Monitor
from assistant.web import build_web_app
from tests.conftest import NOW, call, tool_reply
from tests.test_calendar import FakeGoogle

_ids = itertools.count(1)
MOM, PETYA = 1001, 2001


class FakeSession(BaseSession):
    """Вместо сети: запоминает запросы к Bot API и отвечает правдоподобными объектами."""

    def __init__(self) -> None:
        super().__init__()
        self.requests: list = []
        self.blocked: set[int] = set()  # пользователи, заблокировавшие бота
        self.flood_once: set[int] = set()  # кому Telegram один раз ответит «слишком часто»

    async def close(self) -> None:
        pass

    async def make_request(self, bot, method, timeout=None):  # noqa: ANN001
        self.requests.append(method)
        if isinstance(method, SendMessage) and method.chat_id in self.blocked:
            raise TelegramForbiddenError(method=method, message="Forbidden: bot was blocked by the user")
        if isinstance(method, SendMessage) and method.chat_id in self.flood_once:
            self.flood_once.discard(method.chat_id)
            raise TelegramRetryAfter(method=method, message="Flood control exceeded", retry_after=-1)
        if isinstance(method, (SendMessage, EditMessageText)):
            return Message(
                message_id=next(_ids), date=dt.datetime.now(), chat=Chat(id=method.chat_id or 0, type="private"), text=method.text
            )
        if isinstance(method, GetMe):
            return TgUser(id=42, is_bot=True, first_name="Бот", username="school_helper_bot")
        if isinstance(method, GetFile):
            return File(file_id=method.file_id, file_unique_id="u", file_path="voice/file.oga")
        return True

    async def stream_content(self, url, headers=None, timeout=30, chunk_size=65536, raise_for_status=True):  # noqa: ANN001
        yield b"OggS-fake-audio"


class Harness:
    def __init__(self, deps, session_factory) -> None:
        self.api = FakeSession()
        self.bot = Bot("42:TEST", session=self.api)
        self.deps = deps
        self.factory = session_factory
        deps.notifier = TelegramNotifier(self.bot)
        self.dispatcher = build_dispatcher()

    async def _feed(self, update: dict) -> list:
        mark = len(self.api.requests)
        await self.dispatcher.feed_raw_update(
            self.bot, update, deps=self.deps, agent=Agent(self.deps), session_factory=self.factory
        )
        return self.api.requests[mark:]

    @staticmethod
    def _sender(tg_id: int, name: str) -> dict:
        return {"id": tg_id, "is_bot": False, "first_name": name}

    def _message(self, tg_id: int, name: str, **content) -> dict:
        return {
            "message_id": next(_ids), "date": 1795770000, "chat": {"id": tg_id, "type": "private"},
            "from": self._sender(tg_id, name), **content,
        }

    async def say(self, tg_id: int, text: str, name: str = "Мама") -> list:
        return await self._feed({"update_id": next(_ids), "message": self._message(tg_id, name, text=text)})

    async def voice(self, tg_id: int, name: str = "Петя", duration: int = 4) -> list:
        voice = {"file_id": "f1", "file_unique_id": "u1", "duration": duration}
        return await self._feed({"update_id": next(_ids), "message": self._message(tg_id, name, voice=voice)})

    async def photo(self, tg_id: int, caption: str | None = None, name: str = "Петя") -> list:
        sizes = [
            {"file_id": "small", "file_unique_id": "s", "width": 90, "height": 67},
            {"file_id": "large", "file_unique_id": "l", "width": 1280, "height": 960},
        ]
        content = {"photo": sizes, **({"caption": caption} if caption else {})}
        return await self._feed({"update_id": next(_ids), "message": self._message(tg_id, name, **content)})

    async def press(self, tg_id: int, data: str, name: str = "Мама", text: str = "сообщение с кнопками") -> list:
        query = {
            "id": str(next(_ids)), "from": self._sender(tg_id, name), "chat_instance": "ci", "data": data,
            "message": self._message(tg_id, name, text=text),
        }
        return await self._feed({"update_id": next(_ids), "callback_query": query})


def texts(requests: list, chat_id: int | None = None) -> list[str]:
    return [
        r.text for r in requests
        if isinstance(r, (SendMessage, EditMessageText)) and (chat_id is None or r.chat_id == chat_id)
    ]


def buttons(request) -> list[tuple[str, str | None]]:  # noqa: ANN001
    return [(b.text, b.callback_data or b.url) for row in request.reply_markup.inline_keyboard for b in row]


@pytest.fixture
async def bot(deps, session_factory) -> Harness:
    harness = Harness(deps, session_factory)
    await harness.dispatcher.fsm.storage.close()  # чистое состояние диалогов для каждого теста
    harness.dispatcher.fsm.storage.storage.clear()
    return harness


@pytest.fixture
async def registered(bot, session, family) -> Harness:
    bot.api.requests.clear()
    return bot


async def test_registration_through_invite_link(bot, session):
    assert "нажми /start" in texts(await bot.say(MOM, "привет"))[0]

    start = await bot.say(MOM, "/start")
    assert buttons(start[0]) == [("👨‍👩‍👧 Я родитель", "role:parent"), ("🎒 Я школьник", "role:child")]
    assert "В каком городе" in texts(await bot.press(MOM, "role:parent"))[0]
    assert "Не нашёл город" in texts(await bot.say(MOM, "Нетакогогорода"))[0]
    assert texts(await bot.say(MOM, "москва"))[0].startswith("Город: Москва.")

    await bot.say(MOM, "/invite")
    link = texts(await bot.press(MOM, "invite:child"))[0]
    code = re.search(r"https://t\.me/school_helper_bot\?start=(\w{6})", link).group(1)

    joined = await bot.say(PETYA, f"/start {code}", name="Петя")
    assert "К семье присоединился ребёнок: Петя" in texts(joined, MOM)[0]
    assert "В каком ты классе" in texts(joined, PETYA)[0]
    assert "Не понял класс" in texts(await bot.say(PETYA, "не скажу", name="Петя"))[0]
    assert texts(await bot.say(PETYA, "5 а", name="Петя"))[0].startswith("Записал: 5А.")

    child = await users.get_by_tg(session, PETYA)
    assert (child.role, child.grade, child.city, child.digest_time) == ("child", "5А", "Москва", "07:30")
    assert "/invite" not in texts(await bot.say(PETYA, "/help", name="Петя"))[0]
    assert "недоступна для вашей роли" in texts(await bot.say(PETYA, "/invite", name="Петя"))[0]


async def test_child_without_code_is_asked_for_it(bot):
    await bot.say(PETYA, "/start", name="Петя")
    assert "код приглашения" in texts(await bot.press(PETYA, "role:child", name="Петя"))[0]
    assert "не найден" in texts(await bot.say(PETYA, "ABC123", name="Петя"))[0]


async def test_task_done_confirm_and_comment_via_buttons(registered, session, deps, family):
    bot = registered
    parent, child = family
    occurrence = await tasks.create_task(session, deps, parent, child, "помыть посуду", NOW + dt.timedelta(hours=7))
    await session.commit()

    listing = (await bot.say(PETYA, "/tasks", name="Петя"))[0]
    assert "1. помыть посуду — до 19:00" in listing.text
    assert buttons(listing) == [("✅ помыть посуду", f"done:{occurrence.id}")]

    done = await bot.press(PETYA, f"done:{occurrence.id}", name="Петя")
    to_parent = next(r for r in done if isinstance(r, SendMessage) and r.chat_id == MOM)
    assert to_parent.text.startswith("✅ Петя отметил(а) выполнение: помыть посуду")
    assert [data for _, data in buttons(to_parent)] == [
        f"occ_confirm:{occurrence.id}",
        f"occ_comment:{occurrence.id}",
        f"occ_reject:{occurrence.id}",
    ]
    assert "Родителям отправил уведомление" in texts(done, PETYA)[0]

    again = await bot.press(PETYA, f"done:{occurrence.id}", name="Петя")
    alert = next(r for r in again if isinstance(r, AnswerCallbackQuery))
    assert "уже отмечено" in alert.text and alert.show_alert

    confirmed = await bot.press(MOM, f"occ_confirm:{occurrence.id}", text=to_parent.text)
    assert "подтвердил(а) выполнение: помыть посуду" in texts(confirmed, PETYA)[0]
    assert texts(confirmed, MOM)[0].endswith("👍 Вы подтвердили выполнение.")

    await bot.press(MOM, f"occ_comment:{occurrence.id}")
    commented = await bot.say(MOM, "Спасибо, очень чисто!")
    assert "Комментарий от Мама к заданию «помыть посуду»: Спасибо, очень чисто!" in texts(commented, PETYA)[0]

    await session.refresh(occurrence)
    assert occurrence.status == OCC_CONFIRMED and occurrence.parent_comment == "Спасибо, очень чисто!"
    assert "📊 Отчёт: Петя" in texts(await bot.say(MOM, "/reports"))[0]
    assert "Отчёты доступны родителю" in texts(await bot.say(PETYA, "/reports", name="Петя"))[0]


async def test_done_by_text_and_commands(registered, session, deps, family):
    bot = registered
    parent, child = family
    await tasks.create_task(session, deps, parent, child, "помыть посуду")
    await tasks.create_task(session, deps, parent, child, "собрать портфель")
    await session.commit()

    assert "Отметил: помыть посуду" in texts(await bot.say(PETYA, "/done помыл посуду", name="Петя"), PETYA)[0]
    unclear = (await bot.say(PETYA, "/done всё", name="Петя"))[0]
    assert "Выбери из списка" in unclear.text and len(buttons(unclear)) == 1

    today = texts(await bot.say(PETYA, "/today", name="Петя"))[0]
    for fragment in ("📅 Сегодня, пт, 27 ноября", "08:30–09:15  Математика (каб. 12) [Школьный]", "🌤 Москва:", "👕", "• собрать портфель"):
        assert fragment in today
    week = texts(await bot.say(MOM, "/schedule"))[0]
    assert week.count("📅") == 7 and "— событий нет" in week  # в выходные уроков нет
    assert "Завтра, сб, 28 ноября" in texts(await bot.say(MOM, "/weather"))[0]
    homework = texts(await bot.say(PETYA, "/homework", name="Петя"))[0]
    assert "• Русский язык: Упражнение 112" in homework and "объясни" in homework


async def test_shopping_command_and_buttons(registered, session, family):
    bot = registered
    listing = (await bot.say(MOM, "/shopping молоко, хлеб"))[0]
    assert "• молоко\n• хлеб" in listing.text
    milk = next(data for label, data in buttons(listing) if "молоко" in label)

    bought = await bot.press(PETYA, milk, name="Петя")
    assert texts(bought, MOM) == ["🛒 Петя купил(а): молоко"]
    assert "молоко" not in next(r for r in bought if isinstance(r, EditMessageText)).text
    assert [i.title for i in await shopping.list_items(session, family[0])] == ["хлеб"]


async def test_free_text_and_voice_go_to_agent(registered, session, deps, family):
    bot = registered
    deps.llm.queue(tool_reply(call("add_to_shopping_list", '{"items": ["яблоки"]}')), "Добавил яблоки в список покупок.")
    assert texts(await bot.say(MOM, "Добавь в покупки яблоки")) == ["Добавил яблоки в список покупок."]

    assert "не настроено" in texts(await bot.voice(PETYA))[0]

    class FakeSTT:
        async def transcribe(self, audio: bytes) -> str:
            assert audio == b"OggS-fake-audio"
            return "Что купить в магазине"

    deps.stt = FakeSTT()
    deps.llm.queue(tool_reply(call("get_shopping_list")), "Нужно купить яблоки.")
    assert texts(await bot.voice(PETYA)) == ["🎤 Что купить в магазине", "Нужно купить яблоки."]
    assert deps.llm.calls[-1]["messages"][-3]["content"] == "Что купить в магазине"
    assert "слишком длинное" in texts(await bot.voice(PETYA, duration=300))[0]


async def test_google_connect_flow(registered, session, deps, family, session_factory):
    bot = registered
    fake = FakeGoogle()
    deps.google = GoogleClient(deps.settings, httpx.AsyncClient(transport=httpx.MockTransport(fake)))

    offer = (await bot.say(MOM, "/google"))[0]
    label, url = buttons(offer)[0]
    assert url.startswith("https://accounts.google.com/o/oauth2/v2/auth?") and "access_type=offline" in url
    state = re.search(r"state=([\w-]+)", url).group(1)

    notified = []

    async def on_connected(user_id: int) -> None:
        notified.append(user_id)

    web = build_web_app(deps, session_factory, on_connected)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=web), base_url="http://bot") as http:
        assert (await http.get("/health")).json() == {"status": "ok"}
        assert "Ассистент работает" in (await http.get("/")).text
        assert (await http.get("/oauth/google/callback", params={"code": "c", "state": "wrong"})).status_code == 400
        assert (await http.get("/oauth/google/callback", params={"error": "access_denied"})).status_code == 400
        ok = await http.get("/oauth/google/callback", params={"code": "c", "state": state})
        assert ok.status_code == 200 and "Google Календарь подключён" in ok.text
        assert "Электронный дневник" in (await http.get("/diary/")).text  # дневник на том же адресе

    parent = family[0]
    assert notified == [parent.id]
    assert (await session.scalar(select(GoogleAccount))).user_id == parent.id

    status = (await bot.say(MOM, "/google"))[0]
    assert "Семейный: встроенный" in status.text
    choose = next(data for label, data in buttons(status) if "семейный" in label)
    picker = next(r for r in await bot.press(MOM, choose) if isinstance(r, SendMessage))
    family_button = next(data for label, data in buttons(picker) if label == "Семья")
    bound = await bot.press(MOM, family_button)
    assert "теперь использую календарь «Семья»" in texts(bound)[0]
    assert (await google_accounts.find_binding(session, parent.family_id, "family", None)).google_calendar_id.startswith("family123")


async def test_scheduler_sends_reminders_and_morning_digest(registered, session, deps, family, session_factory):
    bot = registered
    parent, child = family
    await tasks.create_recurring_task(session, deps, parent, child, "зарядка", "FREQ=DAILY", "07:00")
    await session.commit()
    scheduler = Scheduler(session_factory, deps)

    deps.clock.now = dt.datetime(2026, 11, 28, 4, 0)  # суббота, 07:00 по Москве
    bot.api.requests.clear()
    await scheduler.tick()
    assert texts(bot.api.requests, PETYA) == ["⏰ Пора: зарядка"]

    deps.clock.now = dt.datetime(2026, 11, 28, 4, 31)  # 07:31 — время утренней сводки
    bot.api.requests.clear()
    await scheduler.tick()
    await scheduler.tick()  # вторая проверка в то же утро ничего не шлёт
    digest = texts(bot.api.requests, PETYA)
    assert len(digest) == 1 and digest[0].startswith("☀️ Доброе утро, Петя!")
    assert "🌤 Москва:" in digest[0] and "• зарядка (каждый день в 07:00)" in digest[0]
    assert texts(bot.api.requests, MOM) == []  # у родителя сводка выключена

    async with session_factory() as fresh:
        deps.clock.now = dt.datetime(2026, 11, 29, 12, 0)  # бот проспал всё утро воскресенья
        assert await send_digests(fresh, deps) == 0
        assert (await fresh.get(User, child.id)).last_digest_date == dt.date(2026, 11, 29)


async def test_admin_broadcast_reaches_everyone_once(registered, session, deps, family):
    bot = registered
    deps.settings.admin_ids = str(MOM)
    deps.settings.broadcast_pause_seconds = 0

    # для остальных команды как будто нет, а пустой вызов подсказывает формат
    assert "Такой команды нет" in texts(await bot.say(PETYA, "/broadcast взлом", name="Петя"))[0]
    assert "Напишите текст после команды" in texts(await bot.say(MOM, "/broadcast"))[0]
    assert texts(await bot.say(PETYA, "/id", name="Петя")) == [f"Ваш Telegram ID: {PETYA}"]

    preview = (await bot.say(MOM, "/broadcast Сегодня с 22:00 до 23:00 бот будет недоступен."))[0]
    assert "получат все пользователи бота (2)" in preview.text
    assert [data for _, data in buttons(preview)] == ["bc:send", "bc:cancel"]
    assert texts(await bot.press(PETYA, "bc:send", name="Петя")) == []  # кнопку нажал не администратор

    bot.api.blocked.add(PETYA)  # один из получателей заблокировал бота — рассылка не прерывается
    sent = await bot.press(MOM, "bc:send", text=preview.text)
    assert texts(sent, MOM) == [
        "📢 Сегодня с 22:00 до 23:00 бот будет недоступен.",
        "Рассылка завершена. Доставлено: 1, не доставлено: 1.",
    ]

    again = await bot.press(MOM, "bc:send", text=preview.text)  # повторное нажатие ничего не шлёт
    assert texts(again) == [] and next(r for r in again if isinstance(r, AnswerCallbackQuery)).show_alert

    log = (await session.scalars(select(Notification).where(Notification.kind == "broadcast"))).all()
    assert sorted(row.delivered for row in log) == [False, True]


async def test_broadcast_cancel_and_flood_retry(registered, session, deps, family):
    bot = registered
    deps.settings.admin_ids = f"{MOM}, 777"
    deps.settings.broadcast_pause_seconds = 0

    preview = (await bot.say(MOM, "/broadcast Проверка"))[0]
    assert texts(await bot.press(MOM, "bc:cancel", text=preview.text)) == ["Рассылка отменена."]
    assert texts(await bot.press(MOM, "bc:send", text=preview.text)) == []  # отменённую рассылку не отправить

    # Telegram один раз ответил «слишком часто» — сообщение уходит со второй попытки
    bot.api.flood_once.add(PETYA)
    bot.api.requests.clear()
    assert await deps.notifier.send(session, family[1], "привет", kind="system") is True
    assert texts(bot.api.requests, PETYA) == ["привет", "привет"]


async def test_photo_goes_to_agent_with_the_largest_image(registered, session, deps, family):
    bot = registered
    deps.llm.queue_aux("Реши уравнение: 2x + 6 = 14")
    deps.llm.queue("Это уравнение. Что нужно сделать с числом 6, чтобы x остался один?")
    out = await bot.photo(PETYA, caption="не понимаю")
    assert texts(out) == ["Это уравнение. Что нужно сделать с числом 6, чтобы x остался один?"]
    assert [r.file_id for r in out if isinstance(r, GetFile)] == ["large"]

    content = next(c for c in deps.llm.calls if not c["aux"])["messages"][-1]["content"]
    assert content[0]["text"] == "не понимаю"
    assert content[1]["image_url"]["url"].startswith("data:image/jpeg;base64,T2dnUy1mYWtl")  # байты из Telegram


async def test_stars_rewards_and_rework_through_buttons(registered, session, deps, family):
    bot = registered
    parent, child = family
    occurrence = await tasks.create_task(session, deps, parent, child, "убрать комнату", stars=2)
    reward = await stars.add_reward(session, parent, "Кино", 2)
    await session.commit()

    done = await bot.press(PETYA, f"done:{occurrence.id}", name="Петя")
    assert "⭐ +2 звезды, всего 2." in texts(done, PETYA)[0]

    returned = await bot.press(MOM, f"occ_reject:{occurrence.id}", text=texts(done, MOM)[0])
    assert "вернул(а) задание на доработку: убрать комнату" in texts(returned, PETYA)[0]
    assert texts(returned, MOM)[0].endswith("↩️ Вы вернули задание на доработку.")
    assert "У тебя 0 звёзд" in texts(await bot.say(PETYA, "/stars", name="Петя"))[0]

    await bot.press(PETYA, f"done:{occurrence.id}", name="Петя")
    page = (await bot.say(PETYA, "/stars", name="Петя"))[0]
    assert "У тебя 2 звезды" in page.text and "• Кино — 2 звезды" in page.text
    assert buttons(page) == [("🎁 Кино (2)", f"claim:{reward.id}")]

    claimed = await bot.press(PETYA, f"claim:{reward.id}", name="Петя")
    assert "Запрос на награду «Кино» отправлен родителям. Осталось 0 звёзд." in texts(claimed, PETYA)[0]
    ask = next(r for r in claimed if isinstance(r, SendMessage) and r.chat_id == MOM)
    approve = next(data for label, data in buttons(ask) if "Выдать" in label)
    decided = await bot.press(MOM, approve, text=ask.text)
    assert "подтвердил(а) награду «Кино»" in texts(decided, PETYA)[0]
    assert "• Петя: 0" in texts(await bot.say(MOM, "/stars"))[0]


async def test_checkins_grades_tomorrow_and_stats_commands(registered, session, deps, family):
    bot = registered
    page = (await bot.say(PETYA, "/checkin", name="Петя"))[0]
    assert [data for _, data in buttons(page)] == ["ci:school", "ci:on_the_way", "ci:home"]
    pressed = await bot.press(PETYA, "ci:school", name="Петя")
    assert texts(pressed, MOM)[0].startswith("📍 Петя: 🏫 в школе")

    before = len(deps.llm.calls)
    said = await bot.say(PETYA, "Я дома", name="Петя")
    assert texts(said, MOM)[0].startswith("📍 Петя: 🏠 дома")
    assert "Отметил: 🏠 дома" in texts(said, PETYA)[0] and len(deps.llm.calls) == before  # модель не вызывалась
    assert "• Петя: 🏠 дома" in texts(await bot.say(MOM, "/checkin"))[0]

    # пока ребёнок отвечает на контрольные вопросы, слово «дома» уходит модели как ответ, а не как отметка
    hw = await homework.start_session(session, deps, family[1], "наречия места")
    deps.llm.queue('{"questions": [{"question": "Где ты делаешь уроки?", "expected_answer": "дома"}, {"question": "Где учатся?", "expected_answer": "в школе"}]}')
    await homework.generate_questions(session, deps, family[1], "наречия места", 2)
    await session.commit()
    deps.llm.queue("Запомнил первый ответ. А на второй вопрос?")
    answered = await bot.say(PETYA, "дома", name="Петя")
    assert texts(answered) == ["Запомнил первый ответ. А на второй вопрос?"] and hw.id

    deps.diary.add_grade("Математика", "2026-11-26", 5)
    assert "Математика: 5 — ср. 5,0" in texts(await bot.say(PETYA, "/grades", name="Петя"))[0]
    assert "📊 Оценки — Петя" in texts(await bot.say(MOM, "/grades"))[0]
    assert texts(await bot.say(PETYA, "/tomorrow", name="Петя")) == ["Завтра нет ни уроков, ни событий."]  # суббота
    assert texts(await bot.say(MOM, "/tomorrow")) == ["Петя: завтра нет ни уроков, ни событий."]

    deps.settings.admin_ids = str(MOM)
    assert "📈 Статистика бота" in texts(await bot.say(MOM, "/stats"))[0]
    assert "Такой команды нет" in texts(await bot.say(PETYA, "/stats", name="Петя"))[0]
    profile = texts(await bot.say(PETYA, "/profile", name="Петя"))[0]
    assert "Вечерний сбор «что взять завтра»: 20:00" in profile
    assert "Итоги недели по воскресеньям: 19:00" in texts(await bot.say(MOM, "/profile"))[0]


async def test_way_home_through_buttons_and_phrases(registered, session, deps, family, session_factory):
    bot = registered
    asked = next(r for r in await bot.press(PETYA, "ci:on_the_way", name="Петя") if isinstance(r, EditMessageText))
    assert asked.text == "Через сколько будешь дома?"
    assert [data for _, data in buttons(asked)] == ["eta:10", "eta:15", "eta:20", "eta:30", "eta:45", "eta:60", "eta:0"]

    started = await bot.press(PETYA, "eta:20", name="Петя")
    assert texts(started, MOM)[0].startswith("🚶 Петя идёт домой, будет примерно через 20 мин — к 12:20.")
    reply = next(r for r in started if isinstance(r, EditMessageText))
    assert "будешь дома к 12:20" in reply.text and buttons(reply) == [("🏠 Я дома", "ci:home")]

    # срок вышел: ребёнку напоминание с кнопками, через пять минут — предупреждение родителю
    scheduler = Scheduler(session_factory, deps)
    deps.clock.advance(minutes=20)
    bot.api.requests.clear()
    await scheduler.tick()
    nudge = next(r for r in bot.api.requests if isinstance(r, SendMessage) and r.chat_id == PETYA)
    assert "Ты уже дома?" in nudge.text and texts(bot.api.requests, MOM) == []
    later = await bot.press(PETYA, "eta_more:10", name="Петя", text=nudge.text)
    assert texts(later, MOM) == ["⏳ Петя задерживается: будет дома примерно к 12:30."]

    deps.clock.advance(minutes=15)  # 12:35 — новый срок тоже прошёл, отметки нет
    bot.api.requests.clear()
    await scheduler.tick()
    assert [t for t in texts(bot.api.requests, MOM) if t.startswith("⚠️")] == [
        "⚠️ Петя: нет отметки «я дома». Время прибытия было 12:30, прошло уже 5 мин. Свяжитесь с ребёнком."
    ]
    home = await bot.press(PETYA, "ci:home", name="Петя")
    assert texts(home, MOM)[0].startswith("📍 Петя: 🏠 дома")

    # фразой: без времени бот спрашивает, со временем — отмечает сразу и без модели
    before = len(deps.llm.calls)
    question = (await bot.say(PETYA, "иду домой", name="Петя"))[0]
    assert question.text == "Через сколько будешь дома?" and len(buttons(question)) == 7
    direct = await bot.say(PETYA, "Иду домой, буду через 15 минут", name="Петя")
    assert texts(direct, MOM)[0].startswith("🚶 Петя идёт домой, будет примерно через 15 мин")
    assert len(deps.llm.calls) == before
    unknown = await bot.press(PETYA, "eta:0", name="Петя")  # «не знаю» — обычная отметка без слежения
    assert texts(unknown, MOM)[0].startswith("📍 Петя: 🚶 в пути")


async def test_health_command_and_failures_reach_admin(registered, deps, family):
    bot = registered
    deps.settings.admin_ids = str(MOM)
    alerts: list[str] = []

    async def collect(text: str) -> None:
        alerts.append(text)

    deps.monitor = Monitor(collect, clock=deps.clock)
    health = texts(await bot.say(MOM, "/health"))[0]
    assert "🩺 Состояние сервисов" in health and "⚪ Распознавание голоса — не установлено" in health
    assert "Такой команды нет" in texts(await bot.say(PETYA, "/health", name="Петя"))[0]

    async def boom(*args, **kwargs):
        raise RuntimeError("weather exploded")

    deps.weather.forecast = boom  # непредвиденная ошибка внутри обработчика команды
    failed = await bot.say(MOM, "/weather")
    assert "Что-то пошло не так" in texts(failed)[0]
    assert alerts == ["🚨 Ошибка: Обработка сообщений\nRuntimeError: weather exploded"]
    assert "⚠️ Последняя ошибка обработки: RuntimeError: weather exploded" in texts(await bot.say(MOM, "/health"))[0]

    class BrokenSTT:
        async def transcribe(self, audio: bytes) -> str:
            raise RuntimeError("model missing")

    deps.stt = BrokenSTT()
    assert "Не получилось распознать голос" in texts(await bot.voice(PETYA))[0]
    assert alerts[-1] == "🚨 Не работает: Распознавание голоса\nRuntimeError: model missing"


class SlowLLM:
    """Модель, которая «думает», пока тест её не отпустит."""

    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def chat(self, messages, tools=None, aux=False) -> LLMReply:  # noqa: ANN001
        self.started.set()
        await self.release.wait()
        return LLMReply(content="готово")


async def test_database_stays_writable_while_model_is_thinking(registered, deps, family):
    """Пока модель отвечает одному пользователю, действия остальных не должны упираться в блокировку базы."""
    bot = registered
    slow = SlowLLM()
    deps.llm = slow
    talk = asyncio.create_task(bot.say(PETYA, "расскажи про дроби", name="Петя"))
    await asyncio.wait_for(slow.started.wait(), 5)

    # В это время родитель создаёт приглашение, а ребёнок жмёт кнопку отметки — обе записи проходят сразу.
    invited = await asyncio.wait_for(bot.press(MOM, "invite:child"), 3)
    assert "start=" in texts(invited, MOM)[0]
    marked = await asyncio.wait_for(bot.press(PETYA, "ci:school", name="Петя"), 3)
    assert texts(marked, MOM)[0].startswith("📍 Петя: 🏫 в школе")

    slow.release.set()
    assert "готово" in texts(await talk, PETYA)


def test_long_messages_are_split():
    text = "\n".join(f"строка {i} " + "x" * 90 for i in range(100))
    chunks = split_text(text)
    assert len(chunks) == 3 and all(len(c) <= 4000 for c in chunks)
    assert "\n".join(chunks) == text
