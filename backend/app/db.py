"""数据库层：PostgreSQL（prod）/ SQLite（dev）双支持。

dev 模式用 SQLite + 内存向量库（见 rag/retriever.py），让后端不依赖 Docker 就能
pytest 跑通全链路 —— 这是 ANALYSIS 4.2 的决策。
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy import event
from sqlalchemy.pool import NullPool, StaticPool

from app.config import settings

log = logging.getLogger(__name__)

_engine: AsyncEngine | None = None
_session_factory: async_sessionmaker[AsyncSession] | None = None


def _engine_kwargs() -> dict:
    if settings.use_sqlite:
        # 仅 :memory: SQLite 使用 StaticPool；文件型 SQLite 使用 NullPool + WAL，
        # 避免多协程并发事务共享同一 aiosqlite 连接触发 "SQL statements in progress"。
        is_memory = ":memory:" in settings.dsn
        return {
            "connect_args": {"check_same_thread": False, "timeout": 30},
            "poolclass": StaticPool if is_memory else NullPool,
            "echo": False,
        }
    return {
        "pool_pre_ping": True,
        "pool_size": 10,
        "max_overflow": 20,
        "pool_recycle": 1800,
        "echo": False,
    }


def get_engine() -> AsyncEngine:
    global _engine
    if _engine is None:
        _engine = create_async_engine(settings.dsn, **_engine_kwargs())
        if settings.use_sqlite and ":memory:" not in settings.dsn:
            @event.listens_for(_engine.sync_engine, "connect")
            def _set_sqlite_pragma(dbapi_conn, _conn_record) -> None:
                cur = dbapi_conn.cursor()
                cur.execute("PRAGMA journal_mode=WAL")
                cur.execute("PRAGMA synchronous=NORMAL")
                cur.execute("PRAGMA busy_timeout=30000")
                cur.close()
        log.info("db engine created: %s", "sqlite" if settings.use_sqlite else "postgresql")
    return _engine


def get_session_factory() -> async_sessionmaker[AsyncSession]:
    global _session_factory
    if _session_factory is None:
        _session_factory = async_sessionmaker(
            get_engine(), expire_on_commit=False, class_=AsyncSession
        )
    return _session_factory


@asynccontextmanager
async def session_scope() -> AsyncIterator[AsyncSession]:
    """事务作用域：异常自动回滚。"""
    factory = get_session_factory()
    async with factory() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise


async def get_db() -> AsyncIterator[AsyncSession]:
    """FastAPI 依赖。"""
    async with session_scope() as session:
        yield session


async def init_db() -> None:
    """建表。
    - SQLite（dev）：直接 create_all（向量维度退化为 JSON 文本，检索走内存余弦）。
    - PostgreSQL（prod）：表结构由 deploy/postgres/init.sql 建好（含 pgvector 索引），
      这里只做幂等校验，不覆盖 init.sql 的 HNSW / 触发器。
    """
    from app.models.orm import Base

    engine = get_engine()
    async with engine.begin() as conn:
        if settings.use_sqlite:
            await conn.run_sync(Base.metadata.create_all)
            log.info("sqlite schema created")
        else:
            # 生产：仅当表不存在时兜底建表（init.sql 已建则跳过）
            await conn.run_sync(Base.metadata.create_all, checkfirst=True)
            log.info("postgres schema verified")


async def dispose_db() -> None:
    global _engine, _session_factory
    if _engine is not None:
        await _engine.dispose()
        _engine = None
        _session_factory = None
