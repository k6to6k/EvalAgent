"""数据库连接与会话管理（开发期 SQLite，生产切 PostgreSQL）。

引擎由配置注入，骨架阶段提供 get_session 依赖占位，
后续建表迁移（Alembic）接入后替换 create_all 部分。
"""
from __future__ import annotations

from collections.abc import AsyncGenerator
from typing import Any

from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from app.config import get_settings

_engine: AsyncEngine | None = None
_sessionmaker: async_sessionmaker[AsyncSession] | None = None


def init_engine() -> AsyncEngine:
    """按配置初始化引擎（幂等）。"""
    global _engine, _sessionmaker
    if _engine is None:
        settings = get_settings()
        _engine = create_async_engine(settings.database_url, echo=settings.db_echo, future=True)
        _sessionmaker = async_sessionmaker(_engine, expire_on_commit=False)
    return _engine


def get_engine() -> AsyncEngine:
    if _engine is None:
        raise RuntimeError("引擎未初始化，请先调用 init_engine() 或在应用启动钩子中初始化")
    return _engine


async def get_session() -> AsyncGenerator[AsyncSession, None]:
    """FastAPI 依赖：提供异步会话并保证提交/回滚。"""
    if _sessionmaker is None:
        raise RuntimeError("会话工厂未初始化")
    async with _sessionmaker() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise


async def dispose_engine() -> None:
    """应用关闭时释放连接池。"""
    global _engine, _sessionmaker
    if _engine is not None:
        await _engine.dispose()
        _engine = None
        _sessionmaker = None


async def create_all(metadata: Any) -> None:
    """按 ORM 元数据建表（骨架/测试期；正式走 Alembic 迁移）。"""
    engine = get_engine()
    async with engine.begin() as conn:
        await conn.run_sync(metadata.create_all)
