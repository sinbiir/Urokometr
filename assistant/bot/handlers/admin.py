"""Команды администратора бота: рассылка всем пользователям."""

from __future__ import annotations

from aiogram import F, Router
from aiogram.filters import BaseFilter, Command, CommandObject
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message, TelegramObject
from aiogram.types import User as TelegramUser
from sqlalchemy.ext.asyncio import AsyncSession

from assistant.bot.common import markup
from assistant.deps import Deps
from assistant.integrations.diary import DiaryError
from assistant.services import broadcast, monitor, stats

router = Router(name="admin")
router.message.filter(F.chat.type == "private")

PREFIX = "📢 "


class IsAdmin(BaseFilter):
    """Администраторы перечислены в ADMIN_IDS. Для остальных команды как будто не существует."""

    async def __call__(self, event: TelegramObject, deps: Deps, event_from_user: TelegramUser | None = None) -> bool:
        return event_from_user is not None and event_from_user.id in deps.settings.admin_id_set


@router.message(Command("id"))
async def cmd_id(message: Message) -> None:
    await message.answer(f"Ваш Telegram ID: {message.from_user.id}")


@router.message(Command("stats"), IsAdmin())
async def cmd_stats(message: Message, session: AsyncSession, deps: Deps) -> None:
    await message.answer(await stats.collect(session, deps))


@router.message(Command("health"), IsAdmin())
async def cmd_health(message: Message, deps: Deps) -> None:
    """Состояние внешних сервисов. Дневник проверяется прямо сейчас, остальное — по последним запросам."""
    try:
        await deps.diary.classes()
    except DiaryError:
        pass  # результат проверки уже записан в монитор
    notes = {}
    if deps.llm is None:
        notes[monitor.LLM] = "не настроена (нет LLM_API_KEY)"
    if not deps.google.configured:
        notes[monitor.GOOGLE] = "не настроен"
    if deps.stt is None:
        notes[monitor.STT] = "не установлено"
    await message.answer(deps.monitor.status(notes))


@router.message(Command("broadcast"), IsAdmin())
async def cmd_broadcast(message: Message, command: CommandObject, session: AsyncSession, state: FSMContext) -> None:
    text = (command.args or "").strip()
    if not text:
        await message.answer(
            "Напишите текст после команды, например:\n"
            "/broadcast Сегодня с 22:00 до 23:00 бот будет недоступен: идут технические работы."
        )
        return
    count = len(await broadcast.recipients(session))
    await state.update_data(broadcast=text)
    await message.answer(
        f"Это сообщение получат все пользователи бота ({count}):\n\n{PREFIX}{text}",
        reply_markup=markup([[("📣 Отправить всем", "bc:send"), ("Отмена", "bc:cancel")]]),
    )


@router.callback_query(F.data == "bc:send", IsAdmin())
async def broadcast_send(callback: CallbackQuery, session: AsyncSession, deps: Deps, state: FSMContext) -> None:
    text = (await state.get_data()).get("broadcast")
    if not text:
        await callback.answer("Текст рассылки не сохранился. Отправьте /broadcast ещё раз.", show_alert=True)
        return
    await state.update_data(broadcast=None)  # повторное нажатие не отправит рассылку второй раз
    await callback.answer("Отправляю…")
    await callback.message.edit_reply_markup(reply_markup=None)
    delivered, failed = await broadcast.send_to_all(session, deps, PREFIX + text)
    await callback.message.answer(f"Рассылка завершена. Доставлено: {delivered}, не доставлено: {failed}.")


@router.callback_query(F.data == "bc:cancel", IsAdmin())
async def broadcast_cancel(callback: CallbackQuery, state: FSMContext) -> None:
    await state.update_data(broadcast=None)
    await callback.answer("Отменено")
    await callback.message.edit_text("Рассылка отменена.", reply_markup=None)
