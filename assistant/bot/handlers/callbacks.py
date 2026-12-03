"""Кнопки под сообщениями: выполнение и подтверждение заданий, покупки, согласования, календари Google."""

from __future__ import annotations

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message
from sqlalchemy.ext.asyncio import AsyncSession

from assistant.bot import google_flow
from assistant.bot.common import Registered, answer, done_text, markup
from assistant.db.models import CAL_SCHOOL, PLACE_ON_THE_WAY, User
from assistant.deps import Deps
from assistant.integrations.google import GoogleAuthError, GoogleError
from assistant.services import calendar, checkins, google_accounts, reminders, shopping, stars, tasks, views
from assistant.services.users import UserError
from assistant.timeutil import fmt_time, get_tz

router = Router(name="callbacks")
router.callback_query.filter(Registered())
router.message.filter(F.chat.type == "private", Registered())


class Comment(StatesGroup):
    text = State()


def _id(callback: CallbackQuery, index: int = 1) -> int:
    return int(callback.data.split(":")[index])


async def _done_with_buttons(callback: CallbackQuery, suffix: str) -> None:
    """Дописывает итог к сообщению и убирает кнопки, чтобы их не нажали второй раз."""
    await callback.message.edit_text(f"{callback.message.text}\n\n{suffix}", reply_markup=None)


# ----------------------------------------------------------------------------- задания


@router.callback_query(F.data.startswith("done:"))
async def task_done(callback: CallbackQuery, session: AsyncSession, user: User, deps: Deps) -> None:
    try:
        occurrence = await tasks.mark_done(session, deps, user, _id(callback))
    except UserError as exc:
        await callback.answer(str(exc), show_alert=True)
        return
    await callback.answer("Отмечено")
    await callback.message.edit_text(await done_text(session, user, occurrence), reply_markup=None)


@router.callback_query(F.data.startswith("occ_confirm:"))
async def task_confirm(callback: CallbackQuery, session: AsyncSession, user: User, deps: Deps) -> None:
    try:
        await tasks.confirm_done(session, deps, user, _id(callback))
    except UserError as exc:
        await callback.answer(str(exc), show_alert=True)
        return
    await callback.answer("Подтверждено")
    await _done_with_buttons(callback, "👍 Вы подтвердили выполнение.")


@router.callback_query(F.data.startswith("occ_reject:"))
async def task_reject(callback: CallbackQuery, session: AsyncSession, user: User, deps: Deps) -> None:
    try:
        await tasks.reject_done(session, deps, user, _id(callback))
    except UserError as exc:
        await callback.answer(str(exc), show_alert=True)
        return
    await callback.answer("Возвращено")
    await _done_with_buttons(callback, "↩️ Вы вернули задание на доработку.")


@router.callback_query(F.data.startswith("occ_comment:"))
async def task_comment_start(callback: CallbackQuery, user: User, state: FSMContext) -> None:
    if not user.is_parent:
        await callback.answer("Комментарий оставляет родитель.", show_alert=True)
        return
    await callback.answer()
    await state.set_state(Comment.text)
    await state.update_data(occurrence_id=_id(callback))
    await callback.message.answer("Напишите комментарий для ребёнка одним сообщением. Передумали — /cancel.")


@router.message(Comment.text, F.text & ~F.text.startswith("/"))
async def task_comment_save(message: Message, session: AsyncSession, user: User, deps: Deps, state: FSMContext) -> None:
    data = await state.get_data()
    await state.clear()
    try:
        occurrence = await tasks.add_comment(session, deps, user, data["occurrence_id"], message.text)
    except UserError as exc:
        await message.answer(str(exc))
        return
    await message.answer(f"Комментарий к заданию «{occurrence.task.description}» отправлен.")


# ----------------------------------------------------------------------------- покупки и напоминания


@router.callback_query(F.data.startswith("buy:"))
async def shopping_buy(callback: CallbackQuery, session: AsyncSession, user: User, deps: Deps) -> None:
    found, _ = await shopping.mark_bought(session, deps, user, item_ids=[_id(callback)])
    await callback.answer(f"Куплено: {found[0].title}" if found else "Этот пункт уже отмечен")
    text, buttons = await views.shopping_text(session, user)
    await callback.message.edit_text(text, reply_markup=markup(buttons))


