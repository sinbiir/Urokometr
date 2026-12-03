import datetime as dt

import httpx
import pytest

from assistant.integrations.diary import DiaryClient, DiaryError
from assistant.integrations.weather import (
    DayForecast,
    WeatherError,
    WeatherService,
    recommend,
    summary,
)
from assistant.services.textmatch import best_matches
from assistant.services.users import normalize_grade
from diary_site import create_app

TODAY = dt.date.today()
MONDAY = TODAY - dt.timedelta(days=TODAY.weekday()) + dt.timedelta(weeks=1)


# ----------------------------------------------------------------------------- демо-дневник


@pytest.fixture
def diary_http(tmp_path) -> httpx.AsyncClient:
    app = create_app(str(tmp_path / "diary.db"), teacher_password="secret")
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://diary")


async def test_diary_api_schedule_and_homework(diary_http):
    client = DiaryClient("http://diary", diary_http)
    assert await client.classes() == ["5А", "7Б"]

    lessons = await client.schedule("5А", MONDAY, MONDAY)
    assert [(lesson["number"], lesson["subject"], lesson["start"]) for lesson in lessons][:2] == [
        (1, "Математика", "08:30"),
        (2, "Русский язык", "09:25"),
    ]
    assert len(lessons) == 5 and lessons[0]["room"] == "12"
    assert await client.schedule("5А", MONDAY + dt.timedelta(days=5), MONDAY + dt.timedelta(days=6)) == []  # выходные

    math = await client.homework("5А", MONDAY, MONDAY + dt.timedelta(days=4), "math")
    assert len(math) == 5 and {e["subject"] for e in math} == {"Математика"}
    everything = await client.homework("5a", MONDAY, MONDAY)  # латинская буква класса тоже подходит
    assert {e["subject"] for e in everything} == {"Математика", "Русский язык", "Английский язык", "История"}

    with pytest.raises(DiaryError, match="Есть классы: 5А, 7Б"):
        await client.schedule("6В", MONDAY, MONDAY)


async def test_teacher_form_changes_what_bot_sees(diary_http):
    client = DiaryClient("http://diary", diary_http)
    assert (await diary_http.get("/teacher")).status_code == 401
    assert (await diary_http.get("/teacher", auth=("teacher", "wrong"))).status_code == 401

    form = {"class_name": "5А", "subject": "Математика", "due_date": MONDAY.isoformat(), "text": "№ 301, 302"}
    saved = await diary_http.post("/teacher", data=form, auth=("teacher", "secret"))
    assert saved.status_code == 303 and "saved=1" in saved.headers["location"]

    entry = (await client.homework("5А", MONDAY, MONDAY, "математика"))[0]
    assert entry["text"] == "№ 301, 302" and entry["by_teacher"] is True

    bad = await diary_http.post("/teacher", data={**form, "subject": "Астрономия"}, auth=("teacher", "secret"))
    assert bad.status_code == 400


async def test_diary_students_and_grades(diary_http):
    client = DiaryClient("http://diary", diary_http)
    student = await client.enroll("5a", "Петя", "bot:2")
    assert await client.enroll("5А", "Пётр", "bot:2") == student  # повторная запись обновляет, а не дублирует
    with pytest.raises(DiaryError, match="Есть классы"):
        await client.enroll("9Я", "Вася", "bot:3")

    demo = await client.grades(student)
    assert demo and all(2 <= g["value"] <= 5 for g in demo)
    assert all(g["date"] < TODAY.isoformat() for g in demo)  # демо-оценки только за прошедшие дни
    assert [g["id"] for g in demo] == sorted(g["id"] for g in demo)
    last = max(g["id"] for g in demo)

    form = {
        "student_id": student, "subject": "Математика", "value": 5, "kind": "контрольная работа",
        "date": TODAY.isoformat(), "comment": "отлично",
    }
    assert (await diary_http.post("/teacher/grade", data=form)).status_code == 401
    saved = await diary_http.post("/teacher/grade", data=form, auth=("teacher", "secret"))
    assert saved.status_code == 303 and "saved=2" in saved.headers["location"]
    fresh = await client.grades(student, since_id=last)
    assert [(g["subject"], g["value"], g["comment"], g["by_teacher"]) for g in fresh] == [("Математика", 5, "отлично", True)]
    assert await client.grades(student, TODAY, TODAY, "math") == fresh

    bad = await diary_http.post("/teacher/grade", data={**form, "value": 7}, auth=("teacher", "secret"))
    assert bad.status_code == 422
    page = await diary_http.get("/teacher", auth=("teacher", "secret"))
    assert "Поставить оценку" in page.text and "Пётр" in page.text and "контрольная работа — отлично" in page.text
    with pytest.raises(DiaryError):
        await client.grades(9999)


