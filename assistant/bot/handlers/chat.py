"""Свободный диалог: текст и голос уходят в LLM-агента."""

from __future__ import annotations

import asyncio
import io
import logging
import re
from collections import defaultdict

from aiogram import Bot, F, Router
from aiogram.types import Message
from aiogram.utils.chat_action import ChatActionSender
from sqlalchemy.ext.asyncio import AsyncSession

from assistant.bot.common import Registered, answer
from assistant.db.models import HW_AWAITING, PLACE_ON_THE_WAY, User
from assistant.deps import Deps
from assistant.llm.agent import Agent
from assistant.services import checkins, homework
from assistant.services.monitor import STT
from assistant.timeutil import fmt_time, get_tz

log = logging.getLogger(__name__)
router = Router(name="chat")
router.message.filter(F.chat.type == "private")

MAX_VOICE_SECONDS = 120
MAX_IMAGE_BYTES = 8 * 1024 * 1024
# Сообщения одного пользователя обрабатываются по очереди, чтобы не перепутать историю диалога.
_locks: dict[int, asyncio.Lock] = defaultdict(asyncio.Lock)


def plain(text: str) -> str:
    """Убирает Markdown, который модель иногда добавляет вопреки инструкции: в Telegram он виден как есть."""
    text = re.sub(r"\*\*(.+?)\*\*|__(.+?)__", lambda m: m.group(1) or m.group(2), text, flags=re.S)
    text = re.sub(r"^#{1,6}\s+", "", text, flags=re.M)
    return re.sub(r"^(\s*)[*-]\s+", r"\1• ", text, flags=re.M)


async def reply_with_agent(
    message: Message,
    session: AsyncSession,
    user: User,
    agent: Agent,
    text: str,
    image: bytes | None = None,
    mime: str = "image/jpeg",
) -> None:
    async with _locks[user.id]:
        async with ChatActionSender.typing(bot=message.bot, chat_id=message.chat.id):
            reply = await agent.run(session, user, text, image=image, mime=mime)
    await answer(message, plain(reply))


@router.message(F.photo, Registered())
async def on_photo(message: Message, bot: Bot, session: AsyncSession, user: User, agent: Agent) -> None:
    """Фото задачи или решения: самая крупная версия снимка уходит модели вместе с подписью."""
    buffer = io.BytesIO()
    await bot.download(message.photo[-1], destination=buffer)
    await reply_with_agent(message, session, user, agent, message.caption or "", image=buffer.getvalue())


@router.message(F.document.mime_type.startswith("image/"), Registered())
async def on_image_file(message: Message, bot: Bot, session: AsyncSession, user: User, agent: Agent) -> None:
    """Картинка, отправленная файлом (без сжатия)."""
    document = message.document
    if (document.file_size or 0) > MAX_IMAGE_BYTES:
        await message.answer("Файл слишком большой. Пришли фото обычным способом, не файлом.")
        return
    buffer = io.BytesIO()
    await bot.download(document, destination=buffer)
    await reply_with_agent(
        message, session, user, agent, message.caption or "", image=buffer.getvalue(), mime=document.mime_type
    )


@router.message(F.voice | F.audio, Registered())
async def on_voice(message: Message, bot: Bot, session: AsyncSession, user: User, deps: Deps, agent: Agent) -> None:
    media = message.voice or message.audio
    if deps.stt is None:
        await message.answer("Распознавание голоса не настроено. Напиши, пожалуйста, текстом.")
        return
    if (media.duration or 0) > MAX_VOICE_SECONDS:
        await message.answer("Сообщение слишком длинное. Запиши покороче — до двух минут.")
        return
    buffer = io.BytesIO()
    await bot.download(media, destination=buffer)
    try:
        async with ChatActionSender.typing(bot=bot, chat_id=message.chat.id):
            text = await deps.stt.transcribe(buffer.getvalue())
    except Exception as exc:  # noqa: BLE001 - ошибка модели распознавания не должна ронять бота
        log.exception("Сбой распознавания речи")
        await deps.monitor.failure(STT, f"{type(exc).__name__}: {exc}")
        await message.answer("Не получилось распознать голос. Попробуй ещё раз или напиши текстом.")
        return
    await deps.monitor.success(STT)
    if not text:
        await message.answer("Не расслышал. Попробуй ещё раз или напиши текстом.")
        return
    await message.reply(f"🎤 {text}")
    await reply_with_agent(message, session, user, agent, text)


@router.message(F.text.startswith("/"), Registered())
async def unknown_command(message: Message) -> None:
    await message.answer("Такой команды нет или она недоступна для вашей роли. Список команд: /help")


async def _answering_questions(session: AsyncSession, deps: Deps, user: User) -> bool:
    current = await homework.active_session(session, deps, user)
    return current is not None and current.status == HW_AWAITING


@router.message(F.text, Registered())
async def on_text(message: Message, session: AsyncSession, user: User, deps: Deps, agent: Agent) -> None:
    # Короткие фразы «я дома», «я в школе» отмечаем сразу, без обращения к модели.
    if user.is_child and not await _answering_questions(session, deps, user):
        # Пока идёт проверка, «дома» может быть ответом на контрольный вопрос — тогда отметку не ставим.
        eta = checkins.parse_trip(message.text)
        place = PLACE_ON_THE_WAY if eta else checkins.place_from_phrase(message.text)
        if place == PLACE_ON_THE_WAY and not eta:
            await answer(message, "Через сколько будешь дома?", checkins.ETA_BUTTONS)
            return
        if place:
            entry = await checkins.add(session, deps, user, place, eta)
            if entry.expected_at:
                tz = get_tz(user.timezone, deps.settings.default_timezone)
                text = (
                    f"🚶 Отметил: ты в пути и будешь дома к {fmt_time(entry.expected_at, tz)}. "
                    "Родители получили уведомление.\nКогда придёшь — нажми «Я дома»."
                )
                await answer(message, text, checkins.HOME_BUTTON)
            else:
                await message.answer(f"📍 Отметил: {checkins.LABELS[entry.place]}. Родители получили уведомление.")
            return
    await reply_with_agent(message, session, user, agent, message.text)


@router.message(Registered())
async def unsupported(message: Message) -> None:
    await message.answer("Я понимаю текст и голосовые сообщения.")


@router.message()
async def unregistered(message: Message) -> None:
    await message.answer("Чтобы начать, нажми /start.")
