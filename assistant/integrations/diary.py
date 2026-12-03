"""Клиент электронного дневника.

Сейчас источник — демо-микросайт (пакет diary_site), бот ходит к нему по HTTP.
Чтобы подключить настоящий дневник, достаточно заменить этот клиент.
"""

from __future__ import annotations

import datetime as dt

import httpx


class DiaryError(Exception):
    pass


class DiaryClient:
    def __init__(self, base_url: str, http: httpx.AsyncClient, monitor=None) -> None:  # noqa: ANN001
        self._base = base_url.rstrip("/")
        self._http = http
        self._monitor = monitor

    async def _report(self, ok: bool, detail: str = "") -> None:
        if self._monitor is None:
            return
        if ok:
            await self._monitor.success("Электронный дневник")
        else:
            await self._monitor.failure("Электронный дневник", detail)

    async def _get(self, path: str, params: dict | None = None) -> dict:
        clean = {k: v for k, v in (params or {}).items() if v is not None}
        try:
            response = await self._http.get(f"{self._base}{path}", params=clean)
        except httpx.HTTPError as exc:
            await self._report(False, f"{type(exc).__name__}: {self._base}")
            raise DiaryError("Электронный дневник сейчас недоступен.") from exc
        return await self._parse(response)

    async def _parse(self, response: httpx.Response) -> dict:
        if response.status_code == 404:
            await self._report(True)  # дневник ответил: просто нет такого класса или ученика
            raise DiaryError(_detail(response, "Класс не найден в дневнике."))
        if response.status_code != 200:
            await self._report(False, f"HTTP {response.status_code}: {self._base}")
            raise DiaryError("Электронный дневник сейчас недоступен.")
        await self._report(True)
        return response.json()

    async def classes(self) -> list[str]:
        return (await self._get("/api/classes"))["classes"]

    async def schedule(self, class_name: str, date_from: dt.date, date_to: dt.date) -> list[dict]:
        data = await self._get(
            "/api/schedule",
            {"class_name": class_name, "date_from": date_from.isoformat(), "date_to": date_to.isoformat()},
        )
        return data["lessons"]

    async def homework(
        self,
        class_name: str,
        date_from: dt.date,
        date_to: dt.date,
        subject: str | None = None,
    ) -> list[dict]:
        data = await self._get(
            "/api/homework",
            {
                "class_name": class_name,
                "subject": subject,
                "date_from": date_from.isoformat(),
                "date_to": date_to.isoformat(),
            },
        )
        return data["homework"]

    async def enroll(self, class_name: str, name: str, external_id: str) -> int:
        """Записывает ребёнка учеником класса в дневнике и возвращает его номер."""
        try:
            response = await self._http.post(
                f"{self._base}/api/students",
                json={"class_name": class_name, "name": name, "external_id": external_id},
            )
        except httpx.HTTPError as exc:
            await self._report(False, f"{type(exc).__name__}: {self._base}")
            raise DiaryError("Электронный дневник сейчас недоступен.") from exc
        return (await self._parse(response))["student_id"]

    async def grades(
        self,
        student_id: int,
        date_from: dt.date | None = None,
        date_to: dt.date | None = None,
        subject: str | None = None,
        since_id: int | None = None,
    ) -> list[dict]:
        data = await self._get(
            "/api/grades",
            {
                "student_id": student_id,
                "date_from": date_from.isoformat() if date_from else None,
                "date_to": date_to.isoformat() if date_to else None,
                "subject": subject,
                "since_id": since_id,
            },
        )
        return data["grades"]


def _detail(response: httpx.Response, default: str) -> str:
    try:
        return response.json().get("detail", default)
    except ValueError:
        return default
