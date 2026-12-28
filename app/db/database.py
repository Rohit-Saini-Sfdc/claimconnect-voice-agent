"""Async SQLAlchemy Database Engine & Session Lifecycle Manager.

Purpose:
    Manages the async SQLAlchemy 2.0 connection engine and transactional sessions,
    supporting zero-setup local SQLite (`sqlite+aiosqlite`) as well as production
    Railway PostgreSQL (`postgresql+psycopg`) + `pgvector` via `DATABASE_URL`.

Entry Point(s):
    - `Database(database_url)`: Creates engine & `async_sessionmaker` (uses
      `StaticPool` for `:memory:` SQLite tests).

Important Functions & Methods:
    - `normalize_database_url(url)`: Rewrites standard `postgres://` / `postgresql://`
      URLs to SQLAlchemy's async `postgresql+psycopg://` driver automatically.
    - `Database.init_db()`: Enables `pgvector` (on Postgres), creates missing ORM
      tables (`Base.metadata.create_all`), and runs idempotent baseline seeding.
    - `Database.session()`: Async context manager yielding an auto-committing /
      auto-rollback `AsyncSession`.
    - `Database.dispose()`: Cleanly shuts down the connection pool on app exit.

Used By:
    - `app/main.py` (`_ensure_db`), `app/agent/tool_registry.py`,
      `app/telephony/mms_routes.py`, `app/api/dashboard_routes.py`, and tests.
"""

from contextlib import asynccontextmanager
from pathlib import Path
from collections.abc import AsyncIterator
import logging
from typing import Any

from sqlalchemy import inspect as sa_inspect, text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import StaticPool

from app.db.models import Base

logger = logging.getLogger("claimconnect.db")

_CALL_TELEMETRY_MIGRATIONS: tuple[tuple[str, str], ...] = (
    ("vision_calls", "INTEGER DEFAULT 0"),
    ("vision_input_tokens", "INTEGER DEFAULT 0"),
    ("vision_output_tokens", "INTEGER DEFAULT 0"),
    ("vision_cost_usd", "FLOAT DEFAULT 0.0"),
)


def _apply_idempotent_column_migrations(sync_conn: Any) -> None:
    """Safely add newly introduced columns on existing SQLite/PostgreSQL databases."""
    inspector = sa_inspect(sync_conn)
    if "call_telemetry" not in inspector.get_table_names():
        return
    existing = {col["name"] for col in inspector.get_columns("call_telemetry")}
    for col_name, col_ddl in _CALL_TELEMETRY_MIGRATIONS:
        if col_name not in existing:
            sync_conn.execute(
                text(f"ALTER TABLE call_telemetry ADD COLUMN {col_name} {col_ddl}")
            )
            logger.info("Migrated call_telemetry: added column %s", col_name)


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
        if self.is_postgres:
            # Run in its own transaction so a missing pgvector extension never
            # aborts the subsequent table-creation transaction on PostgreSQL.
            try:
                async with self.engine.begin() as ext_conn:
                    await ext_conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
            except Exception as exc:
                logger.warning("pgvector extension not enabled: %s", exc)
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            await conn.run_sync(_apply_idempotent_column_migrations)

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
