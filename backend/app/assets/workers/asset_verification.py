"""独立文件验证进程。轮询 PostgreSQL，任务不会随 API 进程重启丢失。"""

import argparse
import asyncio
import logging
import os
import signal

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.assets.clients.asset_oss_reader import OssAssetReader, rag_source_reader
from app.core.asset_errors import AssetNotFoundError, AssetStateConflictError
from app.core.config import settings
from app.db.session import ASYNC_DATABASE_URL
from app.assets.repositories.asset_repository import due_asset_jobs
from app.assets.services.asset_verification_service import (
    AssetVerificationService,
    AssetVerificationUnavailable,
)

logger = logging.getLogger(__name__)


async def run_worker(
    sessions,
    service,
    bucket,
    *,
    poll_interval=2,
    stop_event=None,
    rag_originals=False,
):
    stop = stop_event if stop_event is not None else asyncio.Event()
    loop = asyncio.get_running_loop()
    next_heartbeat = 0.0

    def heartbeat():
        nonlocal next_heartbeat
        now = loop.time()
        if now >= next_heartbeat:
            logger.info(
                "asset_verification_worker_heartbeat pid=%d",
                os.getpid(),
            )
            next_heartbeat = now + 30

    while not stop.is_set():
        try:
            async with sessions() as db:
                jobs = await due_asset_jobs(db, bucket, limit=8, rag_originals=rag_originals)
            heartbeat()
            for asset_id, user_id in jobs:
                # 停机信号仅阻止领取新任务，已开始验真的任务先完成，意外中断则由截止时间结案。
                if stop.is_set():
                    return
                try:
                    await service.verify(user_id=user_id, asset_id=asset_id)
                except (
                    AssetVerificationUnavailable,
                    AssetStateConflictError,
                    AssetNotFoundError,
                ):
                    pass
                heartbeat()
        except Exception as exc:
            logger.error("asset_verification_worker_error kind=%s", type(exc).__name__)
        try:
            await asyncio.wait_for(stop.wait(), timeout=poll_interval)
        except TimeoutError:
            pass


async def main(*, rag_originals=False):
    if rag_originals:
        from app.rag.runtime.deployment import development_target

        if not development_target(settings):
            raise RuntimeError("知识库原件验真需要已配置的日常开发环境")
    engine = create_async_engine(
        ASYNC_DATABASE_URL,
        pool_size=3,
        max_overflow=0,
        pool_timeout=10,
        connect_args={"timeout": 8, "command_timeout": 15},
    )
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        signals = (signal.SIGINT, signal.SIGTERM)
        for sig in signals:
            loop.add_signal_handler(sig, stop.set)
        try:
            await run_worker(
                sessions,
                AssetVerificationService(
                    session_factory=sessions,
                    lock_engine=engine,
                    reader=rag_source_reader() if rag_originals else OssAssetReader(settings.oss_bucket),
                ),
                settings.oss_bucket,
                stop_event=stop, rag_originals=rag_originals,
            )
        finally:
            for sig in signals:
                loop.remove_signal_handler(sig)
    finally:
        await engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rag-originals", action="store_true")
    options = parser.parse_args()
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s"
    )
    asyncio.run(main(rag_originals=options.rag_originals))
