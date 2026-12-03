"""Хранилище демо-дневника (SQLite) и демонстрационные данные."""

from __future__ import annotations

import datetime as dt
import hashlib
import re
import sqlite3
from contextlib import closing
from pathlib import Path

BELLS = {
    1: ("08:30", "09:15"),
    2: ("09:25", "10:10"),
    3: ("10:25", "11:10"),
    4: ("11:25", "12:10"),
    5: ("12:25", "13:10"),
    6: ("13:20", "14:05"),
}

TIMETABLE = {
    "5А": [
        ["Математика", "Русский язык", "Английский язык", "История", "Физкультура"],
        ["Русский язык", "Математика", "Литература", "Биология", "ИЗО"],
        ["Математика", "Английский язык", "Русский язык", "География", "Технология"],
        ["Литература", "Математика", "История", "Русский язык", "Музыка"],
        ["Математика", "Русский язык", "Английский язык", "Физкультура", "Информатика"],
    ],
    "7Б": [
        ["Алгебра", "Русский язык", "Физика", "История", "Английский язык", "Физкультура"],
        ["Геометрия", "Литература", "Биология", "География", "Информатика", "Русский язык"],
        ["Алгебра", "Физика", "Английский язык", "Обществознание", "Русский язык", "Технология"],
        ["Геометрия", "История", "Литература", "Биология", "Алгебра", "Музыка"],
        ["Русский язык", "Алгебра", "Английский язык", "География", "Физкультура", "ИЗО"],
    ],
}

ROOMS = {
    "Математика": "12", "Алгебра": "12", "Геометрия": "12", "Русский язык": "14", "Литература": "14",
    "Английский язык": "21", "История": "17", "Обществознание": "17", "Биология": "8", "География": "9",
    "Физика": "25", "Информатика": "30", "ИЗО": "3", "Музыка": "4", "Технология": "2", "Физкультура": "спортзал",
}

HOMEWORK_TEMPLATES = {
    "Математика": [
        "№ 245, 246 (учебник); повторить таблицу умножения",
        "№ 251–253; выучить правило сложения дробей с одинаковыми знаменателями",
        "Задачи на движение: № 260, 262",
        "Подготовиться к самостоятельной по обыкновенным дробям: № 270, 271",
    ],
    "Алгебра": [
        "§ 14, № 312, 314, 316 — линейные уравнения",
        "§ 15, № 330–333; повторить формулы сокращённого умножения",
        "Подготовиться к контрольной: № 340, 342",
    ],
    "Геометрия": [
        "§ 9, признаки равенства треугольников; № 94, 97",
        "§ 10, № 105, 107; выучить теорему с доказательством",
    ],
    "Русский язык": [
        "Упражнение 112; выучить словарные слова",
        "Упражнение 118; синтаксический разбор предложения № 3",
        "§ 24, упражнение 125",
        "Написать мини-сочинение «Мой выходной» (8–10 предложений)",
    ],
    "Литература": [
        "Прочитать «Сказку о мёртвой царевне и о семи богатырях», ответить на вопросы на с. 95",
        "Выучить наизусть отрывок (с. 102)",
        "Подготовить пересказ главы 3",
    ],
    "Английский язык": [
        "Учебник с. 46, упр. 3; выучить слова по теме «Family»",
        "Рабочая тетрадь с. 22, упр. 1–4",
        "Составить 5 предложений в Present Simple",
    ],
    "История": ["§ 12, вопросы 1–4 письменно", "§ 13, пересказ; выучить даты"],
    "Обществознание": ["§ 6, вопросы после параграфа", "Подготовить сообщение о правах ребёнка"],
    "Биология": ["§ 9, зарисовать строение растительной клетки", "§ 10, заполнить таблицу в тетради"],
    "География": ["§ 7, контурная карта с. 4", "§ 8, вопросы 2, 3, 5"],
    "Физика": ["§ 16, упр. 5 (1–3) — скорость, путь, время", "§ 17, задачи 4, 6"],
    "Информатика": ["§ 5, задание 3 в тетради", "Подготовить алгоритм «Как собрать портфель» в виде блок-схемы"],
}

