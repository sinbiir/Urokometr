"""Зависимости приложения, которые получают сервисы и инструменты."""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Callable

from assistant.config import Settings
from assistant.services.monitor import Monitor
from assistant.timeutil import utcnow

if TYPE_CHECKING:
    from assistant.integrations.diary import DiaryClient
    from assistant.integrations.google import GoogleClient
    from assistant.integrations.weather import WeatherService
    from assistant.llm.client import LLMClient
    from assistant.services.notifier import Notifier


@dataclass
class Deps:
    settings: Settings
    notifier: "Notifier"
    weather: "WeatherService"
    diary: "DiaryClient"
    google: "GoogleClient"
    llm: "LLMClient | None" = None
    stt: Any = None
    clock: Callable[[], dt.datetime] = utcnow
    monitor: Monitor = field(default_factory=Monitor)

    def now(self) -> dt.datetime:
        return self.clock()
