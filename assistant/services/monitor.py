"""Наблюдение за внешними сервисами и оповещение администратора о сбоях.

Сбой фиксируется там, где он произошёл на настоящем запросе пользователя (модель, дневник, Google, погода,
распознавание голоса, плановые работы). Администратор получает одно сообщение о начале сбоя,
повтор — не чаще раза в полчаса, и сообщение, когда сервис снова заработал.
"""

from __future__ import annotations

import datetime as dt
import logging
from typing import Awaitable, Callable

from assistant.timeutil import get_tz, to_local, utcnow

log = logging.getLogger(__name__)

LLM = "Языковая модель"
DIARY = "Электронный дневник"
GOOGLE = "Google Календарь"
WEATHER = "Сервис погоды"
STT = "Распознавание голоса"
HANDLERS = "Обработка сообщений"
KNOWN = (LLM, DIARY, GOOGLE, WEATHER, STT)

Sender = Callable[[str], Awaitable[None]]


class Monitor:
    def __init__(
        self,
        send: Sender | None = None,
        timezone: str = "Europe/Moscow",
        cooldown: dt.timedelta = dt.timedelta(minutes=30),
        clock: Callable[[], dt.datetime] = utcnow,
    ) -> None:
        self._send = send
        self._tz = get_tz(timezone)
        self._cooldown = cooldown
        self._clock = clock
        self._down_since: dict[str, dt.datetime] = {}
        self._alerted_at: dict[str, dt.datetime] = {}
        self._last_ok: dict[str, dt.datetime] = {}
        self._last_error: dict[str, str] = {}

    async def _notify(self, text: str) -> None:
        if self._send is None:
            return
        try:
            await self._send(text)
        except Exception:  # noqa: BLE001 - сбой оповещения не должен ломать работу бота
            log.exception("Не удалось отправить оповещение администратору")

    def _time(self, moment: dt.datetime) -> str:
        return to_local(moment, self._tz).strftime("%H:%M")

    async def failure(self, component: str, detail: str = "") -> None:
        """Сервис не ответил. Первое сообщение — сразу, повторные — не чаще раза за период."""
        now = self._clock()
        since = self._down_since.setdefault(component, now)
        self._last_error[component] = detail.strip()[:300]
        last = self._alerted_at.get(component)
        if last is not None and now - last < self._cooldown:
            return
        self._alerted_at[component] = now
        log.error("Сбой: %s — %s", component, detail)
        text = f"🚨 Не работает: {component}"
        if since != now:
            text += f" (с {self._time(since)})"
        if detail:
            text += f"\n{detail.strip()[:300]}"
        await self._notify(text)

    async def success(self, component: str) -> None:
        now = self._clock()
        self._last_ok[component] = now
        since = self._down_since.pop(component, None)
        if since is not None and self._alerted_at.pop(component, None) is not None:
            minutes = max(1, int((now - since).total_seconds() // 60))
            await self._notify(f"✅ Снова работает: {component}. Сбой длился около {minutes} мин.")

    async def incident(self, component: str, detail: str) -> None:
        """Разовая ошибка без состояния «работает / не работает» — например, сбой в обработчике."""
        now = self._clock()
        last = self._alerted_at.get(component)
        self._last_error[component] = detail.strip()[:300]
        if last is not None and now - last < self._cooldown:
            return
        self._alerted_at[component] = now
        await self._notify(f"🚨 Ошибка: {component}\n{detail.strip()[:300]}")

    def status(self, notes: dict[str, str] | None = None) -> str:
        """Сводка для команды /health."""
        now = self._clock()
        notes = notes or {}
        names = list(KNOWN) + sorted(set(self._down_since) | set(self._last_ok) - set(KNOWN))
        lines = ["🩺 Состояние сервисов"]
        for name in dict.fromkeys(names):
            if name in self._down_since:
                line = f"🚨 {name} — не отвечает с {self._time(self._down_since[name])}"
                if self._last_error.get(name):
                    line += f": {self._last_error[name]}"
            elif name in self._last_ok:
                minutes = int((now - self._last_ok[name]).total_seconds() // 60)
                ago = "только что" if minutes < 1 else f"{minutes} мин назад"
                line = f"✅ {name} — работает (последний успешный запрос {ago})"
            else:
                line = f"⚪ {name} — {notes.get(name, 'запросов ещё не было')}"
            lines.append(line)
        if self._last_error.get(HANDLERS):
            lines.append(f"⚠️ Последняя ошибка обработки: {self._last_error[HANDLERS]}")
        return "\n".join(lines)
