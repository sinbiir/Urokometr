from __future__ import annotations

from pathlib import Path

from sqlalchemy import event, inspect, text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.schema import CreateColumn

from assistant.db.models import Base

# SQLite пускает одного пишущего за раз. Остальные ждут освобождения столько секунд, а не падают сразу.
BUSY_TIMEOUT_SECONDS = 30


def create_engine_and_factory(database_url: str) -> tuple[AsyncEngine, async_sessionmaker[AsyncSession]]:
    if database_url.startswith("sqlite") and ":memory:" not in database_url:
        path = database_url.split("///", 1)[-1]
        Path(path).parent.mkdir(parents=True, exist_ok=True)

    sqlite = database_url.startswith("sqlite")
    engine = create_async_engine(database_url, connect_args={"timeout": BUSY_TIMEOUT_SECONDS} if sqlite else {})

    if database_url.startswith("sqlite"):

        @event.listens_for(engine.sync_engine, "connect")
        def _sqlite_pragmas(dbapi_connection, _record):  # noqa: ANN001
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_SECONDS * 1000}")
            cursor.close()

    factory = async_sessionmaker(engine, expire_on_commit=False)
    return engine, factory


def _add_missing_columns(connection) -> set[tuple[str, str]]:  # noqa: ANN001
    """Добавляет в существующие таблицы колонки, появившиеся в новой версии кода.

    create_all создаёт только недостающие таблицы, а данные пользователей терять нельзя,
    поэтому новые колонки дописываются через ALTER TABLE. Возвращает добавленные (таблица, колонка).
    """
    inspector = inspect(connection)
    quote = connection.dialect.identifier_preparer.quote
    added: set[tuple[str, str]] = set()
    for table in Base.metadata.sorted_tables:
        if not inspector.has_table(table.name):
            continue
        existing = {column["name"] for column in inspector.get_columns(table.name)}
        for column in table.columns:
            if column.name not in existing:
                definition = CreateColumn(column).compile(dialect=connection.dialect)
                connection.execute(text(f"ALTER TABLE {quote(table.name)} ADD COLUMN {definition}"))
                added.add((table.name, column.name))
    return added


def _upgrade(connection) -> None:  # noqa: ANN001
    added = _add_missing_columns(connection)
    Base.metadata.create_all(connection)
    # Значения по умолчанию для тех, кто зарегистрировался до появления функции.
    if ("user", "evening_time") in added:
        connection.execute(text("UPDATE \"user\" SET evening_time = '20:00' WHERE role = 'child'"))
    if ("user", "weekly_time") in added:
        connection.execute(text("UPDATE \"user\" SET weekly_time = '19:00' WHERE role = 'parent'"))


async def init_db(engine: AsyncEngine) -> None:
    async with engine.begin() as conn:
        await conn.run_sync(_upgrade)
