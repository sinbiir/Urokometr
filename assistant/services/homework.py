"""Помощь с домашними заданиями: сессии, контрольные вопросы, проверка и отчёт родителю."""

from __future__ import annotations

import datetime as dt

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from assistant.db.models import (
    HW_AWAITING,
    HW_EVALUATED,
    HW_EXPLAINING,
    HomeworkSession,
    User,
)
from assistant.deps import Deps
from assistant.llm.client import LLMError, chat_json
from assistant.services import stars
from assistant.services.users import UserError, grade_number, parents_of
from assistant.timeutil import get_tz, to_local

ACTIVE_WINDOW = dt.timedelta(hours=6)
SCHOOL_DAY_ENDS = dt.time(14, 0)
MIN_QUESTIONS, MAX_QUESTIONS = 2, 5

GUIDELINES = (
    "Объясни тему простыми словами для этого класса: суть, пошаговый пример на ДРУГИХ числах или данных, "
    "типичные ошибки. Не решай само домашнее задание и не давай готовый ответ на него — наводи вопросами. "
    "После объяснения задай контрольные вопросы из generate_control_questions и попроси ответить на них."
)

_QUESTIONS_SYSTEM = (
    "Ты — школьный учитель. Составь контрольные вопросы, которые проверяют понимание темы, а не заучивание. "
    "Вопросы должны соответствовать возрасту ученика, быть короткими и иметь однозначный проверяемый ответ. "
    "Не используй задания из домашней работы ученика. Ответь строго одним JSON-объектом без пояснений: "
    '{"questions": [{"question": "текст вопроса", "expected_answer": "краткий эталонный ответ"}]}'
)

_EVALUATE_SYSTEM = (
    "Ты — доброжелательный школьный учитель, проверяешь ответы ученика на контрольные вопросы. "
    "Для каждого вопроса поставь score: 1 — верно, 0.5 — частично верно, 0 — неверно или нет ответа. "
    "В comment коротко объясни ошибку и подскажи, как рассуждать правильно; если всё верно — похвали одной фразой. "
    "Обращайся к ученику на «ты». Ответь строго одним JSON-объектом без пояснений: "
    '{"items": [{"n": 1, "score": 1, "comment": "..."}], "summary": "общий вывод в 1-2 предложениях", '
    '"recommendations": "что повторить"}'
)


def _require_llm(deps: Deps):
    if deps.llm is None:
        raise UserError("Помощь с домашними заданиями недоступна: не настроена языковая модель.")
    return deps.llm


def _grade_text(hw: HomeworkSession) -> str:
    number = grade_number(hw.grade)
    return f"{number} класс" if number else "школьник"


async def active_session(session: AsyncSession, deps: Deps, child: User) -> HomeworkSession | None:
    """Последняя незавершённая сессия ребёнка за последние часы."""
    return await session.scalar(
        select(HomeworkSession)
        .where(
            HomeworkSession.child_id == child.id,
            HomeworkSession.status.in_([HW_EXPLAINING, HW_AWAITING]),
            HomeworkSession.created_at >= deps.now() - ACTIVE_WINDOW,
        )
        .order_by(HomeworkSession.id.desc())
    )


async def start_session(
    session: AsyncSession,
    deps: Deps,
    child: User,
    topic: str,
    subject: str | None = None,
    grade: str | None = None,
) -> HomeworkSession:
    """Открывает сессию по теме. Повторный вызов по той же теме возвращает уже открытую."""
    if not child.is_child:
        raise UserError("Сессии с контрольными вопросами ведутся только для ребёнка.")
    current = await active_session(session, deps, child)
    if current is not None and current.topic.lower() == topic.strip().lower() and current.status == HW_EXPLAINING:
        return current
    hw = HomeworkSession(
        family_id=child.family_id,
        child_id=child.id,
        topic=topic.strip()[:256],
        subject=subject,
        grade=grade or child.grade,
        created_at=deps.now(),
    )
    session.add(hw)
    await session.flush()
    return hw


async def get_session(session: AsyncSession, user: User, session_id: int) -> HomeworkSession:
    hw = await session.get(HomeworkSession, session_id)
    if hw is None or hw.family_id != user.family_id or (user.is_child and hw.child_id != user.id):
        raise UserError("Сессия по домашнему заданию не найдена.")
    return hw


