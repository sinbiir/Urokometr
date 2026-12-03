"""Агент: цикл «модель -> вызовы инструментов -> модель», пока не получится текстовый ответ."""

from __future__ import annotations

import asyncio
import base64
import datetime as dt
import json
import logging

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from assistant.db.models import ChatMessage, PhotoTask, User
from assistant.deps import Deps
from assistant.llm import tools
from assistant.llm.client import LLMError
from assistant.llm.prompts import build_system_prompt

log = logging.getLogger(__name__)

HISTORY_MAX_AGE = dt.timedelta(hours=24)
NOT_CONFIGURED = (
    "Свободный диалог пока недоступен: не настроена языковая модель. "
    "Команды работают как обычно — список в /help."
)
PHOTO_WITHOUT_CAPTION = "Вот фото. Посмотри, что на нём, и помоги."
TRANSCRIBE_SYSTEM = (
    "Перепиши дословно всё, что видно на фото: условие задачи, числа, формулы, варианты ответа. "
    "Рисунок, чертёж, таблицу или график опиши словами со всеми подписями и величинами. "
    "Если на фото решение ученика — перепиши его по шагам ровно так, как написано, включая ошибки. "
    "Ничего не решай, не исправляй и не комментируй. Если текст неразборчив — так и напиши."
)
FAILED = "Не получилось получить ответ от модели. Попробуй ещё раз чуть позже."
FAILED_AFTER_ACTIONS = (
    "Действие выполнено, но связный ответ составить не удалось. Проверь результат командами /tasks, /today или /shopping."
)


async def load_history(session: AsyncSession, deps: Deps, user_id: int) -> list[dict]:
    rows = await session.scalars(
        select(ChatMessage)
        .where(ChatMessage.user_id == user_id, ChatMessage.created_at >= deps.now() - HISTORY_MAX_AGE)
        .order_by(ChatMessage.id.desc())
        .limit(deps.settings.history_messages)
    )
    messages = [row.payload for row in reversed(list(rows))]
    # История должна начинаться с реплики пользователя, иначе ответы инструментов останутся без своих вызовов.
    while messages and messages[0].get("role") != "user":
        messages.pop(0)
    return messages


class Agent:
    def __init__(self, deps: Deps) -> None:
        self._deps = deps

    async def _transcribe(self, image_url: str) -> str:
        """Дословно переписывает содержимое фото. Нужен, чтобы хранить в истории текст, а не картинку."""
        reply = await self._deps.llm.chat(
            [
                {"role": "system", "content": TRANSCRIBE_SYSTEM},
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "Перепиши, что на фото."},
                        {"type": "image_url", "image_url": {"url": image_url}},
                    ],
                },
            ],
            aux=True,
        )
        return (reply.content or "").strip()

    async def run(
        self,
        session: AsyncSession,
        user: User,
        text: str,
        image: bytes | None = None,
        mime: str = "image/jpeg",
    ) -> str:
        """Ход диалога. image — фото от пользователя (задача из учебника, решение в тетради)."""
        deps = self._deps
        if deps.llm is None:
            return NOT_CONFIGURED
        ctx = tools.ToolContext(session=session, deps=deps, user=user)
        schemas = tools.schemas_for(user.role)
        history = await load_history(session, deps, user.id)
        text = text.strip()
        transcript_job: asyncio.Task | None = None
        if image:
            image_url = f"data:{mime};base64,{base64.b64encode(image).decode()}"
            content: str | list = [
                {"type": "text", "text": text or PHOTO_WITHOUT_CAPTION},
                {"type": "image_url", "image_url": {"url": image_url}},
            ]
            # Распознаём текст с фото параллельно с основным ответом: на время ответа это не влияет.
            transcript_job = asyncio.create_task(self._transcribe(image_url))
        else:
            content = text
        turn: list[dict] = [{"role": "user", "content": content}]
        actions = 0
        answer: str | None = None

        try:
            for step in range(deps.settings.agent_max_steps):
                # Контекст (активные задания, идущая проверка) меняется после вызовов инструментов.
                system = {"role": "system", "content": await build_system_prompt(ctx)}
                last_step = step == deps.settings.agent_max_steps - 1
                # Модель отвечает секундами. На это время нельзя оставлять незавершённую запись:
                # SQLite пускает одного пишущего, и остальные пользователи упёрлись бы в блокировку.
                await session.commit()
                reply = await deps.llm.chat([system, *history, *turn], tools=None if last_step else schemas)
                turn.append(reply.to_message())
                if not reply.tool_calls:
                    answer = (reply.content or "").strip()
                    break
                for call in reply.tool_calls:
                    result = await tools.execute(ctx, call.name, call.arguments)
                    log.info("tool %s(%s) -> %s", call.name, call.arguments, "error" if "error" in result else "ok")
                    actions += "error" not in result
                    turn.append(
                        {
                            "role": "tool",
                            "tool_call_id": call.id,
                            "content": json.dumps(result, ensure_ascii=False, default=str),
                        }
                    )
                    # Изменения фиксируются сразу: сбой на следующем шаге не откатит уже отправленные уведомления.
                    await session.commit()
        except LLMError:
            log.exception("Ошибка обращения к LLM")
            if transcript_job is not None:
                transcript_job.cancel()
            await session.commit()
            return FAILED_AFTER_ACTIONS if actions else FAILED

        if transcript_job is not None:
            turn[0] = {"role": "user", "content": await self._stored_photo_message(session, user, text, transcript_job)}
        if not answer:
            return FAILED_AFTER_ACTIONS if actions else FAILED
        now = deps.now()
        session.add_all(ChatMessage(user_id=user.id, payload=message, created_at=now) for message in turn)
        await session.commit()
        return answer

    async def _stored_photo_message(self, session: AsyncSession, user: User, text: str, job: asyncio.Task) -> str:
        """Текстовая замена сообщения с фото для истории: подпись и распознанное содержимое."""
        try:
            transcript = await job
        except Exception:  # noqa: BLE001 - без расшифровки диалог продолжается, просто без точного текста
            log.exception("Не удалось распознать текст с фото")
            transcript = ""
        if transcript:
            session.add(PhotoTask(family_id=user.family_id, user_id=user.id, transcript=transcript, created_at=self._deps.now()))
            note = f"[К сообщению было приложено фото. На нём:\n{transcript}]"
        else:
            note = "[К сообщению было приложено фото; его текст распознать не удалось.]"
        return f"{text}\n{note}".strip()
