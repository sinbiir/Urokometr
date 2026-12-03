"""Знакомство: /start, выбор роли, приглашения, класс и город."""

from __future__ import annotations

from aiogram import Bot, F, Router
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message
from sqlalchemy.ext.asyncio import AsyncSession

from assistant.bot.common import IsParent, answer, markup
from assistant.db.models import ROLE_CHILD, ROLE_PARENT, User
from assistant.deps import Deps
from assistant.integrations.diary import DiaryError
from assistant.integrations.weather import WeatherError
from assistant.services import grades, users
from assistant.services.users import UserError

router = Router(name="start")
router.message.filter(F.chat.type == "private")
PLAIN_TEXT = F.text & ~F.text.startswith("/")


class Reg(StatesGroup):
    code = State()
    grade = State()
    city = State()


HELP_COMMON = """Мне можно писать, говорить голосом и присылать фото задачи.

Команды:
/today — расписание на сегодня и погода
/tomorrow — что завтра и что взять с собой
/schedule — расписание на неделю
/tasks — задания
/stars — звёзды и награды
/grades — оценки и динамика
/homework — домашние задания и помощь с темой
/shopping — список покупок
/weather — погода и что надеть
/reminders — будильники и напоминания
/google — подключить Google Календарь
/profile — мой профиль"""

HELP_CHILD = (
    HELP_COMMON
    + """
/done — отметить задание выполненным
/checkin — отметиться: в школе, в пути, дома (в пути — со временем, когда придёшь)

Примеры: «Какие у меня сегодня уроки?», «Что задали по математике?», «Сделал: помыть посуду», \
«Объясни обыкновенные дроби», «В пятницу контрольная по дробям», «Иду домой, буду через 20 минут», «Я дома».

Фото: пришли задачу из учебника — объясню, что в ней нужно, и буду подсказывать по шагам. \
Пришли своё решение — проверю и покажу, где ошибка."""
)

HELP_PARENT = (
    HELP_COMMON
    + """
/reports — отчёты о заданиях и контрольных вопросах
/checkin — где ребёнок отметился последний раз
/invite — пригласить ребёнка или второго родителя
/city Москва — город семьи

Примеры: «Поручи Пете помыть посуду до 19:00 за 2 звезды», «Каждый вторник Петя выносит мусор в 18:00», \
«Награда поход в кино за 20 звёзд», «Какие оценки у Пети по математике?», «У Пети в пятницу контрольная по дробям», \
«Запиши стоматолога на пятницу в 15:00 в семейный».

По воскресеньям в 19:00 я присылаю итоги недели по каждому ребёнку."""
)


def help_text(user: User) -> str:
    return HELP_PARENT if user.is_parent else HELP_CHILD


def _name(tg_user) -> str:  # noqa: ANN001
    return (tg_user.first_name or tg_user.username or "Пользователь")[:64]


@router.message(CommandStart())
async def cmd_start(
    message: Message, command: CommandObject, session: AsyncSession, user: User | None, deps: Deps, state: FSMContext
) -> None:
    await state.clear()
    if user is not None:
        await answer(message, f"С возвращением, {user.name}!\n\n{help_text(user)}")
        return
    if command.args:
        await _join(message, session, deps, state, command.args)
        return
    await message.answer(
        "Привет! Я семейный ассистент: подскажу расписание и домашку, напомню о делах, "
        "помогу разобраться с темой и расскажу родителям, что уже сделано.\n\nКто ты?",
        reply_markup=markup([[("👨‍👩‍👧 Я родитель", "role:parent")], [("🎒 Я школьник", "role:child")]]),
    )


@router.callback_query(F.data == "role:parent")
async def role_parent(callback: CallbackQuery, session: AsyncSession, user: User | None, deps: Deps, state: FSMContext) -> None:
    await callback.answer()
    if user is not None:
        return
    await users.register_parent(session, deps, callback.from_user.id, _name(callback.from_user))
    await state.set_state(Reg.city)
    await callback.message.answer(
        "Семья создана. В каком городе вы живёте? Город нужен для прогноза погоды и часового пояса.\n"
        "Напишите название или отправьте /skip."
    )


@router.callback_query(F.data == "role:child")
async def role_child(callback: CallbackQuery, user: User | None, state: FSMContext) -> None:
    await callback.answer()
    if user is not None:
        return
    await state.set_state(Reg.code)
    await callback.message.answer(
        "Чтобы я знал, чей ты, нужен код приглашения. Попроси родителя отправить мне команду /invite "
        "и пришли сюда код, который он получит."
    )


@router.message(Reg.code, PLAIN_TEXT)
async def reg_code(message: Message, session: AsyncSession, deps: Deps, state: FSMContext) -> None:
    await _join(message, session, deps, state, message.text)