GRADE_KINDS = ["ответ на уроке", "домашняя работа", "самостоятельная работа", "контрольная работа", "работа на уроке"]
# На этих уроках письменных работ не бывает — в демо-данных оценки ставятся только за работу на уроке.
PRACTICAL_SUBJECTS = ("Физкультура", "ИЗО", "Музыка", "Технология")
MAX_STUDENTS = 500
DEMO_GRADES_DAYS = 21

_LATIN_TO_CYRILLIC = str.maketrans({"A": "А", "B": "Б", "V": "В", "G": "Г", "D": "Д", "E": "Е"})
_SUBJECT_ALIASES = {
    "math": "матем", "maths": "матем", "mathematics": "матем", "algebra": "алгеб", "geometry": "геом",
    "russian": "русск", "literature": "литер", "english": "англ", "history": "истор", "biology": "биол",
    "geography": "геогр", "physics": "физик", "informatics": "информ", "computer science": "информ",
    "social studies": "обществ",
}


def normalize_class(text: str) -> str:
    value = re.sub(r"[\s\-«»\"'.]", "", text.upper().replace("КЛАСС", ""))
    return value.translate(_LATIN_TO_CYRILLIC)


def subject_matches(query: str | None, subject: str) -> bool:
    if not query:
        return True
    needle = query.strip().lower().replace("ё", "е")
    needle = _SUBJECT_ALIASES.get(needle, needle)
    return needle[:5] in subject.lower().replace("ё", "е")


