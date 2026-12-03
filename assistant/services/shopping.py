"""Общий список покупок семьи."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from assistant.db.models import (
    ITEM_ACTIVE,
    ITEM_BOUGHT,
    ITEM_REMOVED,
    ShoppingItem,
    User,
)
from assistant.deps import Deps
from assistant.services import textmatch
from assistant.services.users import parents_of


async def list_items(session: AsyncSession, user: User) -> list[ShoppingItem]:
    result = await session.scalars(
        select(ShoppingItem)
        .where(ShoppingItem.family_id == user.family_id, ShoppingItem.status == ITEM_ACTIVE)
        .order_by(ShoppingItem.id)
    )
    return list(result)


async def add_items(session: AsyncSession, user: User, titles: list[str]) -> list[ShoppingItem]:
    """Добавляет пункты, пропуская те, что уже есть в списке."""
    current = {item.title.lower() for item in await list_items(session, user)}
    added = []
    for raw in titles:
        title = raw.strip().strip(".,;")
        if not title or title.lower() in current:
            continue
        item = ShoppingItem(family_id=user.family_id, title=title[:128], added_by=user.id)
        session.add(item)
        added.append(item)
        current.add(title.lower())
    await session.flush()
    return added


async def _select(
    session: AsyncSession, user: User, item_ids: list[int] | None, names: list[str] | None
) -> tuple[list[ShoppingItem], list[str]]:
    """Находит активные пункты по номерам и названиям. Возвращает (найденные, ненайденные названия)."""
    items = await list_items(session, user)
    found = [item for item in items if item.id in set(item_ids or [])]
    missing = []
    for name in names or []:
        ids = textmatch.best_matches(name, [(i.id, i.title) for i in items if i not in found])
        if len(ids) == 1:
            found.extend(i for i in items if i.id == ids[0])
        else:
            missing.append(name)
    return found, missing


async def mark_bought(
    session: AsyncSession,
    deps: Deps,
    user: User,
    item_ids: list[int] | None = None,
    names: list[str] | None = None,
) -> tuple[list[ShoppingItem], list[str]]:
    found, missing = await _select(session, user, item_ids, names)
    now = deps.now()
    for item in found:
        item.status = ITEM_BOUGHT
        item.bought_by = user.id
        item.bought_at = now
    if found and user.is_child:
        titles = ", ".join(item.title for item in found)
        for parent in await parents_of(session, user):
            await deps.notifier.send(session, parent, f"🛒 {user.name} купил(а): {titles}", kind="shopping")
    return found, missing


async def remove_items(
    session: AsyncSession, user: User, item_ids: list[int] | None = None, names: list[str] | None = None
) -> tuple[list[ShoppingItem], list[str]]:
    found, missing = await _select(session, user, item_ids, names)
    for item in found:
        item.status = ITEM_REMOVED
    return found, missing
