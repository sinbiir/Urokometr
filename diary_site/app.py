from __future__ import annotations

import datetime as dt
import secrets
from pathlib import Path

from fastapi import Depends, FastAPI, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from jinja2 import Environment, FileSystemLoader, select_autoescape
from pydantic import BaseModel, Field

from diary_site.store import BELLS, GRADE_KINDS, DiaryStore, normalize_class

WEEKDAYS = ["Понедельник", "Вторник", "Среда", "Четверг", "Пятница"]
_templates = Environment(
    loader=FileSystemLoader(Path(__file__).parent / "templates"),
    autoescape=select_autoescape(["html"]),
)
_basic = HTTPBasic(auto_error=False)


class Enrollment(BaseModel):
    class_name: str = Field(min_length=1, max_length=16)
    name: str = Field(min_length=1, max_length=64)
    external_id: str = Field(min_length=1, max_length=64)


def create_app(db_path: str, teacher_password: str = "") -> FastAPI:
    app = FastAPI(title="Демо-дневник", docs_url=None, redoc_url=None)
    store = DiaryStore(db_path)

    def render(request: Request, name: str, **context) -> HTMLResponse:
        root = request.scope.get("root_path", "").rstrip("/")
        html = _templates.get_template(name).render(root=root, teacher_enabled=bool(teacher_password), **context)
        return HTMLResponse(html)

    def known_class(class_name: str) -> str:
        normalized = normalize_class(class_name)
        classes = store.classes()
        if normalized not in classes:
            raise HTTPException(404, f"Класс «{class_name}» не найден в дневнике. Есть классы: {', '.join(classes)}.")
        return normalized

    def teacher(credentials: HTTPBasicCredentials | None = Depends(_basic)) -> None:
        if not teacher_password:
            raise HTTPException(404, "Форма учителя отключена: не задан DIARY_TEACHER_PASSWORD.")
        if credentials is None or not secrets.compare_digest(credentials.password.encode(), teacher_password.encode()):
            raise HTTPException(401, "Нужен пароль учителя.", headers={"WWW-Authenticate": 'Basic realm="teacher"'})

    # ------------------------------------------------------------------ JSON API (его читает бот)

    @app.get("/api/classes")
    def api_classes() -> dict:
        return {"classes": store.classes()}

    @app.get("/api/schedule")
    def api_schedule(class_name: str, date_from: dt.date, date_to: dt.date) -> dict:
        name = known_class(class_name)
        return {"class_name": name, "lessons": store.schedule(name, date_from, date_to)}

    @app.get("/api/homework")
    def api_homework(class_name: str, date_from: dt.date, date_to: dt.date, subject: str | None = None) -> dict:
        name = known_class(class_name)
        return {"class_name": name, "homework": store.homework(name, date_from, date_to, subject)}

    @app.post("/api/students")
    def api_enroll(body: Enrollment) -> dict:
        """Запись ученика в класс: так бот связывает ребёнка с его оценками."""
        name = known_class(body.class_name)
        try:
            student_id = store.enroll(name, body.name.strip(), body.external_id)
        except OverflowError as exc:
            raise HTTPException(429, str(exc)) from exc
        return {"student_id": student_id, "class_name": name}

    @app.get("/api/grades")
    def api_grades(
        student_id: int,
        date_from: dt.date | None = None,
        date_to: dt.date | None = None,
        subject: str | None = None,
        since_id: int | None = None,
    ) -> dict:
        student = store.student(student_id)
        if student is None:
            raise HTTPException(404, "Ученик не найден в дневнике.")
        return {"student": student, "grades": store.grades(student_id, date_from, date_to, subject, since_id)}

    # ------------------------------------------------------------------ страницы

    @app.get("/", response_class=HTMLResponse)
    def index(request: Request, class_name: str | None = None, week: int = Query(0, ge=-4, le=8)) -> HTMLResponse:
        classes = store.classes()
        current = normalize_class(class_name) if class_name else classes[0]
        if current not in classes:
            current = classes[0]
        today = dt.date.today()
        monday = today - dt.timedelta(days=today.weekday()) + dt.timedelta(weeks=week)
        friday = monday + dt.timedelta(days=4)
        homework = {(h["due_date"], h["subject"]): h for h in store.homework(current, monday, friday)}
        days = []
        for offset, title in enumerate(WEEKDAYS):
            day = monday + dt.timedelta(days=offset)
            lessons = [
                {**lesson, "homework": homework.get((lesson["date"], lesson["subject"]))}
                for lesson in store.schedule(current, day, day)
            ]
            days.append({"title": title, "date": day, "is_today": day == today, "lessons": lessons})
        return render(request, "index.html", classes=classes, current=current, week=week, days=days, monday=monday, friday=friday)

    @app.get("/teacher", response_class=HTMLResponse, dependencies=[Depends(teacher)])
    def teacher_form(request: Request, class_name: str | None = None, saved: int = 0) -> HTMLResponse:
        classes = store.classes()
        current = normalize_class(class_name) if class_name else classes[0]
        if current not in classes:
            current = classes[0]
        today = dt.date.today()
        return render(
            request,
            "teacher.html",
            classes=classes,
            current=current,
            subjects=store.subjects(current),
            entries=store.homework(current, today, today + dt.timedelta(days=14)),
            tomorrow=today + dt.timedelta(days=1),
            today=today,
            students=store.students(current),
            kinds=GRADE_KINDS,
            grades=store.class_grades(current, today - dt.timedelta(days=14)),
            saved=saved,
        )

    @app.post("/teacher", dependencies=[Depends(teacher)])
    def teacher_save(
        request: Request,
        class_name: str = Form(...),
        subject: str = Form(...),
        due_date: dt.date = Form(...),
        text: str = Form(..., min_length=1, max_length=1000),
    ) -> RedirectResponse:
        name = known_class(class_name)
        if subject not in store.subjects(name):
            raise HTTPException(400, "В расписании этого класса нет такого предмета.")
        store.set_homework(name, subject, due_date, text.strip())
        root = request.scope.get("root_path", "").rstrip("/")
        return RedirectResponse(f"{root}/teacher?class_name={name}&saved=1", status_code=303)

    @app.post("/teacher/grade", dependencies=[Depends(teacher)])
    def teacher_grade(
        request: Request,
        student_id: int = Form(...),
        subject: str = Form(...),
        value: int = Form(..., ge=2, le=5),
        kind: str = Form(...),
        date: dt.date = Form(...),
        comment: str = Form("", max_length=300),
    ) -> RedirectResponse:
        student = store.student(student_id)
        if student is None:
            raise HTTPException(404, "Ученик не найден.")
        if subject not in store.subjects(student["class_name"]) or kind not in GRADE_KINDS:
            raise HTTPException(400, "Нет такого предмета или вида работы.")
        store.add_grade(student_id, subject, date, value, kind, comment)
        root = request.scope.get("root_path", "").rstrip("/")
        return RedirectResponse(f"{root}/teacher?class_name={student['class_name']}&saved=2", status_code=303)

    app.state.store = store
    app.state.bells = BELLS
    return app
