"""Async engine та фабрика сесій SQLAlchemy.

Це єдине місце, де створюється ``AsyncEngine``. Модуль також містить
контекст-менеджер :func:`session_scope` — зручний для планувальника, скриптів
та адмін-команд, де не потрібна DI-мідлвар.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy import event
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from config import Settings, get_settings
from database.models import Base

__all__ = [
    "dispose_engine",
    "get_engine",
    "get_session",
    "get_session_factory",
    "init_db",
    "init_engine",
    "session_scope",
]

_engine: AsyncEngine | None = None
_session_factory: async_sessionmaker[AsyncSession] | None = None


def _configure_sqlite_pragmas(engine: AsyncEngine) -> None:
    """WAL, external keys та busy_timeout для SQLite.

    У обробнику ``connect`` для async-engine SQLAlchemy передає async-адаптоване
    DBAPI-з'єднання, тому звичні ``cursor()``/``execute()`` коректно працюють
    внутрішньою greenlet-подією SQLAlchemy (перевірено на SQLAlchemy 2.1 + aiosqlite).
    """
    if engine.dialect.name != "sqlite":
        return

    @event.listens_for(engine.sync_engine, "connect")
    def _on_connect(dbapi_connection, _connection_record) -> None:  # pragma: no cover - конфіг
        cursor = dbapi_connection.cursor()
        try:
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.execute("PRAGMA busy_timeout=5000")
        finally:
            cursor.close()


def init_engine(settings: Settings | None = None) -> AsyncEngine:
    """Створює engine і фабрику сесій. Повторний виклик нічого не робить."""
    global _engine, _session_factory

    if _engine is not None:
        return _engine

    config = settings or get_settings()
    _engine = create_async_engine(config.DATABASE_URL, echo=config.SQL_ECHO)
    _configure_sqlite_pragmas(_engine)
    _session_factory = async_sessionmaker(
        bind=_engine,
        expire_on_commit=False,  # об'єкти залишаються придатними після commit (async-friendly)
        autoflush=False,
    )
    return _engine


def get_engine() -> AsyncEngine:
    """Повертає engine, за потреби ініціалізуючи його."""
    return _engine if _engine is not None else init_engine()


def get_session_factory() -> async_sessionmaker[AsyncSession]:
    """Фабрика сесій, прив'язана до поточного engine."""
    if _session_factory is None:
        init_engine()
    assert _session_factory is not None  # гарантія для type-checker
    return _session_factory


def get_session() -> AsyncSession:
    """Нова сесія (для DI у хендлерах). Викликач зобов'язаний її закрити."""
    return get_session_factory()()


async def init_db() -> None:
    """Створює відсутні таблиці.

    Для продакшен-міграцій далі підключається Alembic; ``create_all`` достатній
    на старті проєкту та в тестах.
    """
    engine = get_engine()
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)


async def dispose_engine() -> None:
    """Закриває пул з'єднань (коректне завершення роботи бота)."""
    global _engine, _session_factory

    if _engine is not None:
        await _engine.dispose()
    _engine = None
    _session_factory = None


@asynccontextmanager
async def session_scope() -> AsyncIterator[AsyncSession]:
    """Транзакційна сесія: ``commit`` при успіху, ``rollback`` при помилці.

    Приклад::

        async with session_scope() as session:
            await register_user(session, tg_id=1, username="cool_user")
    """
    session = get_session()
    try:
        yield session
        await session.commit()
    except Exception:
        await session.rollback()
        raise
    finally:
        await session.close()
