"""Сценарии из таблицы п. 2.1 ТЗ: запрос -> инструмент -> ответ. Модель подменена заготовленными ответами."""

import datetime as dt
import json

from sqlalchemy import func, select

from assistant.db.models import (
    HW_AWAITING,
    HW_EVALUATED,
    OCC_DONE,
    ChatMessage,
    HomeworkSession,
)
from assistant.llm import tools
from assistant.llm.agent import FAILED, Agent
from assistant.llm.client import LLMError
from assistant.services import calendar, shopping, tasks
from tests.conftest import NOW, call, texts_for, tool_reply


def tool_results(deps, index: int = -1) -> list[dict]:
    """Результаты инструментов, которые модель увидела в запросе с номером index."""
    messages = [c for c in deps.llm.calls if not c["aux"]][index]["messages"]
    return [json.loads(m["content"]) for m in messages if m["role"] == "tool"]


async def test_today_lessons_merge_two_calendars(session, deps, family):
    parent, child = family
    await calendar.create_event(session, deps, child, "school", "Робототехника", NOW + dt.timedelta(hours=4))  # 16:00
    await calendar.create_event(session, deps, parent, "family", "Ужин у бабушки", NOW + dt.timedelta(hours=7))
    deps.llm.queue(
        tool_reply(call("get_calendar_events", '{"date_from": "today", "calendars": ["school", "family"]}')),
        "Сегодня у тебя 2 урока и кружок «Робототехника» в 16:00.",
    )
    answer = await Agent(deps).run(session, child, "Какие у меня сегодня уроки?")
    assert answer.startswith("Сегодня у тебя")

    events = tool_results(deps)[0]["events"]
    assert [(e["start"][11:], e["title"], e["calendar_label"]) for e in events] == [
        ("08:30", "Математика (каб. 12)", "Школьный"),
        ("09:25", "Русский язык (каб. 14)", "Школьный"),
        ("16:00", "Робототехника", "Школьный"),
        ("19:00", "Ужин у бабушки", "Семейный"),
    ]
    assert events[0]["kind"] == "lesson" and events[0]["event_id"] is None
    assert events[2]["created_by_me"] is True and events[3]["created_by_me"] is False


async def test_homework_by_subject(session, deps, family):
    _, child = family
    deps.llm.queue(tool_reply(call("get_homework", '{"subject": "математика"}')), "По математике: № 245, 246.")
    await Agent(deps).run(session, child, "Что мне задали по математике?")
    assert tool_results(deps)[0] == {
        "class": "5А",
        "homework": [
            {"subject": "Математика", "for_lesson_on": "2026-11-30", "task": "№ 245, 246; повторить таблицу умножения"}
        ],
    }


async def test_tasks_from_mom_and_mark_done(session, deps, family):
    parent, child = family
    occurrence = await tasks.create_task(session, deps, parent, child, "помыть посуду", NOW + dt.timedelta(hours=7))
    deps.llm.queue(tool_reply(call("get_tasks")), "Мама поручила: помыть посуду (до 19:00).")
    await Agent(deps).run(session, child, "Какие задания от мамы?")
    active = tool_results(deps)[0]["active"]
    assert active[0]["description"] == "помыть посуду" and active[0]["from"] == "Мама"
    assert active[0]["deadline"] == "2026-11-27T19:00"

    # номер задания модель берёт из системного промпта, без лишнего вызова get_tasks
    deps.llm.queue(tool_reply(call("mark_task_done", json.dumps({"occurrence_id": occurrence.id}))), "Отлично, отметил!")
    await Agent(deps).run(session, child, "Сделал: помыть посуду")
    system = deps.llm.calls[-2]["messages"][0]["content"]
    assert f"{occurrence.id} — помыть посуду (срок 2026-11-27T19:00)" in system
    await session.refresh(occurrence)
    assert occurrence.status == OCC_DONE
    assert texts_for(deps, parent)[-1].startswith("✅ Петя отметил(а) выполнение: помыть посуду")


async def test_shopping_list(session, deps, family):
    parent, child = family
    await shopping.add_items(session, parent, ["молоко", "хлеб", "яблоки"])
    deps.llm.queue(tool_reply(call("get_shopping_list")), "Список покупок: молоко, хлеб, яблоки.")
    await Agent(deps).run(session, child, "Что купить в магазине?")
    assert [i["title"] for i in tool_results(deps)[0]["items"]] == ["молоко", "хлеб", "яблоки"]

    deps.llm.queue(tool_reply(call("mark_shopping_done", '{"names": ["молока", "хлеб"]}')), "Отметил.")
    await Agent(deps).run(session, child, "Купил молока и хлеб")
    assert tool_results(deps)[-1]["items"] == ["молоко", "хлеб"]
    assert texts_for(deps, parent)[-1] == "🛒 Петя купил(а): молоко, хлеб"
    assert [i.title for i in await shopping.list_items(session, parent)] == ["яблоки"]


