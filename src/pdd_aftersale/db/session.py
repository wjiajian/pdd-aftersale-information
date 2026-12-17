"""基于 SSH 隧道的 SQLAlchemy PostgreSQL 会话与只读自检。"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any, TypeVar

from loguru import logger
from sqlalchemy import Connection, Engine, create_engine, text
from sqlalchemy.engine import URL

from pdd_aftersale.config import Settings
from pdd_aftersale.db.tunnel import SSHTunnelManager

T = TypeVar("T")


class DatabaseManager:
    """管理持久化 SSH 隧道与 SQLAlchemy 连接池。

    设计说明：
    - 整个批处理任务期间复用单条带 keepalive 的 SSH 隧道和连接池；
    - 业务读写通过 `transaction()` / `run_in_tx()` 保持短事务（正常提交，异常回滚）；
    - 关闭时严格保证先释放所有数据库连接 (`engine.dispose()`)，再关闭 SSH 隧道。
    """

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._tunnel = SSHTunnelManager(settings)
        self._engine: Engine | None = None

    @property
    def engine(self) -> Engine:
        if self._engine is None:
            raise RuntimeError("数据库连接池尚未初始化，请先调用 start()")
        return self._engine

    @property
    def tunnel_active(self) -> bool:
        return self._tunnel.is_active

    async def start(self) -> None:
        """先校验数据库凭据并启动 SSH 隧道，再构建 SQLAlchemy Engine。"""
        if not self._settings.rpa_db_user or not self._settings.rpa_db_password:
            raise RuntimeError("请设置环境变量 RPA_DB_USER 和 RPA_DB_PASSWORD")

        local_port = await self._tunnel.start()
        try:
            url = URL.create(
                drivername="postgresql+psycopg",
                username=self._settings.rpa_db_user,
                password=self._settings.rpa_db_password,
                host="127.0.0.1",
                port=local_port,
                database=self._settings.rpa_db_name,
            )
            self._engine = create_engine(
                url,
                pool_size=self._settings.max_concurrency + 2,
                max_overflow=4,
                pool_pre_ping=True,
                pool_recycle=1800,
                connect_args={
                    "hostaddr": "127.0.0.1",
                    "connect_timeout": self._settings.db_connect_timeout,
                },
            )
        except Exception:
            await self._tunnel.close()
            raise

    async def close(self) -> None:
        """严格按逆序清理：先断开数据库引擎连接池，再关闭 SSH 隧道。"""
        try:
            if self._engine is not None:
                await asyncio.to_thread(self._engine.dispose)
                self._engine = None
                logger.info("PostgreSQL 连接池已释放")
        finally:
            await self._tunnel.close()

    @contextmanager
    def transaction(self) -> Iterator[Connection]:
        """短事务上下文：正常自动提交，异常自动回滚并释放连接。"""
        with self.engine.begin() as conn:
            yield conn

    async def run_in_tx(self, fn: Callable[[Connection], T]) -> T:
        """在独立线程中执行同步短事务，兼容 Windows ProactorEventLoop。"""

        def _runner() -> T:
            with self.transaction() as conn:
                return fn(conn)

        return await asyncio.to_thread(_runner)

    async def __aenter__(self) -> DatabaseManager:
        await self.start()
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.close()


async def run_db_self_check(settings: Settings) -> dict[str, Any]:
    """只读自检：验证 SSH 隧道可达性及 PostgreSQL 库名/用户身份。"""
    if not settings.rpa_db_user or not settings.rpa_db_password:
        tunnel = SSHTunnelManager(settings)
        async with tunnel:
            opened = tunnel.is_active
            port = tunnel.local_bind_port
        closed = not tunnel.is_active
        logger.warning(
            "SSH 隧道验证完成 (opened={}, local_port={}, closed={})，但缺少 RPA_DB_USER/RPA_DB_PASSWORD",
            opened,
            port,
            closed,
        )
        raise RuntimeError(
            f"SSH 隧道已通 (opened={opened}, closed={closed})，但缺少数据库环境变量 RPA_DB_USER / RPA_DB_PASSWORD，未执行数据库自检"
        )

    results: list[tuple[int, str, str]] = []
    db = DatabaseManager(settings)
    async with db:
        for _ in range(2):
            row = await db.run_in_tx(
                lambda conn: conn.execute(
                    text("SELECT 1, current_database(), current_user")
                ).fetchone()
            )
            if row is None or tuple(row) != (1, settings.rpa_db_name, settings.rpa_db_user):
                raise RuntimeError(
                    f"数据库或登录身份不匹配: expected={(1, settings.rpa_db_name, settings.rpa_db_user)}, actual={row}"
                )
            results.append((int(row[0]), str(row[1]), str(row[2])))

    return {
        "ok": True,
        "database": settings.rpa_db_name,
        "user": settings.rpa_db_user,
        "checks": len(results),
        "tunnel_closed": not db.tunnel_active,
    }
