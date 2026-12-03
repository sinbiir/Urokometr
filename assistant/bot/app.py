from __future__ import annotations

import logging
from functools import lru_cache

from aiogram import Bot, Dispatcher
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import BotCommand, ErrorEvent

from assistant.bot.common import DbMiddleware
from assistant.bot.handlers import admin, callbacks, chat, commands, start
from assistant.deps import Deps
from assistant.services.monitor import HANDLERS

log = logging.getLogger(__name__)

COMMANDS = [
    BotCommand(command="today", description="Расписание на сегодня и погода"),
    BotCommand(command="tasks", description="Задания"),
    BotCommand(command="done", description="Отметить задание выполненным"),
    BotCommand(command="schedule", description="Расписание на неделю"),
    BotCommand(command="homework", description="Домашние задания и помощь с темой"),
    BotCommand(command="shopping", description="Список покупок"),
    BotCommand(command="tomorrow", description="Что завтра и что взять с собой"),
    BotCommand(command="stars", description="Звёзды и награды"),
    BotCommand(command="grades", description="Оценки и динамика"),
    BotCommand(command="checkin", description="Отметиться: в школе, в пути, дома"),
    BotCommand(command="weather", description="Погода и что надеть"),
    BotCommand(command="reports", description="Отчёты для родителя"),
    BotCommand(command="reminders", description="Будильники и напоминания"),
    BotCommand(command="invite", description="Пригласить в семью"),
    BotCommand(command="google", description="Google Календарь"),
    BotCommand(command="profile", description="Мой профиль"),
    BotCommand(command="help", description="Что я умею"),
]


@lru_cache
def build_dispatcher() -> Dispatcher:
    """Диспетчер со всеми обработчиками.

    Зависимости (deps, agent, session_factory) передаются при запуске:
    dispatcher.start_polling(bot, deps=..., agent=..., session_factory=...).
    """
    dispatcher = Dispatcher(storage=MemoryStorage())
    dispatcher.update.outer_middleware(DbMiddleware())

    # Порядок важен: сначала регистрация и команды, свободный текст — в самом конце.
    for module in (start, admin, commands, callbacks, chat):
        dispatcher.include_router(module.router)

    @dispatcher.errors()
    async def on_error(event: ErrorEvent, deps: Deps | None = None) -> bool:
        log.exception("Ошибка при обработке обновления", exc_info=event.exception)
        if deps is not None:
            # Администратору — только тип и текст ошибки, без содержимого переписки.
            await deps.monitor.incident(HANDLERS, f"{type(event.exception).__name__}: {event.exception}")
        update = event.update
        try:
            if update.message:
                await update.message.answer("Что-то пошло не так. Попробуй ещё раз чуть позже.")
            elif update.callback_query:
                await update.callback_query.answer("Что-то пошло не так. Попробуй ещё раз.", show_alert=True)
        except Exception:  # noqa: BLE001
            log.debug("Не удалось сообщить пользователю об ошибке", exc_info=True)
        return True

    return dispatcher


async def setup_commands(bot: Bot) -> None:
    await bot.set_my_commands(COMMANDS)