async def test_weather_sends_only_city_to_model(session, deps, family):
    _, child = family
    deps.llm.queue(tool_reply(call("get_weather", '{"date": "tomorrow"}')), "Завтра +12°C, возможен дождь.")
    await Agent(deps).run(session, child, "Какая завтра погода?")
    result = tool_results(deps)[0]
    assert result["city"] == "Москва" and result["date"] == "2026-11-28"
    assert result["temperature_max"] == 12
    assert any("зонт" in tip for tip in result["recommendations"])
    assert any("куртка" in tip for tip in result["recommendations"])
    # координаты остались на сервере
    sent_to_model = json.dumps(deps.llm.calls, ensure_ascii=False, default=str)
    assert "55.75" not in sent_to_model and "latitude" not in sent_to_model
    assert deps.weather.requests == [(55.75, 37.62, dt.date(2026, 11, 28))]


async def test_homework_help_full_session_with_report(session, deps, family):
    parent, child = family
    questions = {
        "questions": [
            {"question": "Что показывает знаменатель дроби?", "expected_answer": "На сколько равных частей разделили целое"},
            {"question": "Какая дробь больше: 1/2 или 1/4?", "expected_answer": "1/2"},
            {"question": "Сколько четвертей в целом?", "expected_answer": "4"},
        ]
    }
    deps.llm.queue(
        tool_reply(
            call("explain_homework_topic", '{"topic": "обыкновенные дроби", "subject": "математика"}', "c1"),
            call("generate_control_questions", '{"topic": "обыкновенные дроби", "count": 3}', "c2"),
        ),
        "```json\n" + json.dumps(questions, ensure_ascii=False) + "\n```",  # вспомогательный запрос
        "Дробь — это часть целого... Вопросы: 1) ... 2) ... 3) ...",
    )
    await Agent(deps).run(session, child, "Объясни тему «обыкновенные дроби»")

    explain, generated = tool_results(deps)
    assert "не давай готовый ответ" in explain["guidelines"] and explain["grade"] == "5А"
    assert explain["current_homework_do_not_solve"] == ["№ 245, 246; повторить таблицу умножения"]
    assert generated["session_id"] == explain["session_id"]  # обе функции работают с одной сессией
    assert len(generated["questions"]) == 3 and "expected_answer" not in json.dumps(generated)
    assert deps.llm.calls[1]["aux"] is True and "5 класс" in deps.llm.calls[1]["messages"][1]["content"]

    hw = await session.get(HomeworkSession, explain["session_id"])
    assert hw.status == HW_AWAITING

    evaluation = {
        "items": [
            {"n": 1, "score": 1, "comment": "Верно!"},
            {"n": 2, "score": 0, "comment": "Чем больше знаменатель, тем меньше доля."},
            {"n": 3, "score": 1, "comment": "Правильно."},
        ],
        "summary": "Тему в целом понял.",
        "recommendations": "Повтори сравнение дробей.",
    }
    answers = ["на сколько частей поделили", "1/4", "4"]
    deps.llm.queue(
        tool_reply(call("evaluate_control_answers", json.dumps({"session_id": hw.id, "answers": answers}))),
        json.dumps(evaluation, ensure_ascii=False),
        "2 из 3 — хорошо! Во втором вопросе...",
    )
    await Agent(deps).run(session, child, "1) на сколько частей поделили 2) 1/4 3) 4")

    # перед ответом ребёнка модель видела активную сессию и вопросы в системном промпте
    system = [c for c in deps.llm.calls if not c["aux"]][-2]["messages"][0]["content"]
    assert f"session_id={hw.id}" in system and "Какая дробь больше" in system

    result = tool_results(deps)[-1]
    assert (result["score"], result["max_score"], result["mark"]) == (2.0, 3, 4)
    assert result["report_sent_to_parents"] is True
    await session.refresh(hw)
    assert hw.status == HW_EVALUATED and hw.answers == answers

    report = texts_for(deps, parent)[-1]
    for fragment in (
        "Отчёт по домашнему заданию — Петя",
        "Тема: обыкновенные дроби (математика)",
        "Результат: 2 из 3, оценка 4",
        "2. Какая дробь больше: 1/2 или 1/4?",
        "Ответ: 1/4",
        "❌ Ошибка: Чем больше знаменатель",
        "Рекомендации: Повтори сравнение дробей.",
    ):
        assert fragment in report


