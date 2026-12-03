"""Подключённые аккаунты Google: OAuth-состояния, шифрование и обновление токенов, привязки календарей."""

from __future__ import annotations

import base64
import datetime as dt
import hashlib
import secrets

from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from assistant.config import Settings
from assistant.db.models import (
    CAL_FAMILY,
    CalendarBinding,
    GoogleAccount,
    OAuthState,
    User,
)
from assistant.deps import Deps
from assistant.integrations.google import GoogleAuthError, GoogleError
from assistant.services.users import UserError

STATE_TTL = dt.timedelta(minutes=15)


def _fernet(settings: Settings) -> Fernet:
    if not settings.secret_key:
        raise GoogleError("В .env не задан SECRET_KEY — он нужен для шифрования токенов Google.")
    key = base64.urlsafe_b64encode(hashlib.sha256(settings.secret_key.encode()).digest())
    return Fernet(key)


def encrypt(settings: Settings, value: str) -> str:
    return _fernet(settings).encrypt(value.encode()).decode()


def decrypt(settings: Settings, value: str) -> str:
    try:
        return _fernet(settings).decrypt(value.encode()).decode()
    except InvalidToken as exc:
        raise GoogleAuthError("Не удалось расшифровать токен Google: изменился SECRET_KEY.") from exc


async def create_state(session: AsyncSession, deps: Deps, user: User) -> str:
    await session.execute(delete(OAuthState).where(OAuthState.expires_at < deps.now()))
    state = secrets.token_urlsafe(24)
    session.add(OAuthState(state=state, user_id=user.id, expires_at=deps.now() + STATE_TTL))
    await session.flush()
    return state


async def consume_state(session: AsyncSession, deps: Deps, state: str) -> User | None:
    """Одноразовая проверка параметра state из ответа Google."""
    row = await session.get(OAuthState, state)
    if row is None:
        return None
    await session.delete(row)
    await session.flush()
    if row.expires_at < deps.now():
        return None
    return await session.get(User, row.user_id)


async def get_account(session: AsyncSession, user_id: int) -> GoogleAccount | None:
    return await session.scalar(select(GoogleAccount).where(GoogleAccount.user_id == user_id))


def _store_access(deps: Deps, account: GoogleAccount, tokens: dict) -> None:
    account.access_token_enc = encrypt(deps.settings, tokens["access_token"])
    lifetime = int(tokens.get("expires_in", 3600)) - 60
    account.access_expires_at = deps.now() + dt.timedelta(seconds=max(lifetime, 60))


async def connect(session: AsyncSession, deps: Deps, user: User, code: str) -> GoogleAccount:
    """Обменивает код из ответа Google на токены и сохраняет их."""
    tokens = await deps.google.exchange_code(code)
    account = await get_account(session, user.id)
    refresh = tokens.get("refresh_token")
    if account is None:
        if not refresh:
            raise GoogleError("Google не выдал постоянный доступ. Попробуйте подключить ещё раз.")
        account = GoogleAccount(user_id=user.id, refresh_token_enc=encrypt(deps.settings, refresh))
        session.add(account)
    elif refresh:
        account.refresh_token_enc = encrypt(deps.settings, refresh)
    _store_access(deps, account, tokens)
    account.active = True
    await session.flush()
    return account


async def access_token(session: AsyncSession, deps: Deps, account: GoogleAccount) -> str:
    if not account.active:
        raise GoogleAuthError("Google отключён.")
    if account.access_token_enc and account.access_expires_at and account.access_expires_at > deps.now():
        return decrypt(deps.settings, account.access_token_enc)
    try:
        tokens = await deps.google.refresh(decrypt(deps.settings, account.refresh_token_enc))
    except GoogleAuthError:
        account.active = False
        raise
    _store_access(deps, account, tokens)
    return tokens["access_token"]


async def call(session: AsyncSession, deps: Deps, account: GoogleAccount, method: str, path: str, **kwargs) -> dict:
    """Запрос к Calendar API. Если токен доступа отклонён — один раз обновляет его и повторяет."""
    token = await access_token(session, deps, account)
    try:
        return await deps.google.api(token, method, path, **kwargs)
    except GoogleAuthError:
        account.access_token_enc = None
        token = await access_token(session, deps, account)
        try:
            return await deps.google.api(token, method, path, **kwargs)
        except GoogleAuthError:
            account.active = False
            raise


async def list_calendars(session: AsyncSession, deps: Deps, account: GoogleAccount) -> list[dict]:
    """Календари аккаунта, в которые можно писать."""
    data = await call(session, deps, account, "GET", "/users/me/calendarList", params={"minAccessRole": "writer"})
    calendars = [
        {"id": item["id"], "title": item.get("summaryOverride") or item.get("summary", ""), "primary": bool(item.get("primary"))}
        for item in data.get("items", [])
    ]
    primary = next((c for c in calendars if c["primary"]), None)
    if primary and not account.label:
        account.label = primary["id"]
    return calendars


async def create_calendar(session: AsyncSession, deps: Deps, account: GoogleAccount, title: str, timezone: str) -> dict:
    data = await call(session, deps, account, "POST", "/calendars", json={"summary": title, "timeZone": timezone})
    return {"id": data["id"], "title": data.get("summary", title), "primary": False}


async def find_binding(
    session: AsyncSession, family_id: int, kind: str, child_id: int | None
) -> CalendarBinding | None:
    query = select(CalendarBinding).where(CalendarBinding.family_id == family_id, CalendarBinding.kind == kind)
    query = query.where(
        CalendarBinding.child_id.is_(None) if child_id is None else CalendarBinding.child_id == child_id
    )
    return await session.scalar(query)


async def bind(
    session: AsyncSession,
    user: User,
    kind: str,
    child: User | None,
    account: GoogleAccount,
    calendar_id: str,
    title: str,
) -> CalendarBinding:
    if kind == CAL_FAMILY and not user.is_parent:
        raise UserError("Семейный календарь привязывает родитель.")
    if child is not None and user.is_child and child.id != user.id:
        raise UserError("Можно привязать только свой школьный календарь.")
    child_id = child.id if child else None
    binding = await find_binding(session, user.family_id, kind, child_id)
    if binding is None:
        binding = CalendarBinding(family_id=user.family_id, kind=kind, child_id=child_id)
        session.add(binding)
    binding.account = account
    binding.google_calendar_id = calendar_id
    binding.title = title
    await session.flush()
    return binding


async def bindings(session: AsyncSession, family_id: int) -> list[CalendarBinding]:
    result = await session.scalars(select(CalendarBinding).where(CalendarBinding.family_id == family_id))
    return list(result)


async def disconnect(session: AsyncSession, user: User) -> bool:
    """Удаляет токены и привязки пользователя. События остаются в Google нетронутыми."""
    account = await get_account(session, user.id)
    if account is None:
        return False
    await session.execute(delete(CalendarBinding).where(CalendarBinding.google_account_id == account.id))
    await session.delete(account)
    await session.flush()
    return True