class DiaryStore:
    def __init__(self, path: str) -> None:
        self._path = path
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._seeded_for: dt.date | None = None
        self._grades_seeded: dict[int, dt.date] = {}
        with closing(self._connect()) as db, db:
            db.executescript(
                """
                CREATE TABLE IF NOT EXISTS lesson (
                    class_name TEXT NOT NULL, weekday INTEGER NOT NULL, number INTEGER NOT NULL,
                    subject TEXT NOT NULL, room TEXT,
                    PRIMARY KEY (class_name, weekday, number)
                );
                CREATE TABLE IF NOT EXISTS homework (
                    class_name TEXT NOT NULL, subject TEXT NOT NULL, due_date TEXT NOT NULL,
                    text TEXT NOT NULL, by_teacher INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (class_name, subject, due_date)
                );
                CREATE TABLE IF NOT EXISTS student (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, class_name TEXT NOT NULL, name TEXT NOT NULL,
                    external_id TEXT NOT NULL UNIQUE
                );
                CREATE TABLE IF NOT EXISTS grade (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, student_id INTEGER NOT NULL, subject TEXT NOT NULL,
                    date TEXT NOT NULL, value INTEGER NOT NULL, kind TEXT NOT NULL, comment TEXT,
                    demo_key TEXT UNIQUE
                );
                """
            )
            if db.execute("SELECT COUNT(*) FROM lesson").fetchone()[0] == 0:
                rows = [
                    (class_name, weekday, number, subject, ROOMS.get(subject))
                    for class_name, week in TIMETABLE.items()
                    for weekday, subjects in enumerate(week)
                    for number, subject in enumerate(subjects, start=1)
                ]
                db.executemany("INSERT INTO lesson VALUES (?, ?, ?, ?, ?)", rows)

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self._path)
        db.row_factory = sqlite3.Row
        return db

    def classes(self) -> list[str]:
        with closing(self._connect()) as db:
            return [r[0] for r in db.execute("SELECT DISTINCT class_name FROM lesson ORDER BY class_name")]

    def subjects(self, class_name: str) -> list[str]:
        with closing(self._connect()) as db:
            rows = db.execute("SELECT DISTINCT subject FROM lesson WHERE class_name = ? ORDER BY subject", (class_name,))
            return [r[0] for r in rows]

    def schedule(self, class_name: str, date_from: dt.date, date_to: dt.date) -> list[dict]:
        with closing(self._connect()) as db:
            rows = db.execute(
                "SELECT weekday, number, subject, room FROM lesson WHERE class_name = ? ORDER BY weekday, number",
                (class_name,),
            ).fetchall()
        lessons, day = [], date_from
        while day <= date_to:
            for row in rows:
                if row["weekday"] == day.weekday():
                    start, end = BELLS[row["number"]]
                    lessons.append(
                        {
                            "date": day.isoformat(),
                            "number": row["number"],
                            "subject": row["subject"],
                            "start": start,
                            "end": end,
                            "room": row["room"],
                        }
                    )
            day += dt.timedelta(days=1)
        return lessons

    def ensure_demo_homework(self, today: dt.date) -> None:
        """Раз в день досоздаёт демо-задания на ближайшие недели, не трогая записи учителя."""
        if self._seeded_for == today:
            return
        rows = []
        for class_name in self.classes():
            lessons = self.schedule(class_name, today - dt.timedelta(days=7), today + dt.timedelta(days=14))
            weekdays: dict[str, list[int]] = {}
            for lesson in lessons:
                day = dt.date.fromisoformat(lesson["date"]).weekday()
                if day not in weekdays.setdefault(lesson["subject"], []):
                    weekdays[lesson["subject"]].append(day)
            for lesson in lessons:
                templates = HOMEWORK_TEMPLATES.get(lesson["subject"])
                if templates:
                    # Порядковый номер урока по предмету: соседние уроки получают разные задания.
                    due = dt.date.fromisoformat(lesson["date"])
                    days = sorted(weekdays[lesson["subject"]])
                    number = (due.toordinal() - 1) // 7 * len(days) + days.index(due.weekday())
                    rows.append((class_name, lesson["subject"], lesson["date"], templates[number % len(templates)]))
        with closing(self._connect()) as db, db:
            db.executemany("INSERT OR IGNORE INTO homework (class_name, subject, due_date, text) VALUES (?, ?, ?, ?)", rows)
        self._seeded_for = today

    def homework(
        self, class_name: str, date_from: dt.date, date_to: dt.date, subject: str | None = None
    ) -> list[dict]:
        self.ensure_demo_homework(dt.date.today())
        with closing(self._connect()) as db:
            rows = db.execute(
                "SELECT subject, due_date, text, by_teacher FROM homework "
                "WHERE class_name = ? AND due_date BETWEEN ? AND ? ORDER BY due_date, subject",
                (class_name, date_from.isoformat(), date_to.isoformat()),
            ).fetchall()
        return [
            {"subject": r["subject"], "due_date": r["due_date"], "text": r["text"], "by_teacher": bool(r["by_teacher"])}
            for r in rows
            if subject_matches(subject, r["subject"])
        ]

    def set_homework(self, class_name: str, subject: str, due_date: dt.date, text: str) -> None:
        with closing(self._connect()) as db, db:
            db.execute(
                "INSERT INTO homework (class_name, subject, due_date, text, by_teacher) VALUES (?, ?, ?, ?, 1) "
                "ON CONFLICT (class_name, subject, due_date) DO UPDATE SET text = excluded.text, by_teacher = 1",
                (class_name, subject, due_date.isoformat(), text),
            )

    # ------------------------------------------------------------------ ученики и оценки

    def enroll(self, class_name: str, name: str, external_id: str) -> int:
        """Записывает ученика в класс (или обновляет его класс и имя). Возвращает номер ученика."""
        with closing(self._connect()) as db, db:
            row = db.execute("SELECT id FROM student WHERE external_id = ?", (external_id,)).fetchone()
            if row:
                db.execute("UPDATE student SET class_name = ?, name = ? WHERE id = ?", (class_name, name, row["id"]))
                return row["id"]
            if db.execute("SELECT COUNT(*) FROM student").fetchone()[0] >= MAX_STUDENTS:
                raise OverflowError("В демо-дневнике слишком много учеников.")
            return db.execute(
                "INSERT INTO student (class_name, name, external_id) VALUES (?, ?, ?)", (class_name, name, external_id)
            ).lastrowid

    def student(self, student_id: int) -> dict | None:
        with closing(self._connect()) as db:
            row = db.execute("SELECT id, class_name, name FROM student WHERE id = ?", (student_id,)).fetchone()
        return dict(row) if row else None

    def students(self, class_name: str) -> list[dict]:
        with closing(self._connect()) as db:
            rows = db.execute("SELECT id, class_name, name FROM student WHERE class_name = ? ORDER BY name, id", (class_name,))
            return [dict(r) for r in rows]

    def ensure_demo_grades(self, student_id: int, today: dt.date) -> None:
        """Раз в день досоздаёт демо-оценки за прошедшие учебные дни. Оценки учителя не трогает."""
        if self._grades_seeded.get(student_id) == today:
            return
        student = self.student(student_id)
        if student is None:
            return
        rows = []
        for lesson in self.schedule(student["class_name"], today - dt.timedelta(days=DEMO_GRADES_DAYS), today - dt.timedelta(days=1)):
            key = f"{student_id}|{lesson['subject']}|{lesson['date']}"
            digest = hashlib.sha256(key.encode()).digest()
            if digest[0] % 100 >= 30:  # оценку получают примерно на каждом третьем уроке
                continue
            roll = digest[1] % 100
            value = 5 if roll < 40 else 4 if roll < 78 else 3 if roll < 96 else 2
            kind = GRADE_KINDS[(0, 0, 0, 0, 1, 1, 1, 2, 2, 3)[digest[2] % 10]]
            if lesson["subject"] in PRACTICAL_SUBJECTS:
                kind = "работа на уроке"
            rows.append((student_id, lesson["subject"], lesson["date"], value, kind, key))
        rows.sort(key=lambda r: r[2])  # номера оценок растут вместе с датой
        with closing(self._connect()) as db, db:
            db.executemany(
                "INSERT OR IGNORE INTO grade (student_id, subject, date, value, kind, demo_key) VALUES (?, ?, ?, ?, ?, ?)", rows
            )
        self._grades_seeded[student_id] = today

    def grades(
        self,
        student_id: int,
        date_from: dt.date | None = None,
        date_to: dt.date | None = None,
        subject: str | None = None,
        since_id: int | None = None,
    ) -> list[dict]:
        self.ensure_demo_grades(student_id, dt.date.today())
        query = "SELECT id, subject, date, value, kind, comment, demo_key IS NULL AS by_teacher FROM grade WHERE student_id = ?"
        params: list = [student_id]
        if date_from:
            query += " AND date >= ?"
            params.append(date_from.isoformat())
        if date_to:
            query += " AND date <= ?"
            params.append(date_to.isoformat())
        if since_id is not None:
            query += " AND id > ?"
            params.append(since_id)
        with closing(self._connect()) as db:
            rows = db.execute(query + " ORDER BY id", params).fetchall()
        return [
            {**dict(r), "by_teacher": bool(r["by_teacher"])} for r in rows if subject_matches(subject, r["subject"])
        ]

    def add_grade(self, student_id: int, subject: str, date: dt.date, value: int, kind: str, comment: str = "") -> int:
        with closing(self._connect()) as db, db:
            return db.execute(
                "INSERT INTO grade (student_id, subject, date, value, kind, comment) VALUES (?, ?, ?, ?, ?, ?)",
                (student_id, subject, date.isoformat(), value, kind, comment.strip() or None),
            ).lastrowid

    def class_grades(self, class_name: str, date_from: dt.date) -> list[dict]:
        """Последние оценки класса для страницы учителя."""
        for student in self.students(class_name):
            self.ensure_demo_grades(student["id"], dt.date.today())
        with closing(self._connect()) as db:
            rows = db.execute(
                "SELECT g.date, s.name, g.subject, g.value, g.kind, g.comment, g.demo_key IS NULL AS by_teacher "
                "FROM grade g JOIN student s ON s.id = g.student_id "
                "WHERE s.class_name = ? AND g.date >= ? ORDER BY g.date DESC, g.id DESC LIMIT 40",
                (class_name, date_from.isoformat()),
            ).fetchall()
        return [dict(r) for r in rows]
