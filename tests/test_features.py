"""Звёзды и награды, оценки, подготовка к контрольной, вечерний сбор, недельный отчёт, отметки, фото, статистика."""

import datetime as dt
import json

import pytest
from sqlalchemy import select

from assistant.db.models import HW_AWAITING, OCC_PENDING, TASK_ACTIVE, ChatMessage, PhotoTask, Reminder
from assistant.llm import tools
from assistant.llm.agent import PHOTO_WITHOUT_CAPTION, Agent
from assistant.llm.client import LLMError
from assistant.scheduler import Scheduler
from assistant.services import checkins, grades, homework, prep, stars, stats, tasks, views
from assistant.services.users import UserError
from tests.conftest import NOW, texts_for


def questions(*pairs) -> str:
    return json.dumps({"questions": [{"question": q, "expected_answer": a} for q, a in pairs]}, ensure_ascii=False)


def scores(*values) -> str:
    items = [{"n": i, "score": v, "comment": "разбор"} for i, v in enumerate(values, start=1)]
    return json.dumps({"items": items, "summary": "итог", "recommendations": "повторить"}, ensure_ascii=False)


# ----------------------------------------------------------------------------- звёзды и награды


async def test_stars_for_tasks_with_rework_and_rewards(session, deps, family):
    parent, child = family
    occurrence = await tasks.create_task(session, deps, parent, child, "убрать комнату", stars=3)
    assert "убрать комнату — за выполнение 3 звезды" in texts_for(deps, child)[-1]
    await tasks.mark_done(session, deps, child, occurrence.id)
    assert await stars.balance(session, child) == 3

    # родитель не засчитал: задание снова активно, звёзды сняты
    await tasks.reject_done(session, deps, parent, occurrence.id, "под кроватью пыль")
    assert await stars.balance(session, child) == 0
    assert occurrence.status == OCC_PENDING and occurrence.task.status == TASK_ACTIVE
    message = texts_for(deps, child)[-1]
    assert "вернул(а) задание на доработку: убрать комнату" in message and "под кроватью пыль" in message
    assert [o.id for o in await tasks.list_active(session, deps, child)] == [occurrence.id]
    with pytest.raises(UserError, match="отмеченное выполненным"):
        await tasks.reject_done(session, deps, parent, occurrence.id)

    await tasks.mark_done(session, deps, child, occurrence.id)
    await tasks.confirm_done(session, deps, parent, occurrence.id)
    assert await stars.balance(session, child) == 3  # подтверждение не начисляет второй раз

    reward = await stars.add_reward(session, parent, "Поход в кино", 5)
    with pytest.raises(UserError, match="Не хватает звёзд: нужно 5, у тебя 3"):
        await stars.claim(session, deps, child, reward.id)
    with pytest.raises(UserError):
        await stars.add_reward(session, child, "Приставка", 1)

    await stars.give(session, deps, parent, child, 4, "пятёрка по математике")
    assert "+4 звезды — пятёрка по математике. Теперь у тебя 7 звёзд." in texts_for(deps, child)[-1]

    request = await stars.claim(session, deps, child, reward.id)
    assert await stars.balance(session, child) == 2  # звёзды списаны сразу
    ask = [m for m in deps.notifier.sent if m.tg_id == parent.tg_id][-1]
    assert ask.text == "🎁 Петя просит награду «Поход в кино» за 5 звёзд."
    assert [data for _, data in ask.buttons[0]] == [f"rclaim:{request.id}:y", f"rclaim:{request.id}:n"]

    await stars.decide_claim(session, deps, parent, request.id, approve=False)
    assert await stars.balance(session, child) == 7
    assert "Звёзды вернулись: у тебя 7 звёзд" in texts_for(deps, child)[-1]
    with pytest.raises(UserError, match="уже принято"):
        await stars.decide_claim(session, deps, parent, request.id, approve=True)

    again = await stars.claim(session, deps, child, reward.id)
    await stars.decide_claim(session, deps, parent, again.id, approve=True)
    assert await stars.balance(session, child) == 2
    assert "подтвердил(а) награду «Поход в кино»" in texts_for(deps, child)[-1]

    assert await stars.earned_since(session, child, NOW - dt.timedelta(days=7)) == 7  # траты на награды не считаются
    assert [stars.plural(n) for n in (1, 2, 5, 11, 21, 104)] == [
        "1 звезда", "2 звезды", "5 звёзд", "11 звёзд", "21 звезда", "104 звезды",
    ]


