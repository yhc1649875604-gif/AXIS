import asyncio
import logging
import signal
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path

from sqlalchemy import select

from app.rag.chunking.strategy import ReviewRequired
from app.rag.models.knowledge_base import KnowledgeBase
from app.rag.models.knowledge_base_document import KnowledgeBaseDocument
from app.rag.parsing.text_loaders import ParseRejected
from app.rag.repositories.knowledge_base_repository import active_actor
from app.rag.runtime.document_lock import acquire_document_lock
from app.rag.runtime.identity import DocumentScope, RagDataError, RagUnavailable
from app.rag.runtime.import_timing import import_stage
from app.rag.runtime.pipeline import ImportStopped, _update_processing
from app.rag.runtime.worker_ipc import open_worker_socket
from app.rag.services.import_admission import ParseInput, _source

logger = logging.getLogger(__name__)


async def poll_import_once(
    sessions, engine, run_import, milvus, source_bucket, allowed_types
):
    doc = KnowledgeBaseDocument
    kb = KnowledgeBase
    scope_fields = (doc.knowledge_base_id, doc.document_id, doc.document_version_id)
    async with sessions() as db:
        rows = (
            await db.execute(
                select(*scope_fields)
                .join(kb, kb.id == doc.knowledge_base_id)
                .where(
                    doc.status.in_(("deleting", "processing"))
                    | (
                        (doc.status == "pending")
                        & (kb.status == "active")
                        & kb.deleted_at.is_(None)
                    )
                )
                .order_by(doc.updated_at, doc.document_id)
                .limit(32)
            )
        ).all()

    for keys in rows:
        scope = DocumentScope(*keys)
        async with acquire_document_lock(engine, scope.execution_identity) as execution:
            if execution is None:
                continue
            async with execution.transaction() as db:
                # 管理、领取与发布按知识库、文档的相同顺序加锁。
                library = await db.scalar(
                    select(kb).where(kb.id == scope.knowledge_base_id).with_for_update()
                )
                if library is None:
                    continue
                row = await db.scalar(
                    select(doc)
                    .where(
                        doc.document_id == scope.document_id,
                        doc.document_version_id == scope.document_version_id,
                        doc.knowledge_base_id == scope.knowledge_base_id,
                    )
                    .with_for_update()
                )
                if row is None:
                    continue
                owner_id = library.owner_user_id
                if row.status == "processing":
                    # 持有同版本执行锁意味着之前的 Worker 已退出，不接管其半成品。
                    await _update_processing(db, scope, status="failed")
                    logger.warning("rag_import_interrupted doc=%s", scope.document_id)
                    return True
                deleting = row.status == "deleting"
                if not deleting:
                    if (
                        row.status != "pending"
                        or library.status != "active"
                        or library.deleted_at is not None
                        or not await db.scalar(select(active_actor(owner_id)))
                    ):
                        continue
                    row.status = "processing"
            if deleting:
                try:
                    await milvus.clear_version(scope)
                except Exception as error:
                    logger.warning(
                        "rag_document_delete_failed doc=%s kind=%s",
                        scope.document_id,
                        type(error).__name__,
                    )
                    continue
                async with execution.transaction() as db:
                    existing = await db.get(doc, scope.document_id)
                    if (
                        existing is not None
                        and existing.status == "deleting"
                        and (
                            existing.document_version_id == scope.document_version_id
                            and existing.knowledge_base_id == scope.knowledge_base_id
                        )
                    ):
                        await db.delete(existing)
                return True

            try:
                with import_stage(scope, "total"):
                    async with execution.transaction() as db:
                        source = await _source(
                            db,
                            row.source_asset_id,
                            owner_id,
                            source_bucket,
                            allowed_types,
                        )
                    task = ParseInput(
                        knowledge_base_id=scope.knowledge_base_id,
                        document_id=scope.document_id,
                        document_version_id=scope.document_version_id,
                        source=source,
                    )
                    await run_import(execution, task, owner_id, row.created_at)
            except ImportStopped:
                pass
            except Exception as error:
                reason = (
                    str(error)
                    if isinstance(
                        error,
                        (
                            RagDataError,
                            ParseRejected,
                            RagUnavailable,
                            ReviewRequired,
                        ),
                    )
                    else type(error).__name__
                )
                logger.warning(
                    "rag_import_failed doc=%s reason=%s", scope.document_id, reason
                )
                async with execution.transaction() as db:
                    await _update_processing(db, scope, status="failed")
            return True
    return False


async def run_model_worker(path: Path, build_runner: Callable, stop: asyncio.Event):
    # 先在子进程内加载常驻模型，就绪后才创建 IPC。
    runner = await asyncio.to_thread(build_runner)
    async with open_worker_socket(path, runner):
        await stop.wait()


async def serve_model_worker(path: Path, build_runner: Callable):
    loop = asyncio.get_running_loop()
    stop = asyncio.Event()
    for signum in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(signum, stop.set)
    try:
        await run_model_worker(path, build_runner, stop)
    finally:
        for signum in (signal.SIGTERM, signal.SIGINT):
            loop.remove_signal_handler(signum)


async def run_import_worker(
    poll_once,
    stop: asyncio.Event,
    *,
    poll_seconds: float,
):
    if poll_seconds <= 0:
        raise ValueError("导入轮询间隔必须为正")
    while not stop.is_set():
        if not await poll_once():
            with suppress(TimeoutError):
                async with asyncio.timeout(poll_seconds):
                    await stop.wait()
