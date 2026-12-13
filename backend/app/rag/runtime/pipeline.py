import asyncio

from sqlalchemy import func, update

from app.rag.models.knowledge_base_document import KnowledgeBaseDocument
from app.rag.runtime.identity import RagDataError
from app.rag.services.import_admission import _owner, _source
from app.rag.runtime.import_timing import import_stage
from app.rag.repositories.milvus_store import embed_rows
from app.rag.parsing.text_loaders import ParseRejected
from app.rag.repositories.knowledge_base_repository import get_document_version


class ImportStopped(RuntimeError):
    """文档已取消或删除，当前任务停止。"""


async def _update_processing(db, scope, **values):
    updated = await db.execute(
        update(KnowledgeBaseDocument)
        .where(
            KnowledgeBaseDocument.knowledge_base_id == scope.knowledge_base_id,
            KnowledgeBaseDocument.document_id == scope.document_id,
            KnowledgeBaseDocument.document_version_id == scope.document_version_id,
            KnowledgeBaseDocument.status == "processing",
        )
        .values(updated_at=func.clock_timestamp(), **values)
    )
    return updated.rowcount == 1


async def run_import_pipeline(
    execution,
    task,
    owner_id,
    created_at,
    *,
    assets,
    parser,
    chunker,
    milvus,
    embed,
    source_bucket,
    allowed_types,
):
    scope = task.scope

    async def progress(value):
        async with execution.transaction() as db:
            if not await _update_processing(db, scope, progress=value):
                raise ImportStopped("文档已取消或删除")

    async def still_processing():
        async with execution.transaction() as db:
            row = await get_document_version(
                db,
                scope.knowledge_base_id,
                scope.document_id,
                scope.document_version_id,
            )
            if row is None or row.status != "processing":
                raise ImportStopped("文档已取消或删除")

    async with assets.open_verified(
        user_id=owner_id, asset_id=task.source.id
    ) as source:
        await progress(10)
        with import_stage(scope, "parse"):
            canonical = await parser(source, task)
    if canonical.status != "parsed":
        raise ParseRejected(",".join(canonical.warnings) or canonical.status)
    await progress(35)

    with import_stage(scope, "chunk_build"):
        chunks = await asyncio.to_thread(chunker.build_chunks, scope, canonical)
    del canonical
    await progress(50)

    confirmed = 0
    witness = None
    for batch in chunker.batches(chunks):
        with import_stage(scope, "embedding"):
            deadline = asyncio.get_running_loop().time() + 29
            rows = await embed_rows(batch, created_at, embed, deadline)
        await still_processing()
        with import_stage(scope, "milvus_write_and_readback"):
            await milvus.write_batch(scope, rows)
        confirmed += len(rows)
        if witness is None:
            witness = rows[0]
        await progress(50 + 45 * confirmed // len(chunks))

    with import_stage(scope, "milvus_complete_and_search_ready"):
        await milvus.verify_count(scope, len(chunks))
        await milvus.verify_search_ready(scope, witness)
    with import_stage(scope, "publish"):
        async with execution.transaction() as db:
            await _owner(db, scope.knowledge_base_id, owner_id, locked=True)
            latest = await _source(
                db, task.source.id, owner_id, source_bucket, allowed_types
            )
            if latest != task.source:
                raise RagDataError("发布时的原件版本已变化")
            if not await _update_processing(db, scope, status="ready", progress=100):
                raise ImportStopped("文档已取消或删除")