async def generate_questions(
    session: AsyncSession, deps: Deps, child: User, topic: str, count: int = 3, session_id: int | None = None
) -> HomeworkSession:
    _require_llm(deps)
    # Модель иногда вызывает этот инструмент одновременно с explain_homework_topic и номер сессии угадывает.
    # Чужой или не подходящий по теме номер игнорируем и берём открытую сессию по теме.
    hw = await session.get(HomeworkSession, session_id) if session_id is not None else None
    fits = (
        hw is not None
        and hw.child_id == child.id
        and hw.status != HW_EVALUATED
        and hw.topic.lower() == topic.strip().lower()
    )
    if not fits:
        hw = await start_session(session, deps, child, topic)

    return await fill_questions(session, deps, hw, count)


async def fill_questions(
    session: AsyncSession, deps: Deps, hw: HomeworkSession, count: int, focus: list[str] | None = None
) -> HomeworkSession:
    """Составляет контрольные вопросы для сессии. focus — вопросы, на которых ученик ошибался раньше."""
    llm = _require_llm(deps)
    count = max(MIN_QUESTIONS, min(MAX_QUESTIONS, int(count or 3)))
    request = f"Тема: {hw.topic}\nПредмет: {hw.subject or 'не указан'}\nУченик: {_grade_text(hw)}\nКоличество вопросов: {count}"
    if focus:
        request += (
            "\n\nРаньше ученик ошибался в таких вопросах — включи похожие по смыслу, но с другими числами и формулировками:\n"
            + "\n".join(f"- {question}" for question in focus[:6])
        )
    await session.commit()  # перед долгим запросом к модели не держим блокировку базы
    try:
        data = await chat_json(llm, _QUESTIONS_SYSTEM, request)
    except LLMError as exc:
        raise UserError("Не получилось составить контрольные вопросы, попробуй ещё раз чуть позже.") from exc
    questions = [
        {"question": str(q["question"]).strip(), "expected_answer": str(q.get("expected_answer", "")).strip()}
        for q in data.get("questions", [])
        if isinstance(q, dict) and q.get("question")
    ][:MAX_QUESTIONS]
    if len(questions) < MIN_QUESTIONS:
        raise UserError("Не получилось составить контрольные вопросы, попробуй ещё раз чуть позже.")
    hw.questions = questions
    hw.answers = []
    hw.status = HW_AWAITING
    return hw


def mistakes(hw: HomeworkSession) -> list[str]:
    """Вопросы сессии, на которые ученик ответил неверно или частично."""
    scores = {item["n"]: item["score"] for item in (hw.evaluation or {}).get("items", [])}
    return [q["question"] for i, q in enumerate(hw.questions, start=1) if scores.get(i, 1) < 1]


def _mark(score: float, total: int) -> int:
    share = score / total if total else 0
    if share >= 0.85:
        return 5
    if share >= 0.65:
        return 4
    if share >= 0.45:
        return 3
    return 2


async def evaluate(
    session: AsyncSession, deps: Deps, child: User, session_id: int, answers: list[str]
) -> HomeworkSession:
    """Проверяет ответы, сохраняет результат и сразу отправляет отчёт родителям."""
    llm = _require_llm(deps)
    hw = await get_session(session, child, session_id)
    if not hw.questions:
        raise UserError("В этой сессии ещё нет контрольных вопросов.")
    if hw.status == HW_EVALUATED:
        raise UserError("Ответы в этой сессии уже проверены.")

    total = len(hw.questions)
    answers = [str(a).strip() for a in answers][:total]
    answers += ["(нет ответа)"] * (total - len(answers))

    blocks = [
        f"Вопрос {i}: {q['question']}\nЭталонный ответ: {q['expected_answer']}\nОтвет ученика: {a}"
        for i, (q, a) in enumerate(zip(hw.questions, answers), start=1)
    ]
    request = f"Тема: {hw.topic}\nУченик: {_grade_text(hw)}\n\n" + "\n\n".join(blocks)
    await session.commit()  # перед долгим запросом к модели не держим блокировку базы
    try:
        data = await chat_json(llm, _EVALUATE_SYSTEM, request)
    except LLMError as exc:
        raise UserError("Не получилось проверить ответы, попробуй ещё раз чуть позже.") from exc

    by_number = {}
    for item in data.get("items", []):
        if isinstance(item, dict):
            try:
                by_number[int(item.get("n"))] = item
            except (TypeError, ValueError):
                continue
    items = []
    for i in range(1, total + 1):
        raw = by_number.get(i, {})
        try:
            score = min(1.0, max(0.0, float(raw.get("score", 0))))
        except (TypeError, ValueError):
            score = 0.0
        items.append({"n": i, "score": round(score * 2) / 2, "comment": str(raw.get("comment", "")).strip()})

    score = sum(item["score"] for item in items)
    hw.answers = answers
    hw.evaluation = {
        "items": items,
        "score": score,
        "max_score": total,
        "mark": _mark(score, total),
        "summary": str(data.get("summary", "")).strip(),
        "recommendations": str(data.get("recommendations", "")).strip(),
    }
    hw.status = HW_EVALUATED
    hw.finished_at = deps.now()
    earned = await stars.award_once(
        session, deps, child, stars.STARS_BY_MARK.get(hw.evaluation["mark"], 0), f"Контрольные вопросы: {hw.topic}", f"hw:{hw.id}"
    )
    hw.evaluation = {**hw.evaluation, "stars": earned}
    await send_report(session, deps, hw)
    return hw


