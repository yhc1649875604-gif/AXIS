"""连接经人工审核初始化的官方 Checkpoint Schema。"""

from contextlib import asynccontextmanager

from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from psycopg.conninfo import make_conninfo

from app.core.exceptions import ChatRunError


@asynccontextmanager
async def open_harness_checkpointer(conninfo: str):
    connection = make_conninfo(conninfo, options="-c search_path=agent_checkpoint")
    async with AsyncPostgresSaver.from_conn_string(connection) as saver:
        async with saver.conn.cursor() as cursor:
            await cursor.execute(
                "SELECT to_regclass('agent_checkpoint.checkpoint_migrations') AS ledger"
            )
            if (await cursor.fetchone())["ledger"] is None:
                raise ChatRunError(
                    "checkpoint_setup_required", "需要初始化已审核的 Checkpoint Schema"
                )
            await cursor.execute(
                "SELECT v FROM agent_checkpoint.checkpoint_migrations ORDER BY v"
            )
            applied = [row["v"] async for row in cursor]
            if applied != list(range(len(saver.MIGRATIONS))):
                raise ChatRunError(
                    "checkpoint_incompatible", "Checkpoint 迁移版本与当前组件不兼容"
                )
        yield saver