async def _join(message: Message, session: AsyncSession, deps: Deps, state: FSMContext, code: str) -> None:
    try:
        user = await users.join_family(session, deps, message.from_user.id, _name(message.from_user), code)
    except UserError as exc:
        await state.set_state(Reg.code)
        await message.answer(f"{exc}\nПришли код ещё раз или нажми /start.")
        return
    for member in await users.family_members(session, user.family_id):
        if member.id != user.id and member.is_parent:
            who = "ребёнок" if user.is_child else "второй родитель"
            await deps.notifier.send(session, member, f"🎉 К семье присоединился {who}: {user.name}.", kind="system")
    if user.is_child:
        await state.set_state(Reg.grade)
        await message.answer(f"Привет, {user.name}! Ты в семье. В каком ты классе? Напиши, например: 5А")
    else:
        await state.clear()
        await answer(message, f"Вы присоединились к семье.\n\n{HELP_PARENT}")


@router.message(Reg.grade, PLAIN_TEXT)
async def reg_grade(message: Message, user: User | None, deps: Deps, state: FSMContext) -> None:
    grade = users.normalize_grade(message.text)
    if user is None or users.grade_number(grade) is None:
        await message.answer("Не понял класс. Напиши, например: 5А")
        return
    user.grade = grade
    grades.reset_student(user)
    await state.clear()
    note = ""
    try:
        classes = await deps.diary.classes()
        if grade not in classes:
            note = f"\nВ электронном дневнике сейчас есть классы {', '.join(classes)} — уроки и домашка покажутся для них."
    except DiaryError:
        pass
    await answer(message, f"Записал: {grade}.{note}\n\n{HELP_CHILD}")


@router.message(Reg.city, Command("skip"))
async def reg_city_skip(message: Message, state: FSMContext) -> None:
    await state.clear()
    await answer(message, f"Хорошо, город можно задать позже: /city Москва.\n\nТеперь пригласите ребёнка: /invite\n\n{HELP_PARENT}")


@router.message(Reg.city, PLAIN_TEXT)
async def reg_city(message: Message, session: AsyncSession, user: User | None, deps: Deps, state: FSMContext) -> None:
    try:
        city = await users.set_city(session, deps, user, message.text)
    except (UserError, WeatherError) as exc:
        await message.answer(f"{exc}\nНапишите город ещё раз или отправьте /skip.")
        return
    await state.clear()
    await answer(message, f"Город: {city}.\n\nТеперь пригласите ребёнка: /invite\n\n{HELP_PARENT}")


@router.message(Command("cancel"))
async def cmd_cancel(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer("Хорошо, отменил.")


@router.message(Command("help"))
async def cmd_help(message: Message, user: User | None) -> None:
    await answer(message, help_text(user) if user else "Чтобы начать, нажми /start.")


@router.message(Command("invite"), IsParent())
async def cmd_invite(message: Message) -> None:
    await message.answer(
        "Кого пригласить в семью?",
        reply_markup=markup([[("🎒 Ребёнка", f"invite:{ROLE_CHILD}"), ("👤 Второго родителя", f"invite:{ROLE_PARENT}")]]),
    )


@router.callback_query(F.data.startswith("invite:"), IsParent())
async def invite_create(callback: CallbackQuery, session: AsyncSession, user: User, deps: Deps, bot: Bot) -> None:
    await callback.answer()
    invite = await users.create_invite(session, deps, user, callback.data.split(":")[1])
    me = await bot.me()
    await callback.message.answer(
        "Перешлите эту ссылку тому, кого приглашаете:\n"
        f"https://t.me/{me.username}?start={invite.code}\n\n"
        f"Или пусть он откроет бота, нажмёт /start и введёт код: {invite.code}\n"
        "Код действует 7 дней и срабатывает один раз."
    )


@router.message(Command("profile"))
async def cmd_profile(message: Message, session: AsyncSession, user: User | None) -> None:
    if user is None:
        await message.answer("Чтобы начать, нажми /start.")
        return
    members = await users.family_members(session, user.family_id)
    lines = [
        f"👤 {user.name} — {'родитель' if user.is_parent else 'школьник'}",
        f"Класс: {user.grade}" if user.is_child else None,
        f"Город: {user.city or 'не указан'} (часовой пояс {user.timezone})",
        f"Утренняя сводка: {user.digest_time or 'выключена'}",
        f"Вечерний сбор «что взять завтра»: {user.evening_time or 'выключен'}" if user.is_child else None,
        f"Итоги недели по воскресеньям: {user.weekly_time or 'выключены'}" if user.is_parent else None,
        "",
        "Семья: " + ", ".join(f"{m.name} ({'родитель' if m.is_parent else m.grade or 'школьник'})" for m in members),
        "",
        "Изменить можно обычной фразой: «я учусь в 6Б», «присылай сводку в 7:15», "
        "«вечернее напоминание в 19:30», «наш город — Казань».",
    ]
    await message.answer("\n".join(line for line in lines if line is not None))
