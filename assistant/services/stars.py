"""Звёзды и награды.

Ребёнок получает звёзды за выполненные задания и за ответы на контрольные вопросы,
родитель задаёт награды и решает, выдавать ли запрошенную.
"""

from __future__ import annotations

import datetime as dt

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from assistant.db.models import (
    CLAIM_APPROVED,
    CLAIM_PENDING,
    CLAIM_REJECTED,
    Reward,
    RewardClaim,
    StarEntry,
    User,
)
from assistant.deps import Deps
from assistant.services.users import UserError, parents_of

# Звёзды за сессию контрольных вопросов — по оценке.
STARS_BY_MARK = {5: 3, 4: 2, 3: 1}
MAX_REWARD_COST = 10_000


def plural(count: int) -> str:
    """1 звезда, 2 звезды, 5 звёзд."""
    n = abs(count)
    if n % 10 == 1 and n % 100 != 11:
        word = "звезда"
    elif n % 10 in (2, 3, 4) and n % 100 not in (12, 13, 14):
        word = "звезды"
    else:
        word = "звёзд"
    return f"{count} {word}"


async def balance(session: AsyncSession, child: User) -> int:
    total = await session.scalar(select(func.coalesce(func.sum(StarEntry.amount), 0)).where(StarEntry.child_id == child.id))
    return int(total or 0)


async def net_for_ref(session: AsyncSession, child: User, ref: str) -> int:
    total = await session.scalar(
        select(func.coalesce(func.sum(StarEntry.amount), 0)).where(StarEntry.child_id == child.id, StarEntry.ref == ref)
    )
    return int(total or 0)


async def award(session: AsyncSession, deps: Deps, child: User, amount: int, reason: str, ref: str | None = None) -> int:
    """Начисляет (или списывает при отрицательном amount) звёзды. Возвращает новый баланс."""
    if amount:
        session.add(
            StarEntry(family_id=child.family_id, child_id=child.id, amount=amount, reason=reason[:256], ref=ref, created_at=deps.now())
        )
        await session.flush()
    return await balance(session, child)


async def award_once(session: AsyncSession, deps: Deps, child: User, amount: int, reason: str, ref: str) -> int:
    """Начисляет за событие только если по нему сейчас ничего не начислено. Возвращает начисленное."""
    if amount <= 0 or await net_for_ref(session, child, ref) > 0:
        return 0
    await award(session, deps, child, amount, reason, ref)
    return amount


async def revoke(session: AsyncSession, deps: Deps, child: User, reason: str, ref: str) -> int:
    """Отменяет начисление по событию. Возвращает, сколько звёзд снято."""
    current = await net_for_ref(session, child, ref)
    if current > 0:
        await award(session, deps, child, -current, reason, ref)
    return max(current, 0)


async def earned_since(session: AsyncSession, child: User, since: dt.datetime) -> int:
    total = await session.scalar(
        select(func.coalesce(func.sum(StarEntry.amount), 0)).where(
            StarEntry.child_id == child.id,
            StarEntry.created_at >= since,
            or_(StarEntry.ref.is_(None), StarEntry.ref.not_like("claim:%")),
        )
    )
    return int(total or 0)


async def history(session: AsyncSession, child: User, limit: int = 8) -> list[StarEntry]:
    result = await session.scalars(
        select(StarEntry).where(StarEntry.child_id == child.id).order_by(StarEntry.id.desc()).limit(limit)
    )
    return list(result)


async def give(session: AsyncSession, deps: Deps, parent: User, child: User, amount: int, reason: str) -> int:
    """Родитель вручную добавляет или снимает звёзды («5 звёзд за пятёрку по математике»)."""
    if not parent.is_parent:
        raise UserError("Начислять звёзды вручную может только родитель.")
    amount = int(amount)
    if amount == 0 or abs(amount) > 1000:
        raise UserError("Количество звёзд должно быть от 1 до 1000 (или отрицательным, чтобы снять).")
    total = await award(session, deps, child, amount, reason.strip() or "от родителя")
    sign = "+" if amount > 0 else "−"
    await deps.notifier.send(
        session,
        child,
        f"⭐ {parent.name}: {sign}{plural(abs(amount))} — {reason.strip() or 'просто так'}. Теперь у тебя {plural(total)}.",
        kind="stars",
    )
    return total