async def test_diary_pages_render(diary_http):
    page = await diary_http.get("/", params={"class_name": "7Б", "week": 1})
    assert page.status_code == 200
    assert "Алгебра" in page.text and "Домашнее задание к уроку" in page.text
    teacher = await diary_http.get("/teacher", auth=("teacher", "secret"))
    assert teacher.status_code == 200 and "Задать домашнее задание" in teacher.text


async def test_teacher_form_disabled_without_password(tmp_path):
    app = create_app(str(tmp_path / "diary.db"))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://diary") as http:
        assert (await http.get("/teacher")).status_code == 404
        assert "Кабинет учителя" not in (await http.get("/")).text


async def test_diary_client_reports_outage():
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    client = DiaryClient("http://diary", httpx.AsyncClient(transport=httpx.MockTransport(refuse)))
    with pytest.raises(DiaryError, match="недоступен"):
        await client.classes()


# ----------------------------------------------------------------------------- погода


def forecast(t_min, t_max, probability=0, mm=0.0, wind=3.0, code=1) -> DayForecast:
    return DayForecast(TODAY, t_min, t_max, probability, mm, wind, code)


def test_clothing_recommendations():
    assert "куртка" in recommend(forecast(8, 12, 70, 3, code=61))[0]
    assert any("зонт" in tip for tip in recommend(forecast(8, 12, 70, 3, code=61)))
    assert "пуховик" in recommend(forecast(-22, -15))[0]
    assert any("снег" in tip for tip in recommend(forecast(-6, -2, 80, 4, code=73)))
    assert any("ветер" in tip for tip in recommend(forecast(15, 20, wind=12)))
    assert recommend(forecast(27, 33)) == ["лёгкая одежда, кепка и бутылка воды"]
    text = summary("Москва", forecast(8, 12, 70, 3, code=61))
    assert text.startswith("🌤 Москва: небольшой дождь, +8…+12°C, осадки 70%")


async def test_weather_service_parses_open_meteo():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url)
        if request.url.host.startswith("geocoding"):
            if request.url.params["name"] == "Нигдеград":
                return httpx.Response(200, json={})
            return httpx.Response(200, json={"results": [{"name": "Казань", "latitude": 55.79, "longitude": 49.12, "timezone": "Europe/Moscow"}]})
        if request.url.params["start_date"] > "2026-12-31":
            return httpx.Response(400, json={"reason": "out of range"})
        return httpx.Response(
            200,
            json={"daily": {
                "weather_code": [71], "temperature_2m_max": [-3.4], "temperature_2m_min": [-9.8],
                "precipitation_probability_max": [None], "precipitation_sum": [1.2], "wind_speed_10m_max": [5.1],
            }},
        )

    service = WeatherService(httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    place = await service.geocode("казань")
    assert (place.name, place.timezone) == ("Казань", "Europe/Moscow")
    assert await service.geocode("Нигдеград") is None

    day = dt.date(2026, 12, 1)
    result = await service.forecast(place.latitude, place.longitude, day)
    assert (result.t_min, result.t_max, result.description) == (-9.8, -3.4, "небольшой снег")
    assert result.precipitation_probability is None
    await service.forecast(place.latitude, place.longitude, day)
    assert len([u for u in calls if u.host == "api.open-meteo.com"]) == 1  # второй запрос взят из кэша

    with pytest.raises(WeatherError, match="две недели"):
        await service.forecast(place.latitude, place.longitude, dt.date(2027, 6, 1))


# ----------------------------------------------------------------------------- мелочи


def test_grade_normalization_and_text_match():
    assert normalize_grade("5 а класс") == "5А"
    assert normalize_grade("7-b") == "7Б"
    candidates = [(1, "молоко"), (2, "хлеб"), (3, "молочный шоколад")]
    assert best_matches("молока", candidates) == [1]
    assert best_matches("бананы", candidates) == []