async def test_control_questions_give_stars(session, deps, family):
    parent, child = family
    hw = await homework.start_session(session, deps, child, "дроби")
    deps.llm.queue(questions(("Вопрос 1", "а"), ("Вопрос 2", "б")))
    await homework.generate_questions(session, deps, child, "дроби", 2)
    deps.llm.queue(scores(1, 1))
    done = await homework.evaluate(session, deps, child, hw.id, ["а", "б"])
    assert (done.evaluation["mark"], done.evaluation["stars"]) == (5, 3)
    assert await stars.balance(session, child) == 3
    assert "⭐ Получено: 3 звезды" in texts_for(deps, parent)[-1]


# ----------------------------------------------------------------------------- отметки


async def test_checkins_notify_parents(session, deps, family):
    parent, child = family
    assert checkins.place_from_phrase("Я дома!") == "home"
    assert checkins.place_from_phrase("я вышел из школы") == "on_the_way"
    assert checkins.place_from_phrase("я дома сделал уроки") is None  # длинные фразы разбирает модель

    await checkins.add(session, deps, child, "school")
    assert texts_for(deps, parent)[-1] == "📍 Петя: 🏫 в школе, 12:00"
    with pytest.raises(UserError):
        await checkins.add(session, deps, parent, "home")

    text, no_buttons = await views.checkin_text(session, deps, parent)
    assert "• Петя: 🏫 в школе (сегодня в 12:00)" in text and no_buttons is None
    _, child_buttons = await views.checkin_text(session, deps, child)
    assert [data for _, data in child_buttons[0]] == ["ci:school", "ci:on_the_way", "ci:home"]


# ----------------------------------------------------------------------------- оценки


async def test_grades_dynamics_and_parent_notifications(session, deps, family):
    parent, child = family
    diary = deps.diary
    for date, value in [("2026-11-03", 3), ("2026-11-05", 3), ("2026-11-10", 4), ("2026-11-17", 4), ("2026-11-20", 5), ("2026-11-25", 5)]:
        diary.add_grade("Математика", date, value)
    diary.add_grade("Русский язык", "2026-11-24", 4)

    entries = await grades.fetch(session, deps, child)
    assert (child.diary_student_id, child.last_grade_id) == (1, 7)  # уже стоявшие оценки новыми не считаются
    summary = grades.summarize(entries, dt.date(2026, 11, 27))
    assert summary.trend == "up" and summary.average == 4.0
    text = grades.render(child, summary, for_child=True)
    for fragment in (
        "Средний балл: 4,0 ↗",
        "За последние две недели стало лучше",
        "Математика: 3 3 4 4 5 5 — ср. 4,0 ↗",
        "Русский язык: 4 — ср. 4,0",
        "• 25.11 Математика — 5 (ответ на уроке)",
    ):
        assert fragment in text

    assert await grades.notify_new(session, deps) == 0
    diary.add_grade("Математика", "2026-11-27", 2, "контрольная работа", "не решил задачу 3")
    assert await grades.notify_new(session, deps) == 1
    assert texts_for(deps, parent)[-1] == "📊 Петя — новая оценка: Математика — 2 (контрольная работа) — не решил задачу 3"
    assert await grades.notify_new(session, deps) == 0  # об одной оценке сообщаем один раз

    diary.add_grade("Русский язык", "2026-11-27", 5)
    diary.add_grade("История", "2026-11-27", 4)
    deps.clock.now = dt.datetime(2026, 11, 27, 20, 0)  # 23:00 — ночью не беспокоим
    assert await grades.notify_new(session, deps) == 0
    deps.clock.now = dt.datetime(2026, 11, 28, 6, 0)  # 09:00
    assert await grades.notify_new(session, deps) == 1
    assert texts_for(deps, parent)[-1] == "📊 Петя — новые оценки:\n• Русский язык — 5 (ответ на уроке)\n• История — 4 (ответ на уроке)"

    diary.available = False
    assert "недоступен" in await views.grades_text(session, deps, parent)
    assert await grades.notify_new(session, deps) == 0