@router.callback_query(F.data.startswith("rem_cancel:"))
async def reminder_cancel(callback: CallbackQuery, session: AsyncSession, user: User, deps: Deps) -> None:
    try:
        await reminders.cancel(session, user, _id(callback))
    except UserError as exc:
        await callback.answer(str(exc), show_alert=True)
        return
    await callback.answer("Отменено")
    text, buttons = await views.reminders_text(session, deps, user)
    await callback.message.edit_text(text, reply_markup=markup(buttons))


# ----------------------------------------------------------------------------- звёзды, награды, отметки


@router.callback_query(F.data.startswith("claim:"))
async def reward_claim(callback: CallbackQuery, session: AsyncSession, user: User, deps: Deps) -> None:
    try:
        request = await stars.claim(session, deps, user, _id(callback))
    except UserError as exc:
        await callback.answer(str(exc), show_alert=True)
        return
    await callback.answer("Запрос отправлен")
    left = await stars.balance(session, user)
    await callback.message.edit_text(
        f"🎁 Запрос на награду «{request.title}» отправлен родителям. Осталось {stars.plural(left)}.\n"
        "Если родители откажут, звёзды вернутся.",
        reply_markup=None,
    )


@router.callback_query(F.data.startswith("rclaim:"))
async def reward_decide(callback: CallbackQuery, session: AsyncSession, user: User, deps: Deps) -> None:
    approve = callback.data.endswith(":y")
    try:
        await stars.decide_claim(session, deps, user, _id(callback), approve)
    except UserError as exc:
        await callback.answer(str(exc), show_alert=True)
        return
    await callback.answer("Готово")
    await _done_with_buttons(callback, "✅ Награда подтверждена." if approve else "❌ Отказано, звёзды возвращены.")


def _trip_text(entry, user: User, deps: Deps) -> str:  # noqa: ANN001
    """Ответ ребёнку после отметки."""
    if entry.expected_at is None:
        return f"📍 Отметил: {checkins.LABELS[entry.place]}. Родители получили уведомление."
    tz = get_tz(user.timezone, deps.settings.default_timezone)
    return (
        f"🚶 Отметил: ты в пути и будешь дома к {fmt_time(entry.expected_at, tz)}. Родители получили уведомление.\n"
        "Когда придёшь — нажми «Я дома»."
    )


@router.callback_query(F.data.startswith("ci:"))
async def checkin_press(callback: CallbackQuery, session: AsyncSession, user: User, deps: Deps) -> None:
    place = callback.data.split(":")[1]
    if place == PLACE_ON_THE_WAY and user.is_child:
        # Дорога домой: сначала спрашиваем, через сколько ребёнок придёт.
        await callback.answer()
        await callback.message.edit_text("Через сколько будешь дома?", reply_markup=markup(checkins.ETA_BUTTONS))
        return
    try:
        entry = await checkins.add(session, deps, user, place)
    except UserError as exc:
        await callback.answer(str(exc), show_alert=True)
        return
    await callback.answer("Отмечено")
    await callback.message.edit_text(_trip_text(entry, user, deps), reply_markup=None)


@router.callback_query(F.data.startswith("eta:"))
async def checkin_eta(callback: CallbackQuery, session: AsyncSession, user: User, deps: Deps) -> None:
    try:
        entry = await checkins.add(session, deps, user, PLACE_ON_THE_WAY, _id(callback) or None)
    except UserError as exc:
        await callback.answer(str(exc), show_alert=True)
        return
    await callback.answer("Отмечено")
    keyboard = markup(checkins.HOME_BUTTON) if entry.expected_at else None
    await callback.message.edit_text(_trip_text(entry, user, deps), reply_markup=keyboard)


@router.callback_query(F.data.startswith("eta_more:"))
async def checkin_extend(callback: CallbackQuery, session: AsyncSession, user: User, deps: Deps) -> None:
    try:
        trip = await checkins.extend(session, deps, user, _id(callback))
    except UserError as exc:
        await callback.answer(str(exc), show_alert=True)
        return
    await callback.answer("Передал родителям")
    tz = get_tz(user.timezone, deps.settings.default_timezone)
    await callback.message.edit_text(
        f"⏳ Хорошо, жду тебя дома к {fmt_time(trip.expected_at, tz)}. Родителям сообщил.",
        reply_markup=markup(checkins.HOME_BUTTON),
    )


# ----------------------------------------------------------------------------- согласование изменений календаря


