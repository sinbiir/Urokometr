"""Пользователи, семьи, приглашения и профиль."""

from __future__ import annotations

import datetime as dt
import re
import secrets

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from assistant.db.models import (
    ROLE_CHILD,
    ROLE_PARENT,
    Family,
    InviteCode,
    ParentChildLink,
    User,
)
from assistant.deps import Deps

_CODE_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
INVITE_TTL = dt.timedelta(days=7)
DEFAULT_EVENING = "20:00"  # вечернее сообщение ребёнку «что взять завтра»
DEFAULT_WEEKLY = "19:00"  # воскресный отчёт родителю
_LATIN_TO_CYRILLIC = str.maketrans({"A": "А", "B": "Б", "V": "В", "G": "Г", "D": "Д", "E": "Е"})


class UserError(Exception):
    """Ошибка с текстом, который можно показать пользователю."""


def normalize_grade(text: str) -> str:
    """«5 а класс», «5a», «5-А» -> «5А»."""
    value = text.upper().replace("КЛАСС", "")
    value = re.sub(r"[\s\-«»\"'.]", "", value)
    return value.translate(_LATIN_TO_CYRILLIC)[:8]


def grade_number(grade: str | None) -> int | None:
    match = re.match(r"\d+", grade or "")
    return int(match.group()) if match else None


async def get_by_tg(session: AsyncSession, tg_id: int) -> User | None:
    return await session.scalar(select(User).where(User.tg_id == tg_id))


async def register_parent(session: AsyncSession, deps: Deps, tg_id: int, name: str) -> User:
    family = Family()
    session.add(family)
    await session.flush()
    user = User(
        tg_id=tg_id,
        family_id=family.id,
        role=ROLE_PARENT,
        name=name,
        timezone=deps.settings.default_timezone,
        weekly_time=DEFAULT_WEEKLY,
    )
    session.add(user)
    await session.flush()
    return user


async def create_invite(session: AsyncSession, deps: Deps, creator: User, role: str) -> InviteCode:
    if not creator.is_parent:
        raise UserError("Приглашать в семью может только родитель.")
    if role not in (ROLE_PARENT, ROLE_CHILD):
        raise UserError("Неизвестная роль приглашения.")
    code = "".join(secrets.choice(_CODE_ALPHABET) for _ in range(6))
    invite = InviteCode(
        code=code,
        family_id=creator.family_id,
        role=role,
        created_by=creator.id,
        expires_at=deps.now() + INVITE_TTL,
    )
    session.add(invite)
    await session.flush()
    return invite


async def join_family(session: AsyncSession, deps: Deps, tg_id: int, name: str, code: str) -> User:
    invite = await session.get(InviteCode, code.strip().upper())
    if invite is None or invite.used_by is not None or invite.expires_at < deps.now():
        raise UserError("Код приглашения не найден или уже использован. Попроси у родителя новый: /invite.")
    if await get_by_tg(session, tg_id) is not None:
        raise UserError("Ты уже зарегистрирован.")

    members = await family_members(session, invite.family_id)
    template = next((m for m in members if m.is_parent), None)
    user = User(
        tg_id=tg_id,
        family_id=invite.family_id,
        role=invite.role,
        name=name,
        city=template.city if template else None,
        latitude=template.latitude if template else None,
        longitude=template.longitude if template else None,
        timezone=template.timezone if template else deps.settings.default_timezone,
        digest_time="07:30" if invite.role == ROLE_CHILD else None,
        evening_time=DEFAULT_EVENING if invite.role == ROLE_CHILD else None,
        weekly_time=DEFAULT_WEEKLY if invite.role == ROLE_PARENT else None,
    )
    session.add(user)
    await session.flush()

    # Связи «родитель — ребёнок»: каждый родитель семьи с каждым ребёнком.
    if user.is_child:
        pairs = [(m.id, user.id) for m in members if m.is_parent]
    else:
        pairs = [(user.id, m.id) for m in members if m.is_child]
    for parent_id, child_id in pairs:
        session.add(ParentChildLink(parent_id=parent_id, child_id=child_id))

    invite.used_by = user.id
    invite.used_at = deps.now()
    await session.flush()
    return user


async def family_members(session: AsyncSession, family_id: int) -> list[User]:
    result = await session.scalars(select(User).where(User.family_id == family_id).order_by(User.id))
    return list(result)


async def children(session: AsyncSession, family_id: int) -> list[User]:
    return [m for m in await family_members(session, family_id) if m.is_child]


async def parents_of(session: AsyncSession, child: User) -> list[User]:
    result = await session.scalars(
        select(User)
        .join(ParentChildLink, ParentChildLink.parent_id == User.id)
        .where(ParentChildLink.child_id == child.id)
        .order_by(User.id)
    )
    return list(result)


async def resolve_child(session: AsyncSession, user: User, name: str | None) -> User:
    """Находит ребёнка, о котором идёт речь. Ребёнок всегда говорит о себе."""
    if user.is_child:
        return user
    kids = await children(session, user.family_id)
    if not kids:
        raise UserError("В семье пока нет детей. Пригласите ребёнка командой /invite.")
    if name:
        wanted = name.strip().lower()
        matches = [k for k in kids if k.name.lower() == wanted] or [
            k for k in kids if k.name.lower().startswith(wanted[:3])
        ]
        if len(matches) == 1:
            return matches[0]
    if len(kids) == 1:
        return kids[0]
    names = ", ".join(k.name for k in kids)
    raise UserError(f"Уточните, о каком ребёнке речь: {names}.")


async def set_city(session: AsyncSession, deps: Deps, user: User, city: str) -> str:
    """Задаёт город всей семье. Возвращает название города, как его нашёл геокодер."""
    if not user.is_parent:
        raise UserError("Изменить город может только родитель.")
    place = await deps.weather.geocode(city)
    if place is None:
        raise UserError(f"Не нашёл город «{city}». Проверьте название.")
    for member in await family_members(session, user.family_id):
        member.city = place.name
        member.latitude = place.latitude
        member.longitude = place.longitude
        member.timezone = place.timezone or member.timezone
    await session.flush()
    return place.name