# --------------------------------------------------------------------------- награды


async def rewards(session: AsyncSession, family_id: int) -> list[Reward]:
    result = await session.scalars(
        select(Reward).where(Reward.family_id == family_id, Reward.active.is_(True)).order_by(Reward.cost, Reward.id)
    )
    return list(result)


async def add_reward(session: AsyncSession, parent: User, title: str, cost: int) -> Reward:
    if not parent.is_parent:
        raise UserError("Награды задаёт родитель.")
    cost = int(cost)
    if not title.strip() or not 1 <= cost <= MAX_REWARD_COST:
        raise UserError("У награды должны быть название и цена от 1 звезды.")
    reward = Reward(family_id=parent.family_id, title=title.strip()[:128], cost=cost, created_by=parent.id)
    session.add(reward)
    await session.flush()
    return reward


async def remove_reward(session: AsyncSession, parent: User, reward_id: int) -> Reward:
    if not parent.is_parent:
        raise UserError("Награды убирает родитель.")
    reward = await session.get(Reward, reward_id)
    if reward is None or reward.family_id != parent.family_id or not reward.active:
        raise UserError("Награда не найдена.")
    reward.active = False
    return reward


async def claim(session: AsyncSession, deps: Deps, child: User, reward_id: int) -> RewardClaim:
    """Ребёнок просит награду: звёзды списываются сразу, родитель подтверждает выдачу."""
    if not child.is_child:
        raise UserError("Награды получает ребёнок.")
    reward = await session.get(Reward, reward_id)
    if reward is None or reward.family_id != child.family_id or not reward.active:
        raise UserError("Награда не найдена.")
    have = await balance(session, child)
    if have < reward.cost:
        raise UserError(f"Не хватает звёзд: нужно {reward.cost}, у тебя {have}.")
    request = RewardClaim(
        family_id=child.family_id, reward_id=reward.id, child_id=child.id, title=reward.title, cost=reward.cost, created_at=deps.now()
    )
    session.add(request)
    await session.flush()
    await award(session, deps, child, -reward.cost, f"Награда: {reward.title}", ref=f"claim:{request.id}")
    for parent in await parents_of(session, child):
        await deps.notifier.send(
            session,
            parent,
            f"🎁 {child.name} просит награду «{reward.title}» за {plural(reward.cost)}.",
            kind="reward_claim",
            buttons=[[("✅ Выдать", f"rclaim:{request.id}:y"), ("❌ Отказать", f"rclaim:{request.id}:n")]],
        )
    return request


async def decide_claim(session: AsyncSession, deps: Deps, parent: User, claim_id: int, approve: bool) -> RewardClaim:
    if not parent.is_parent:
        raise UserError("Решение о награде принимает родитель.")
    request = await session.get(RewardClaim, claim_id)
    if request is None or request.family_id != parent.family_id:
        raise UserError("Запрос награды не найден.")
    if request.status != CLAIM_PENDING:
        raise UserError("По этому запросу уже принято решение.")
    child = await session.get(User, request.child_id)
    request.status = CLAIM_APPROVED if approve else CLAIM_REJECTED
    request.decided_by = parent.id
    request.decided_at = deps.now()
    if approve:
        text = f"🎁 {parent.name} подтвердил(а) награду «{request.title}». Поздравляю!"
    else:
        total = await award(session, deps, child, request.cost, f"Возврат: {request.title}", ref=f"claim:{request.id}")
        text = f"↩️ {parent.name} пока не может выдать награду «{request.title}». Звёзды вернулись: у тебя {plural(total)}."
    await deps.notifier.send(session, child, text, kind="reward_result")
    return request


async def pending_claims(session: AsyncSession, family_id: int) -> list[RewardClaim]:
    result = await session.scalars(
        select(RewardClaim).where(RewardClaim.family_id == family_id, RewardClaim.status == CLAIM_PENDING).order_by(RewardClaim.id)
    )
    return list(result)
