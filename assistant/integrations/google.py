"""Google OAuth 2.0 и Calendar API поверх httpx (без тяжёлого google-api-python-client)."""

from __future__ import annotations

from urllib.parse import quote, urlencode

import httpx

from assistant.config import Settings

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
API_URL = "https://www.googleapis.com/calendar/v3"
SCOPES = (
    "https://www.googleapis.com/auth/calendar.app.created",
    "https://www.googleapis.com/auth/calendar.calendarlist.readonly",
    "https://www.googleapis.com/auth/calendar.events",
)
SCOPE = " ".join(SCOPES)
CALLBACK_PATH = "/oauth/google/callback"


class GoogleError(Exception):
    pass


class GoogleAuthError(GoogleError):
    """Доступ отозван или истёк — пользователю нужно подключить Google заново."""


class GoogleClient:
    def __init__(self, settings: Settings, http: httpx.AsyncClient, monitor=None) -> None:  # noqa: ANN001
        self._settings = settings
        self._http = http
        self._monitor = monitor

    async def _report(self, response: httpx.Response | None, error: Exception | None = None) -> None:
        """Сбой сервиса — это отсутствие ответа или ошибка 5xx. Отказ конкретному пользователю сбоем не считается."""
        if self._monitor is None:
            return
        if response is None:
            await self._monitor.failure("Google Календарь", type(error).__name__)
        elif response.status_code >= 500:
            await self._monitor.failure("Google Календарь", f"HTTP {response.status_code}")
        else:
            await self._monitor.success("Google Календарь")

    @property
    def configured(self) -> bool:
        s = self._settings
        return bool(s.google_client_id and s.google_client_secret and s.public_base_url and s.secret_key)

    @property
    def redirect_uri(self) -> str:
        return self._settings.public_base_url.rstrip("/") + CALLBACK_PATH

    def auth_url(self, state: str) -> str:
        params = {
            "client_id": self._settings.google_client_id,
            "redirect_uri": self.redirect_uri,
            "response_type": "code",
            "scope": SCOPE,
            # offline + consent нужны, чтобы Google выдал refresh_token
            "access_type": "offline",
            "prompt": "consent",
            "state": state,
        }
        return f"{AUTH_URL}?{urlencode(params)}"

    async def _token_request(self, data: dict) -> dict:
        payload = {
            "client_id": self._settings.google_client_id,
            "client_secret": self._settings.google_client_secret,
            **data,
        }
        try:
            response = await self._http.post(TOKEN_URL, data=payload)
        except httpx.HTTPError as exc:
            await self._report(None, exc)
            raise GoogleError("Google сейчас недоступен.") from exc
        await self._report(response)
        body = _json(response)
        if response.status_code != 200:
            if body.get("error") == "invalid_grant":
                raise GoogleAuthError("Доступ к Google отозван или истёк.")
            raise GoogleError(f"Google отклонил запрос токена: {body.get('error', response.status_code)}")
        return body

    async def exchange_code(self, code: str) -> dict:
        return await self._token_request(
            {"code": code, "grant_type": "authorization_code", "redirect_uri": self.redirect_uri}
        )

    async def refresh(self, refresh_token: str) -> dict:
        return await self._token_request({"refresh_token": refresh_token, "grant_type": "refresh_token"})

    async def api(
        self,
        access_token: str,
        method: str,
        path: str,
        *,
        params: dict | None = None,
        json: dict | None = None,
    ) -> dict:
        try:
            response = await self._http.request(
                method,
                API_URL + path,
                params=params,
                json=json,
                headers={"Authorization": f"Bearer {access_token}"},
            )
        except httpx.HTTPError as exc:
            await self._report(None, exc)
            raise GoogleError("Google Календарь сейчас недоступен.") from exc
        await self._report(response)
        if response.status_code == 401:
            raise GoogleAuthError("Google не принял токен доступа.")
        if response.status_code in (404, 410):
            raise GoogleError("Событие или календарь не найдены в Google.")
        if response.status_code >= 400:
            message = _json(response).get("error", {})
            detail = message.get("message") if isinstance(message, dict) else message
            raise GoogleError(f"Ошибка Google Календаря: {detail or response.status_code}")
        return _json(response) if response.content else {}


def _json(response: httpx.Response) -> dict:
    try:
        data = response.json()
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def calendar_path(calendar_id: str, suffix: str = "") -> str:
    return f"/calendars/{quote(calendar_id, safe='')}{suffix}"


def event_path(calendar_id: str, event_id: str) -> str:
    return calendar_path(calendar_id, f"/events/{quote(event_id, safe='')}")