# ----------------------------------------------------------------------------- подготовка к контрольной


async def test_test_prep_plans_reminders_and_targets_weak_spots(session, deps, family):
    parent, child = family
    with pytest.raises(UserError, match="не раньше завтрашнего"):
        await prep.create(session, deps, child, child, "дроби", dt.date(2026, 11, 27))

    item, days = await prep.create(session, deps, child, child, "дроби", dt.date(2026, 12, 1), "математика")
    assert [d.isoformat() for d in days] == ["2026-11-27", "2026-11-28", "2026-11-29", "2026-11-30"]
    planned = list(await session.scalars(select(Reminder).where(Reminder.kind == "prep").order_by(Reminder.fire_at)))
    assert len(planned) == 5
    assert planned[0].fire_at == dt.datetime(2026, 11, 27, 14, 0) and "до неё 4 дня" in planned[0].text
    assert planned[-1].fire_at == dt.datetime(2026, 12, 1, 4, 15)
    assert planned[-1].text.startswith("🍀 Сегодня контрольная: «дроби»")
    assert "Петя готовится к контрольной «дроби» (вт, 1 декабря)" in texts_for(deps, parent)[-1]

    deps.llm.queue(questions(("Сравни 1/2 и 1/3", "1/2 больше"), ("Сократи 2/4", "1/2"), ("Сколько третей в целом?", "3")))
    first = await prep.practice(session, deps, child, item.id)
    assert first.prep_id == item.id and first.status == HW_AWAITING and len(first.questions) == 3
    deps.llm.queue(scores(0, 1, 1))
    await homework.evaluate(session, deps, child, first.id, ["1/3", "1/2", "3"])

    # накануне контрольной: пять вопросов и упор на то, в чём была ошибка
    deps.clock.now = dt.datetime(2026, 11, 30, 12, 0)
    deps.llm.queue(questions(*[(f"Вопрос {i}", "ответ") for i in range(1, 6)]))
    second = await prep.practice(session, deps, child, item.id)
    request = deps.llm.calls[-1]["messages"][1]["content"]
    assert "Количество вопросов: 5" in request and "Сравни 1/2 и 1/3" in request and "Сократи 2/4" not in request
    assert len(second.questions) == 5

    state = await prep.progress(session, deps, item, child)
    assert (state.sessions, state.last_mark, state.days_left) == (1, 4, 1)
    assert prep.describe(state) == "«дроби» — вт, 1 декабря (завтра); занятий: 1, последняя оценка 4"

    await prep.cancel(session, deps, child, item.id)
    left = await session.scalars(select(Reminder).where(Reminder.kind == "prep", Reminder.status == "scheduled"))
    assert list(left) == [] and await prep.active(session, deps, child) == []

    await prep.create(session, deps, parent, child, "уравнения", dt.date(2026, 12, 3))
    assert "Мама попросил(а) подготовиться к контрольной «уравнения»" in texts_for(deps, child)[-1]


# ----------------------------------------------------------------------------- вечерний сбор и недельный отчёт


