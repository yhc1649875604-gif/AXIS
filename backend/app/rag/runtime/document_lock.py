from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from hashlib import sha256

import anyio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession


class DocumentLockLost(RuntimeError):
    """原物理会话或其执行权消失。"""


@dataclass(frozen=True)
class DocumentExecution:
    _connection: AsyncConnection
    _backend_pid: int
    _keys: tuple[int, int]

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[AsyncSession]:
        connection = self._connection
        if connection.closed or connection.invalidated or connection.in_transaction():
            raise DocumentLockLost("RAG 原执行会话不可用")
        high, low = self._keys
        async with connection.begin():
            row = (
                await connection.execute(
                    text("""
                        SELECT pg_backend_pid() AS pid,
                               EXISTS (
                                   SELECT 1 FROM pg_locks
                                   WHERE locktype = 'advisory' AND pid = pg_backend_pid()
                                     AND objsubid = 2 AND granted AND mode = 'ExclusiveLock'
                                     AND classid::bigint = :high AND objid::bigint = :low
                               ) AS held
                    """),
                    {"high": high & 0xFFFFFFFF, "low": low & 0xFFFFFFFF},
                )
            ).one()
            if row.pid != self._backend_pid or not row.held:
                raise DocumentLockLost("RAG 原物理会话未持有本次执行权")
            # 内部会话只借用当前事务，由外层统一提交。禁止在远程 I/O 期间进入此上下文。
            async with AsyncSession(
                bind=connection,
                expire_on_commit=False,
                join_transaction_mode="rollback_only",
            ) as session:
                yield session
                await session.flush()


@asynccontextmanager
async def acquire_document_lock(
    engine: AsyncEngine, identity: str
) -> AsyncIterator[DocumentExecution | None]:
    # PostgreSQL 双 INT32 键空间与已有 Asset 的单 BIGINT 验证锁隔离。
    hashed = sha256(b"rag-execution-v1\x00" + identity.encode("utf-8")).digest()
    keys = tuple(int.from_bytes(hashed[i : i + 4], "big", signed=True) for i in (0, 4))
    params = {"high": keys[0], "low": keys[1]}
    async with engine.connect() as connection:
        try:
            row = (
                await connection.execute(
                    text(
                        "SELECT pg_backend_pid() AS pid, pg_try_advisory_lock(:high, :low) AS held"
                    ),
                    params,
                )
            ).one()
            await connection.commit()
        except BaseException:
            # 结果未知时关闭物理会话，绝不能把可能仍持锁的连接退回池。
            with anyio.CancelScope(shield=True):
                await connection.invalidate()
            raise

        if not row.held:
            yield None
            return

        try:
            yield DocumentExecution(connection, row.pid, keys)
        finally:
            if not connection.invalidated:
                with anyio.CancelScope(shield=True):
                    try:
                        if connection.in_transaction() or not await connection.scalar(
                            text("SELECT pg_advisory_unlock(:high, :low)"), params
                        ):
                            raise DocumentLockLost("RAG 原会话不能确认已释放锁")
                        await connection.commit()
                    except BaseException:
                        await connection.invalidate()
                        raise