@router.callback_query(F.data.startswith("appr:"))
async def approval_decide(callback: CallbackQuery, session: AsyncSession, user: User, deps: Deps) -> None:
    approve = callback.data.endswith(":y")
    try:
        await calendar.decide_approval(session, deps, user, _id(callback), approve)
    except UserError as exc:
        await callback.answer(str(exc), show_alert=True)
        return
    await callback.answer("Готово")
    await _done_with_buttons(callback, "✅ Вы разрешили." if approve else "❌ Вы отклонили.")


# ----------------------------------------------------------------------------- календари Google


def _google_error(exc: GoogleError) -> str:
    if isinstance(exc, GoogleAuthError):
        return "Доступ к Google истёк. Отправьте /google и подключите его заново."
    return str(exc)


async def _target(session: AsyncSession, user: User, kind: str, child_id: int) -> User | None:
    """Ребёнок, чей школьный календарь настраивается; для семейного календаря — None."""
    if kind != CAL_SCHOOL:
        return None
    child = await session.get(User, child_id)
    if child is None or child.family_id != user.family_id or not child.is_child:
        raise UserError("Ребёнок не найден.")
    return child


@router.callback_query(F.data.startswith("gcal:choose:"))
async def gcal_choose(callback: CallbackQuery, session: AsyncSession, user: User, deps: Deps, state: FSMContext) -> None:
    _, _, kind, child_id = callback.data.split(":")
    account = await google_accounts.get_account(session, user.id)
    if account is None:
        await callback.answer("Сначала подключите Google: /google", show_alert=True)
        return
    try:
        calendars = await google_accounts.list_calendars(session, deps, account)
    except GoogleError as exc:
        await callback.answer(_google_error(exc), show_alert=True)
        return
    await callback.answer()
    # Идентификаторы календарей длиннее лимита кнопки, поэтому в кнопке — номер из сохранённого списка.
    await state.update_data(gcal=calendars)
    buttons = [
        [(("⭐ " if c["primary"] else "") + c["title"][:40], f"gcal:set:{kind}:{child_id}:{index}")]
        for index, c in enumerate(calendars[:20])
    ]
    buttons.append([("➕ Создать новый календарь", f"gcal:new:{kind}:{child_id}")])
    await callback.message.answer("Какой календарь Google использовать?", reply_markup=markup(buttons))


async def _bind(callback: CallbackQuery, session: AsyncSession, user: User, deps: Deps, kind: str, child_id: str, chosen: dict | None) -> None:
    account = await google_accounts.get_account(session, user.id)
    try:
        child = await _target(session, user, kind, int(child_id))
        if account is None:
            raise UserError("Сначала подключите Google: /google")
        if chosen is None:
            title = f"Школа — {child.name}" if child else "Семья"
            chosen = await google_accounts.create_calendar(session, deps, account, title, (child or user).timezone)
        await google_accounts.bind(session, user, kind, child, account, chosen["id"], chosen["title"])
    except (UserError, GoogleError) as exc:
        await callback.answer(_google_error(exc) if isinstance(exc, GoogleError) else str(exc), show_alert=True)
        return
    await callback.answer("Календарь привязан")
    await callback.message.edit_text(f"Готово: теперь использую календарь «{chosen['title']}».", reply_markup=None)
    text, buttons = await google_flow.status(session, deps, user)
    await answer(callback.message, text, buttons)


@router.callback_query(F.data.startswith("gcal:set:"))
async def gcal_set(callback: CallbackQuery, session: AsyncSession, user: User, deps: Deps, state: FSMContext) -> None:
    _, _, kind, child_id, index = callback.data.split(":")
    calendars = (await state.get_data()).get("gcal") or []
    if int(index) >= len(calendars):
        await callback.answer("Список устарел. Отправьте /google ещё раз.", show_alert=True)
        return
    await _bind(callback, session, user, deps, kind, child_id, calendars[int(index)])


@router.callback_query(F.data.startswith("gcal:new:"))
async def gcal_new(callback: CallbackQuery, session: AsyncSession, user: User, deps: Deps) -> None:
    _, _, kind, child_id = callback.data.split(":")
    await _bind(callback, session, user, deps, kind, child_id, None)


@router.callback_query(F.data == "gcal:off")
async def gcal_off(callback: CallbackQuery, session: AsyncSession, user: User) -> None:
    await google_accounts.disconnect(session, user)
    await callback.answer("Google отключён")
    await callback.message.edit_text(
        "Google отключён. События в Google остались на месте, а бот снова использует встроенный календарь.",
        reply_markup=None,
    )