async def test_evening_checklist_is_sent_once(session, deps, family, session_factory):
    parent, child = family
    deps.diary.lessons = [
        {"number": 1, "subject": "Математика", "start": "08:30", "end": "09:15", "room": "12"},
        {"number": 2, "subject": "Физкультура", "start": "09:25", "end": "10:10", "room": "спортзал"},
        {"number": 3, "subject": "ИЗО", "start": "10:25", "end": "11:10", "room": "3"},
    ]
    assert await views.tomorrow_text(session, deps, child) is None  # пятница: завтра ни уроков, ни событий

    deps.clock.now = dt.datetime(2026, 11, 29, 17, 0)  # воскресенье, 20:00
    await tasks.create_task(session, deps, parent, child, "полить цветы")
    text = await views.tomorrow_text(session, deps, child)
    for fragment in (
        "🎒 Завтра, пн, 30 ноября",
        "Уроки с 08:30 до 11:10:",
        "2. Физкультура",
        "• учебники и тетради: Математика\n",
        "• спортивную форму и кроссовки — физкультура",
        "• альбом, краски и кисти — изо",
        "Домашка к завтра:\n• Математика: № 245, 246",
        "Ещё не сделано:\n• полить цветы",
        "🌤 Москва:",
    ):
        assert fragment in text

    await session.commit()
    deps.notifier.sent.clear()
    scheduler = Scheduler(session_factory, deps)
    await scheduler.tick()
    await scheduler.tick()
    assert len([t for t in texts_for(deps, child) if t.startswith("🎒")]) == 1
    assert [t for t in texts_for(deps, parent) if t.startswith("🎒")] == []  # у родителя вечерний сбор выключен

    ctx = tools.ToolContext(session, deps, child)
    assert (await tools.execute(ctx, "set_evening_reminder", '{"time": "19:30"}'))["evening_time"] == "19:30"
    assert (await tools.execute(ctx, "set_evening_reminder", '{"enabled": false}'))["evening_time"] is None
    assert "🎒 Завтра" in (await tools.execute(ctx, "get_tomorrow_checklist", "{}"))["checklist"]


async def test_weekly_report_on_sunday(session, deps, family, session_factory):
    parent, child = family
    occurrence = await tasks.create_task(session, deps, parent, child, "помыть посуду", stars=2)
    await tasks.mark_done(session, deps, child, occurrence.id)
    deps.diary.add_grade("Математика", "2026-11-26", 5)
    deps.diary.add_grade("Русский язык", "2026-11-27", 3)
    await session.commit()

    scheduler = Scheduler(session_factory, deps)
    await scheduler.tick()  # пятница — отчёта нет
    assert not any(t.startswith("🗓") for t in texts_for(deps, parent))

    deps.clock.now = dt.datetime(2026, 11, 29, 16, 5)  # воскресенье, 19:05
    deps.llm.queue_aux("Петя стабильно выполняет задания. Обратите внимание на русский язык.")
    await scheduler.tick()
    await scheduler.tick()
    weekly = [t for t in texts_for(deps, parent) if t.startswith("🗓")]
    assert len(weekly) == 1
    for fragment in (
        "🗓 Итоги недели — Петя (23.11–29.11)",
        "✅ Задания: выполнено 1",
        "⭐ Звёзды: +2 за неделю, сейчас 2",
        "📘 Контрольные вопросы: не проходил(а)",
        "📊 Оценки за неделю: Математика 5, Русский язык 3",
        "💡 Петя стабильно выполняет задания.",
    ):
        assert fragment in weekly[0]


# ----------------------------------------------------------------------------- фото задачи


