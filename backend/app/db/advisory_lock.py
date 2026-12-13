from contextlib import asynccontextmanager

from sqlalchemy import BigInteger, func, literal, select
from sqlalchemy.ext.asyncio import AsyncEngine


@asynccontextmanager
async def session_advisory_lock(engine: AsyncEngine, key: int):
    # 会话锁只占用专用连接。验证期间不持有行锁或业务事务。
    async with engine.connect() as connection:
        await connection.execution_options(isolation_level="AUTOCOMMIT")
        acquired = False
        try:
            acquired = await connection.scalar(
                select(func.pg_try_advisory_lock(literal(key, type_=BigInteger)))
            )
        except BaseException:
            # 获取锁时取消可能让客户端不知道服务端是否已经拿锁。
            await connection.invalidate()
            raise

        try:
            yield acquired
        finally:
            if acquired:
                try:
                    released = await connection.scalar(
                        select(func.pg_advisory_unlock(literal(key, type_=BigInteger)))
                    )
                    if not released:
                        await connection.invalidate()
                except BaseException:
                    # 关闭物理连接，防止仍持锁的连接回到池中。
                    await connection.invalidate()
                    raise
