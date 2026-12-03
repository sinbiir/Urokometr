"""Погода через Open-Meteo (без ключа) и рекомендации по одежде.

Приватность: наружу, в том числе в LLM, уходит только название города.
Координаты хранятся в профиле и используются только для запроса прогноза.
"""

from __future__ import annotations

import datetime as dt
import time
from dataclasses import dataclass

import httpx

GEOCODING_URL = "https://geocoding-api.open-meteo.com/v1/search"
FORECAST_URL = "https://api.open-meteo.com/v1/forecast"

_WMO = {
    0: "ясно", 1: "преимущественно ясно", 2: "переменная облачность", 3: "пасмурно",
    45: "туман", 48: "туман с изморозью",
    51: "слабая морось", 53: "морось", 55: "сильная морось", 56: "ледяная морось", 57: "ледяная морось",
    61: "небольшой дождь", 63: "дождь", 65: "сильный дождь", 66: "ледяной дождь", 67: "ледяной дождь",
    71: "небольшой снег", 73: "снег", 75: "сильный снег", 77: "снежная крупа",
    80: "кратковременный дождь", 81: "ливень", 82: "сильный ливень",
    85: "снегопад", 86: "сильный снегопад",
    95: "гроза", 96: "гроза с градом", 99: "гроза с градом",
}
_SNOW_CODES = {71, 73, 75, 77, 85, 86}
_RAIN_CODES = {51, 53, 55, 56, 57, 61, 63, 65, 66, 67, 80, 81, 82, 95, 96, 99}


class WeatherError(Exception):
    pass


@dataclass
class Place:
    name: str
    latitude: float
    longitude: float
    timezone: str | None


@dataclass
class DayForecast:
    date: dt.date
    t_min: float
    t_max: float
    precipitation_probability: int | None
    precipitation_mm: float
    wind_ms: float
    code: int

    @property
    def description(self) -> str:
        return _WMO.get(self.code, "без осадков")


def recommend(forecast: DayForecast) -> list[str]:
    """Что надеть и взять с собой. Ориентир — утро, когда ребёнок идёт в школу."""
    morning = forecast.t_min + (forecast.t_max - forecast.t_min) * 0.3
    if morning < -15:
        tips = ["тёплый пуховик, шапка, шарф и варежки, зимняя обувь"]
    elif morning < -5:
        tips = ["зимняя куртка, шапка, шарф и перчатки, зимняя обувь"]
    elif morning < 5:
        tips = ["тёплая куртка, шапка и перчатки, непромокаемая обувь"]
    elif morning < 13:
        tips = ["куртка, закрытая обувь"]
    elif morning < 19:
        tips = ["лёгкая куртка или толстовка"]
    elif morning < 26:
        tips = ["футболка и лёгкая кофта на утро"]
    else:
        tips = ["лёгкая одежда, кепка и бутылка воды"]

    probability = forecast.precipitation_probability or 0
    wet = probability >= 50 or forecast.precipitation_mm >= 1
    if forecast.code in _SNOW_CODES and (wet or forecast.precipitation_mm > 0):
        tips.append("ожидается снег — обувь с нескользящей подошвой")
    elif wet or forecast.code in _RAIN_CODES:
        tips.append("возможен дождь — возьми зонт или дождевик")
    if forecast.wind_ms >= 10:
        tips.append("сильный ветер — пригодится капюшон")
    return tips


class WeatherService:
    async def _report(self, ok: bool, detail: str = "") -> None:
        if self._monitor is None:
            return
        if ok:
            await self._monitor.success("Сервис погоды")
        else:
            await self._monitor.failure("Сервис погоды", detail)

    def __init__(self, http: httpx.AsyncClient, cache_ttl: float = 1800, monitor=None) -> None:  # noqa: ANN001
        self._http = http
        self._monitor = monitor
        self._ttl = cache_ttl
        self._cache: dict[tuple, tuple[float, DayForecast]] = {}

    async def geocode(self, city: str) -> Place | None:
        try:
            response = await self._http.get(
                GEOCODING_URL, params={"name": city.strip(), "count": 1, "language": "ru", "format": "json"}
            )
            response.raise_for_status()
        except httpx.HTTPError as exc:
            await self._report(False, type(exc).__name__)
            raise WeatherError("Сервис погоды сейчас недоступен.") from exc
        await self._report(True)
        results = response.json().get("results") or []
        if not results:
            return None
        top = results[0]
        return Place(top["name"], top["latitude"], top["longitude"], top.get("timezone"))

    async def forecast(self, latitude: float, longitude: float, day: dt.date) -> DayForecast:
        key = (round(latitude, 2), round(longitude, 2), day)
        cached = self._cache.get(key)
        if cached and time.monotonic() - cached[0] < self._ttl:
            return cached[1]
        params = {
            "latitude": latitude,
            "longitude": longitude,
            "daily": "weather_code,temperature_2m_max,temperature_2m_min,"
            "precipitation_probability_max,precipitation_sum,wind_speed_10m_max",
            "wind_speed_unit": "ms",
            "timezone": "auto",
            "start_date": day.isoformat(),
            "end_date": day.isoformat(),
        }
        try:
            response = await self._http.get(FORECAST_URL, params=params)
        except httpx.HTTPError as exc:
            await self._report(False, type(exc).__name__)
            raise WeatherError("Сервис погоды сейчас недоступен.") from exc
        if response.status_code == 400:
            await self._report(True)
            raise WeatherError("Прогноз есть только на ближайшие две недели.")
        if response.status_code == 429:
            await self._report(False, "HTTP 429: исчерпан лимит запросов")
            raise WeatherError("Сервис погоды временно ограничил число запросов. Попробуйте позже.")
        if response.status_code != 200:
            await self._report(False, f"HTTP {response.status_code}")
            raise WeatherError("Сервис погоды сейчас недоступен.")
        await self._report(True)
        daily = response.json().get("daily") or {}
        try:
            result = DayForecast(
                date=day,
                t_min=float(daily["temperature_2m_min"][0]),
                t_max=float(daily["temperature_2m_max"][0]),
                precipitation_probability=_int_or_none(daily.get("precipitation_probability_max", [None])[0]),
                precipitation_mm=float(daily.get("precipitation_sum", [0])[0] or 0),
                wind_ms=float(daily.get("wind_speed_10m_max", [0])[0] or 0),
                code=int(daily.get("weather_code", [0])[0] or 0),
            )
        except (KeyError, IndexError, TypeError, ValueError) as exc:
            raise WeatherError("Сервис погоды вернул неполный прогноз.") from exc
        self._cache[key] = (time.monotonic(), result)
        return result


def _int_or_none(value) -> int | None:  # noqa: ANN001
    return None if value is None else int(value)


def summary(city: str, forecast: DayForecast) -> str:
    """Одна-две строки для команд и утренней сводки."""
    line = f"🌤 {city}: {forecast.description}, {forecast.t_min:+.0f}…{forecast.t_max:+.0f}°C"
    if forecast.precipitation_probability is not None:
        line += f", осадки {forecast.precipitation_probability}%"
    return line + "\n👕 " + "; ".join(recommend(forecast))