async def test_photo_task_keeps_transcript_for_follow_up_questions(session, deps, family):
    _, child = family
    deps.llm.queue_aux("№ 312. Яблонь 48, груш 3/8 от числа яблонь. Сколько всего деревьев?")
    deps.llm.queue("В задаче нужно найти общее число деревьев. С чего начнём?")
    answer = await Agent(deps).run(session, child, "помоги", image=b"\xff\xd8fakejpeg")
    assert answer.startswith("В задаче нужно найти")

    main = next(c for c in deps.llm.calls if not c["aux"])
    content = main["messages"][-1]["content"]
    assert content[0] == {"type": "text", "text": "помоги"}
    assert content[1]["image_url"]["url"].startswith("data:image/jpeg;base64,/9hmYWtl")
    assert "Готовое решение и ответ не давай" in main["messages"][0]["content"]
    transcriber = next(c for c in deps.llm.calls if c["aux"])
    assert "Ничего не решай" in transcriber["messages"][0]["content"]

    # в истории хранится текст с фото, а не сама картинка
    stored = [row.payload for row in await session.scalars(select(ChatMessage).order_by(ChatMessage.id))]
    assert stored[0]["content"] == (
        "помоги\n[К сообщению было приложено фото. На нём:\n"
        "№ 312. Яблонь 48, груш 3/8 от числа яблонь. Сколько всего деревьев?]"
    )
    assert "base64" not in json.dumps(stored)
    assert (await session.scalar(select(PhotoTask))).transcript.startswith("№ 312")

    deps.llm.queue("Подсказка: сначала найди, сколько груш.")
    await Agent(deps).run(session, child, "не понимаю, с чего начать")
    assert "Яблонь 48" in deps.llm.calls[-1]["messages"][1]["content"]  # уточняющий вопрос видит условие

    # фото без подписи, распознать текст не удалось — диалог всё равно продолжается
    deps.llm.queue_aux(LLMError("vision down"))
    deps.llm.queue("Не могу разобрать фото, пересними ближе.")
    await Agent(deps).run(session, child, "", image=b"x", mime="image/png")
    last = [c for c in deps.llm.calls if not c["aux"]][-1]["messages"][-1]["content"]
    assert last[0]["text"] == PHOTO_WITHOUT_CAPTION and last[1]["image_url"]["url"].startswith("data:image/png;base64,")
    users_said = [m["content"] for m in [r.payload for r in await session.scalars(select(ChatMessage).order_by(ChatMessage.id))] if m["role"] == "user"]
    assert users_said[-1] == "[К сообщению было приложено фото; его текст распознать не удалось.]"


# ----------------------------------------------------------------------------- инструменты и статистика


