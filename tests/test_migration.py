"""Обновление базы прежней версии: новые колонки добавляются, данные пользователей сохраняются."""

from sqlalchemy import text

from assistant.db import create_engine_and_factory, init_db
from assistant.db.models import ROLE_CHILD, ROLE_PARENT, Family, Task, User

NEW_USER_COLUMNS = ["evening_time", "last_evening_date", "weekly_time", "last_weekly_date", "diary_student_id", "last_grade_id", "last_seen_at"]


async def test_old_database_is_upgraded_in_place(tmp_path):
    url = f"sqlite+aiosqlite:///{tmp_path}/old.db"
    engine, factory = create_engine_and_factory(url)
    await init_db(engine)
    async with factory() as session:
        session.add(Family(id=1))
        await session.flush()
        mom = User(tg_id=1, family_id=1, role=ROLE_PARENT, name="Мама")
        petya = User(tg_id=2, family_id=1, role=ROLE_CHILD, name="Петя", grade="5А")
        session.add_all([mom, petya])
        await session.flush()
        session.add(Task(family_id=1, description="помыть посуду", assignee_id=petya.id, creator_id=mom.id))
        await session.commit()

    # Приводим базу к виду прежней версии: без новых колонок и таблиц.
    async with engine.begin() as conn:
        for column in NEW_USER_COLUMNS:
            await conn.execute(text(f'ALTER TABLE "user" DROP COLUMN {column}'))
        await conn.execute(text("ALTER TABLE task_list DROP COLUMN stars"))
        await conn.execute(text("DROP INDEX IF EXISTS ix_homework_session_prep_id"))
        await conn.execute(text("ALTER TABLE homework_session DROP COLUMN prep_id"))
        for column in ("eta_minutes", "expected_at", "nudged_at", "alerted_at", "closed"):
            await conn.execute(text(f"ALTER TABLE checkin DROP COLUMN {column}"))
        await conn.execute(text("INSERT INTO checkin (family_id, child_id, place, created_at) VALUES (1, 2, 'home', '2026-11-27 09:00:00')"))
        for table in ("star_entry", "reward_claim", "reward", "test_prep", "photo_task"):
            await conn.execute(text(f"DROP TABLE {table}"))
    await engine.dispose()

    engine, factory = create_engine_and_factory(url)
    await init_db(engine)
    await init_db(engine)  # повторный запуск ничего не ломает и не перезаписывает
    async with factory() as session:
        mom = await session.get(User, 1)
        petya = await session.get(User, 2)
        assert (petya.name, petya.grade) == ("Петя", "5А")  # прежние данные на месте
        assert (petya.evening_time, petya.weekly_time) == ("20:00", None)  # ребёнку включён вечерний сбор
        assert (mom.evening_time, mom.weekly_time) == (None, "19:00")  # родителю — недельный отчёт
        task = await session.get(Task, 1)
        assert task.description == "помыть посуду" and task.stars == 1
        assert await session.scalar(text("SELECT COUNT(*) FROM star_entry")) == 0
        old_checkin = (await session.execute(text("SELECT place, expected_at, closed FROM checkin"))).one()
        assert tuple(old_checkin) == ("home", None, 0)  # прежняя отметка цела, новые поля заполнены по умолчанию

        petya.evening_time = None  # пользователь выключил — следующий запуск это не перезапишет
        await session.commit()
    await init_db(engine)
    async with factory() as session:
        assert (await session.get(User, 2)).evening_time is None
    await engine.dispose()
