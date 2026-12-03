"""Подключение Google Календаря: статус, ссылка на вход, выбор календарей."""

from __future__ import annotations

from aiogram import Bot
from sqlalchemy.ext.asyncio import AsyncSession

from assistant.bot.common import markup
from assistant.db.models import CAL_FAMILY, CAL_SCHOOL, User
from assistant.deps import Deps
from assistant.services import google_accounts, users
from assistant.services.notifier import Buttons

NOT_CONFIGURED = (
    "Google Календарь пока не настроен на стороне бота, поэтому события хранятся во встроенном календаре. "
    "Всё работает и так: «запиши кружок на завтра в 15:00»."
)


async def status(session: AsyncSession, deps: Deps, user: User) -> tuple[str, Buttons | None]:
    if not deps.google.configured:
        return NOT_CONFIGURED, None
    account = await google_accounts.get_account(session, user.id)
    if account is None or not account.active:
        state = await google_accounts.create_state(session, deps, user)
        intro = (
            "Доступ к Google истёк или был отозван — подключите его заново."
            if account is not None
            else "Google Календарь не подключён."
        )
        text = (
            f"{intro}\n\nНажмите кнопку, войдите в Google и разрешите доступ к календарю. "
            "Потом вернитесь сюда — я предложу выбрать календари. Ссылка действует 15 минут."
        )
        return text, [[("🔗 Подключить Google Календарь", deps.google.auth_url(state))]]

    kids = [user] if user.is_child else await users.children(session, user.family_id)
    lines = [f"Google подключён{f' ({account.label})' if account.label else ''}.", "", "Календари:"]
    buttons: Buttons = []
    if user.is_parent:
        binding = await google_accounts.find_binding(session, user.family_id, CAL_FAMILY, None)
        lines.append(f"• Семейный: {_title(binding)}")
        buttons.append([("👨‍👩‍👧 Выбрать семейный календарь", f"gcal:choose:{CAL_FAMILY}:0")])
    for kid in kids:
        binding = await google_accounts.find_binding(session, user.family_id, CAL_SCHOOL, kid.id)
        lines.append(f"• Школьный — {kid.name}: {_title(binding)}")
        buttons.append([(f"📚 Школьный календарь — {kid.name}", f"gcal:choose:{CAL_SCHOOL}:{kid.id}")])
    buttons.append([("Отключить Google", "gcal:off")])
    lines += ["", "Пока календарь не выбран, события хранятся во встроенном календаре бота."]
    return "\n".join(lines), buttons


def _title(binding) -> str:  # noqa: ANN001
    return f"«{binding.title}» в Google" if binding else "встроенный (Google не выбран)"


async def send_status(bot: Bot, session: AsyncSession, deps: Deps, user: User, prefix: str = "") -> None:
    text, buttons = await status(session, deps, user)
    await bot.send_message(user.tg_id, prefix + text, reply_markup=markup(buttons))
