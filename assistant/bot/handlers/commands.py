"""Команды-хелперы. Работают напрямую через сервисы, без LLM."""

from __future__ import annotations

import re

from aiogram import F, Router
from aiogram.filters import Command, CommandObject
from aiogram.types import Message
from sqlalchemy.ext.asyncio import AsyncSession

from assistant.bot import google_flow
from assistant.bot.common import Registered, answer, done_text
from assistant.bot.handlers.chat import reply_with_agent
from assistant.db.models import User
from assistant.deps import Deps
from assistant.integrations.weather import WeatherError
from assistant.llm.agent import Agent
from assistant.services import shopping, tasks, users, views
from assistant.services.users import UserError

router = Router(name="commands")
router.message.filter(F.chat.type == "private", Registered())


@router.message(Command("today"))
async def cmd_today(message: Message, session: AsyncSession, user: User, deps: Deps) -> None:
    await answer(message, await views.today_text(session, deps, user))


@router.message(Command("schedule"))
async def cmd_schedule(message: Message, session: AsyncSession, user: User, deps: Deps) -> None:
    await answer(message, await views.week_text(session, deps, user))


@router.message(Command("tasks"))
async def cmd_tasks(message: Message, session: AsyncSession, user: User, deps: Deps) -> None:
    text, buttons = await views.tasks_text(session, deps, user)
    await answer(message, text, buttons)


@router.message(Command("done"))
async def cmd_done(message: Message, command: CommandObject, session: AsyncSession, user: User, deps: Deps) -> None:
    if not user.is_child:
        await message.answer("Команда /done — для ребёнка. Подтвердить выполнение можно кнопкой в уведомлении.")
        return
    intro = "Что выполнено?"
    if command.args:
        matches = await tasks.find_by_text(session, deps, user, command.args)
        if len(matches) == 1:
            occurrence = await tasks.mark_done(session, deps, user, matches[0].id)
            await message.answer(await done_text(session, user, occurrence))
            return
        intro = "Не понял, какое задание. Выбери из списка:"
    active = await tasks.list_active(session, deps, user)
    if not active:
        await message.answer("Активных заданий нет 🎉")
        return
    await answer(message, intro, [[(f"✅ {o.task.description[:40]}", f"done:{o.id}")] for o in active])


@router.message(Command("shopping"))
async def cmd_shopping(message: Message, command: CommandObject, session: AsyncSession, user: User) -> None:
    if command.args:
        titles = [t for t in re.split(r"[,;\n]+", command.args) if t.strip()]
        await shopping.add_items(session, user, titles)
    text, buttons = await views.shopping_text(session, user)
    await answer(message, text, buttons)


@router.message(Command("homework"))
async def cmd_homework(
    message: Message, command: CommandObject, session: AsyncSession, user: User, deps: Deps, agent: Agent
) -> None:
    if command.args and user.is_child:
        await reply_with_agent(message, session, user, agent, f"Объясни тему: {command.args}")
        return
    await answer(message, await views.homework_text(session, deps, user))


@router.message(Command("weather"))
async def cmd_weather(message: Message, user: User, deps: Deps) -> None:
    await answer(message, await views.weather_text(deps, user))


@router.message(Command("reports"))
async def cmd_reports(message: Message, command: CommandObject, session: AsyncSession, user: User, deps: Deps) -> None:
    if not user.is_parent:
        await message.answer("Отчёты доступны родителю. Свои задания можно посмотреть в /tasks.")
        return
    days = int(command.args) if command.args and command.args.isdigit() else 7
    await answer(message, await views.reports_text(session, deps, user, max(1, min(60, days))))


@router.message(Command("city"))
async def cmd_city(message: Message, command: CommandObject, session: AsyncSession, user: User, deps: Deps) -> None:
    if not command.args:
        await message.answer(f"Город: {user.city or 'не указан'}. Изменить: /city Казань")
        return
    try:
        city = await users.set_city(session, deps, user, command.args)
    except (UserError, WeatherError) as exc:
        await message.answer(str(exc))
        return
    await message.answer(f"Город семьи: {city}. Часовой пояс: {user.timezone}.")


@router.message(Command("reminders"))
async def cmd_reminders(message: Message, session: AsyncSession, user: User, deps: Deps) -> None:
    text, buttons = await views.reminders_text(session, deps, user)
    await answer(message, text, buttons)


@router.message(Command("google"))
async def cmd_google(message: Message, session: AsyncSession, user: User, deps: Deps) -> None:
    text, buttons = await google_flow.status(session, deps, user)
    await answer(message, text, buttons)


@router.message(Command("tomorrow"))
async def cmd_tomorrow(message: Message, session: AsyncSession, user: User, deps: Deps) -> None:
    kids = [user] if user.is_child else await users.children(session, user.family_id)
    if not kids:
        await message.answer("В семье пока нет детей. Пригласите ребёнка командой /invite.")
        return
    for kid in kids:
        text = await views.tomorrow_text(session, deps, kid, viewer=user)
        nothing = f"{kid.name}: завтра нет ни уроков, ни событий." if user.is_parent else "Завтра нет ни уроков, ни событий."
        await answer(message, text or nothing)


@router.message(Command("stars"))
async def cmd_stars(message: Message, session: AsyncSession, user: User, deps: Deps) -> None:
    text, buttons = await views.stars_text(session, deps, user)
    await answer(message, text, buttons)


@router.message(Command("grades"))
async def cmd_grades(message: Message, session: AsyncSession, user: User, deps: Deps) -> None:
    await answer(message, await views.grades_text(session, deps, user))


@router.message(Command("checkin"))
async def cmd_checkin(message: Message, session: AsyncSession, user: User, deps: Deps) -> None:
    text, buttons = await views.checkin_text(session, deps, user)
    await answer(message, text, buttons)
