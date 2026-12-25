"""Async SQLAlchemy engine factory supporting SQLite (local/tests) and PostgreSQL + pgvector (Railway)."""

from contextlib import asynccontextmanager
from pathlib import Path
from collections.abc import AsyncIterator
import logging

from sqlalchemy import text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import StaticPool

from app.db.models import Base

logger = logging.getLogger("claimconnect.db")


def normalize_database_url(raw_url: str) -> str:
    url = (raw_url or "").strip()
    if not url:
        return "sqlite+aiosqlite:///./data/claimconnect.db"
    if url.startswith("postgres://"):
        return "postgresql+psycopg://" + url[len("postgres://") :]
    if url.startswith("postgresql://"):
        return "postgresql+psycopg://" + url[len("postgresql://") :]
    return url


def _ensure_sqlite_dir(url: str) -> None:
    if not url.startswith("sqlite") or ":memory:" in url:
        return
    # Format: sqlite+aiosqlite:///./data/claimconnect.db or sqlite+aiosqlite:////abs/path.db
    parts = url.split(":///", 1)
    if len(parts) != 2:
        return
    db_path = Path(parts[1])
    if db_path.parent and str(db_path.parent) not in ("", "."):
        db_path.parent.mkdir(parents=True, exist_ok=True)


class Database:
    """Owns the async SQLAlchemy engine and session factory."""

    def __init__(self, database_url: str) -> None:
        self.url = normalize_database_url(database_url)
        self.is_postgres = self.url.startswith("postgresql")
        _ensure_sqlite_dir(self.url)
        engine_kwargs: dict = {"future": True, "pool_pre_ping": True}
        if self.url.startswith("sqlite") and ":memory:" in self.url:
            engine_kwargs["poolclass"] = StaticPool
            engine_kwargs["connect_args"] = {"check_same_thread": False}
        self.engine: AsyncEngine = create_async_engine(self.url, **engine_kwargs)
        self.session_factory = async_sessionmaker(
            self.engine,
            class_=AsyncSession,
            expire_on_commit=False,
        )

    async def init_db(self) -> None:
        async with self.engine.begin() as conn:
            if self.is_postgres:
                try:
                    await conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
                except Exception as exc:
                    logger.warning("pgvector extension not enabled: %s", exc)
            await conn.run_sync(Base.metadata.create_all)

    @asynccontextmanager
    async def session(self) -> AsyncIterator[AsyncSession]:
        async with self.session_factory() as sess:
            try:
                yield sess
                await sess.commit()
            except Exception:
                await sess.rollback()
                raise

    async def dispose(self) -> None:
        await self.engine.dispose()