async def test_tools_for_new_features(session, deps, family):
    parent, child = family
    as_parent, as_child = tools.ToolContext(session, deps, parent), tools.ToolContext(session, deps, child)

    created = await tools.execute(as_parent, "create_task", '{"description": "убрать комнату", "stars": 3}')
    occurrence_id = created["task"]["occurrence_id"]
    assert created["task"]["stars"] == 3
    done = await tools.execute(as_child, "mark_task_done", json.dumps({"occurrence_id": occurrence_id}))
    assert (done["stars_earned"], done["stars_balance"]) == (3, 3)
    returned = await tools.execute(as_parent, "reject_task_done", json.dumps({"occurrence_id": occurrence_id, "comment": "доделай"}))
    assert returned["status"] == "returned" and returned["task"]["status"] == "pending"

    reward = await tools.execute(as_parent, "add_reward", '{"title": "Кино", "cost": 2}')
    await tools.execute(as_parent, "give_stars", '{"amount": 2, "reason": "помог бабушке"}')
    info = await tools.execute(as_child, "get_stars", "{}")
    assert info["balances"][0]["stars"] == 2
    assert info["rewards"] == [{"reward_id": reward["reward_id"], "title": "Кино", "cost": 2}]
    claimed = await tools.execute(as_child, "claim_reward", json.dumps({"reward_id": reward["reward_id"]}))
    assert claimed["stars_balance"] == 0
    assert "недоступен" in (await tools.execute(as_child, "add_reward", '{"title": "Приставка", "cost": 1}'))["error"]

    planned = await tools.execute(as_parent, "plan_test_prep", '{"topic": "дроби", "test_date": "2026-12-01", "child": "Петя"}')
    assert planned["days_left"] == 4 and len(planned["practice_days"]) == 4
    assert (await tools.execute(as_child, "get_test_preps", "{}"))["preps"][0]["prep_id"] == planned["prep_id"]
    deps.llm.queue(questions(("Вопрос 1", "а"), ("Вопрос 2", "б")))
    practice = await tools.execute(as_child, "start_prep_practice", json.dumps({"prep_id": planned["prep_id"]}))
    assert practice["questions"] == ["Вопрос 1", "Вопрос 2"] and "expected_answer" not in json.dumps(practice)

    assert (await tools.execute(as_child, "check_in", '{"place": "home"}'))["place"] == "🏠 дома"
    assert (await tools.execute(as_parent, "get_last_checkin", "{}"))["at"] == "2026-11-27T12:00"

    deps.diary.add_grade("Математика", "2026-11-26", 5)
    marks = await tools.execute(as_child, "get_grades", '{"subject": "математика"}')
    assert marks["average"] == 5 and marks["subjects"][0]["grades"] == [5]
    assert (await tools.execute(as_parent, "set_weekly_report", '{"enabled": false}'))["weekly_time"] is None

    # модель видит идущую подготовку в контексте ребёнка
    from assistant.llm.prompts import build_system_prompt

    assert f"prep_id={planned['prep_id']}" in await build_system_prompt(as_child)

    child.last_seen_at = NOW
    report = await stats.collect(session, deps)
    for fragment in (
        "Семей: 1",
        "Пользователей: 2 (родителей 1, детей 1)",
        "Активны за сутки: 1",
        "Заданий создано: 1, выполнено: 0",
        "Подготовок к контрольным: 1",
        "Звёзд начислено: 5, наград запрошено: 1",
        "Отметок «в школе / дома»: 1",
    ):
        assert fragment in report


async def test_child_context_shows_fresh_stars_and_rewards(session, deps, family):
    """Баланс меняется вне диалога (бонус от родителя), поэтому модель получает его в контексте каждого хода."""
    from assistant.llm.prompts import build_system_prompt

    parent, child = family
    reward = await stars.add_reward(session, parent, "Кино", 5)
    await stars.give(session, deps, parent, child, 5, "бонус")
    prompt = await build_system_prompt(tools.ToolContext(session, deps, child))
    assert f"Звёзд у ребёнка сейчас: 5. Награды: reward_id={reward.id} «Кино» за 5." in prompt
    assert "Не опирайся на числа из своих прошлых ответов" in prompt
    assert "Звёзд у ребёнка" not in await build_system_prompt(tools.ToolContext(session, deps, parent))


async def test_database_stays_writable_while_questions_are_generated(session, deps, family, session_factory):
    """Вложенный запрос к модели (составление вопросов) не должен держать блокировку базы."""
    import asyncio

    from assistant.llm.client import LLMReply
    from assistant.services import users

    parent, child = family
    started, release = asyncio.Event(), asyncio.Event()

    class SlowModel:
        async def chat(self, messages, tools=None, aux=False) -> LLMReply:  # noqa: ANN001
            started.set()
            await release.wait()
            return LLMReply(content=questions(("Вопрос 1", "а"), ("Вопрос 2", "б")))

    deps.llm = SlowModel()

    async def generate() -> int:
        async with session_factory() as own:
            kid = await users.get_by_tg(own, child.tg_id)
            hw = await homework.generate_questions(own, deps, kid, "дроби", 2)
            await own.commit()
            return len(hw.questions)

    job = asyncio.create_task(generate())
    await asyncio.wait_for(started.wait(), 5)
    # сессия по теме уже создана и записана, модель ещё «думает» — другой пользователь спокойно пишет в базу
    await asyncio.wait_for(tasks.create_task(session, deps, parent, child, "помыть посуду"), 3)
    await asyncio.wait_for(session.commit(), 3)
    release.set()
    assert await job == 2