def _num(value: float) -> str:
    return f"{value:g}".replace(".", ",")


def report_text(hw: HomeworkSession, child: User, tz) -> str:  # noqa: ANN001
    """Отчёт для родителя: тема, вопросы, ответы, результат, ошибки, дата и время."""
    result = hw.evaluation or {}
    finished = to_local(hw.finished_at or hw.created_at, tz)
    subject = f" ({hw.subject})" if hw.subject else ""
    lines = [
        f"📘 Отчёт по домашнему заданию — {child.name}",
        f"Тема: {hw.topic}{subject}",
        f"Дата: {finished:%d.%m.%Y %H:%M}",
        f"Результат: {_num(result.get('score', 0))} из {result.get('max_score', len(hw.questions))}, "
        f"оценка {result.get('mark', '—')}",
    ]
    if result.get("stars"):
        lines.append(f"⭐ Получено: {stars.plural(result['stars'])}")
    lines.append("")
    answers = hw.answers or []
    for index, question in enumerate(hw.questions, start=1):
        item = next((i for i in result.get("items", []) if i["n"] == index), {"score": 0, "comment": ""})
        verdict = {1.0: "✅ Верно", 0.5: "⚠️ Частично"}.get(item["score"], "❌ Ошибка")
        answer = answers[index - 1] if index <= len(answers) else "(нет ответа)"
        lines.append(f"{index}. {question['question']}")
        lines.append(f"   Ответ: {answer}")
        lines.append(f"   {verdict}" + (f": {item['comment']}" if item["comment"] else ""))
    if result.get("summary"):
        lines += ["", f"Итог: {result['summary']}"]
    if result.get("recommendations"):
        lines.append(f"Рекомендации: {result['recommendations']}")
    return "\n".join(lines)


async def send_report(session: AsyncSession, deps: Deps, hw: HomeworkSession, force: bool = False) -> int:
    """Отправляет отчёт родителям. Без force повторно не отправляет. Возвращает число получателей."""
    if hw.status != HW_EVALUATED:
        raise UserError("Отчёт можно отправить после проверки ответов.")
    if hw.report_sent_at is not None and not force:
        return 0
    child = await session.get(User, hw.child_id)
    parents = await parents_of(session, child)
    for parent in parents:
        tz = get_tz(parent.timezone, deps.settings.default_timezone)
        await deps.notifier.send(session, parent, report_text(hw, child, tz), kind="homework_report")
    hw.report_sent_at = deps.now()
    return len(parents)


async def recent_sessions(session: AsyncSession, child: User, since: dt.datetime) -> list[HomeworkSession]:
    result = await session.scalars(
        select(HomeworkSession)
        .where(
            HomeworkSession.child_id == child.id,
            HomeworkSession.status == HW_EVALUATED,
            HomeworkSession.finished_at >= since,
        )
        .order_by(HomeworkSession.finished_at.desc())
    )
    return list(result)


async def upcoming_from_diary(deps: Deps, child: User, subject: str | None = None, days: int = 2) -> list[dict]:
    """Задания из дневника к ближайшим урокам. После окончания занятий «ближайшие» — начиная с завтра."""
    local = to_local(deps.now(), get_tz(child.timezone, deps.settings.default_timezone))
    first = local.date() if local.time() < SCHOOL_DAY_ENDS else local.date() + dt.timedelta(days=1)
    entries = await deps.diary.homework(child.grade, first, first + dt.timedelta(days=7), subject)
    nearest = sorted({e["due_date"] for e in entries})[:days]
    chosen = [e for e in entries if e["due_date"] in nearest]
    return sorted(chosen, key=lambda e: (e["due_date"], e["subject"]))