async def test_roles_limit_tools(session, deps, family):
    parent, child = family
    child_tools = {t["function"]["name"] for t in tools.schemas_for("child")}
    parent_tools = {t["function"]["name"] for t in tools.schemas_for("parent")}
    assert "create_task" not in child_tools and "get_reports" not in child_tools
    assert "mark_task_done" not in parent_tools and "create_recurring_task" in parent_tools

    # даже если модель попытается вызвать чужой инструмент, он не выполнится
    ctx = tools.ToolContext(session, deps, child)
    result = await tools.execute(ctx, "create_task", '{"description": "купить мне приставку"}')
    assert "недоступен" in result["error"]
    assert (await tools.execute(ctx, "get_weather", "не json"))["error"]
    assert "обязательных" in (await tools.execute(ctx, "mark_task_done", "{}"))["error"]


async def test_parent_creates_recurring_task_and_alarm(session, deps, family):
    parent, child = family
    ctx = tools.ToolContext(session, deps, parent)
    created = await tools.execute(
        ctx,
        "create_recurring_task",
        '{"description": "выносить мусор", "recurrence": "weekly", "weekdays": ["tue"], "time": "18:00"}',
    )
    assert created["repeat"] == "по вт в 18:00" and created["assignee"] == "Петя"

    alarm = await tools.execute(tools.ToolContext(session, deps, child), "set_alarm", '{"time": "7:00"}')
    assert alarm["at"] == "2026-11-28T07:00"  # сейчас 12:00, значит завтра
    weekdays = await tools.execute(
        tools.ToolContext(session, deps, child),
        "set_alarm",
        '{"time": "07:00", "repeat": "weekly", "weekdays": ["mon", "tue", "wed", "thu", "fri"]}',
    )
    assert weekdays["at"] == "2026-11-30T07:00" and weekdays["repeat"] == "по пн, вт, ср, чт, пт в 07:00"

    reminder = await tools.execute(ctx, "set_reminder", '{"text": "сделать математику", "at": "2026-11-27T16:00", "child": "Петя"}')
    assert reminder["for"] == "Петя" and reminder["text"] == "🔔 Напоминание от Мама: сделать математику"
    past = await tools.execute(ctx, "set_reminder", '{"text": "поздно", "at": "2026-11-27T08:00"}')
    assert "прошло" in past["error"]


async def test_history_is_saved_and_llm_failure_is_reported(session, deps, family):
    _, child = family
    deps.llm.queue("Привет, Петя!")
    assert await Agent(deps).run(session, child, "Привет") == "Привет, Петя!"
    assert await session.scalar(select(func.count(ChatMessage.id))) == 2

    deps.llm.queue("Чем помочь?")
    await Agent(deps).run(session, child, "Ещё раз привет")
    roles = [m["role"] for m in deps.llm.calls[-1]["messages"]]
    assert roles == ["system", "user", "assistant", "user"]

    deps.llm.queue(LLMError("timeout"))
    assert await Agent(deps).run(session, child, "Что сегодня?") == FAILED
    assert await session.scalar(select(func.count(ChatMessage.id))) == 4  # неудачный ход в историю не попал


async def test_homework_after_school_starts_from_tomorrow(session, deps, family):
    _, child = family
    deps.diary.entries.insert(0, {"subject": "История", "due_date": "2026-11-27", "text": "§ 12"})
    ctx = tools.ToolContext(session, deps, child)
    at_noon = await tools.execute(ctx, "get_homework", "{}")
    assert [h["for_lesson_on"] for h in at_noon["homework"]] == ["2026-11-27", "2026-11-28"]

    deps.clock.advance(hours=4)  # 16:00 — уроки закончились, сегодняшние задания уже не нужны
    after_school = await tools.execute(ctx, "get_homework", "{}")
    assert [h["for_lesson_on"] for h in after_school["homework"]] == ["2026-11-28", "2026-11-30"]
    by_date = await tools.execute(ctx, "get_homework", '{"date": "2026-11-27"}')
    assert [h["subject"] for h in by_date["homework"]] == ["История"]


async def test_guessed_session_id_and_empty_arguments_are_tolerated(session, deps, family):
    _, child = family
    ctx = tools.ToolContext(session, deps, child)
    old = await tools.execute(ctx, "explain_homework_topic", '{"topic": "проценты"}')
    questions = '{"questions": [{"question": "Что такое дробь?", "expected_answer": "часть целого"}, {"question": "Что такое знаменатель?", "expected_answer": "число под чертой"}]}'

    # модель угадала номер и попала в сессию по другой теме — вопросы привязываются к новой сессии по своей теме
    deps.llm.queue(questions)
    generated = await tools.execute(
        ctx, "generate_control_questions", f'{{"topic": "дроби", "session_id": {old["session_id"]}, "count": 2}}'
    )
    assert generated["session_id"] != old["session_id"] and len(generated["questions"]) == 2
    assert (await session.get(HomeworkSession, old["session_id"])).questions == []

    listing = await tools.execute(ctx, "get_calendar_events", '{"date_from": "", "child": "", "calendars": "school"}')
    assert listing["date_from"] == "2026-11-27" and len(listing["events"]) == 2
