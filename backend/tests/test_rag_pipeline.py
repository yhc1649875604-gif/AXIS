from hashlib import sha256
from types import SimpleNamespace

import pytest
from sqlalchemy import URL
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from test_rag_business_tables import MIGRATE, P4_RAG, create_parent_tables, seed
from test_rag_business_tables import pg16 as pg16
from test_rag_business_tables import target_db as target_db

from app.rag.runtime.identity import DocumentScope
from app.rag.services import import_admission
from app.rag.services.import_admission import accept_document, request_document_deletion
from app.rag.services.recall import authorized_scope
from app.rag.workers.rag_worker import poll_import_once


@pytest.fixture
def import_db(target_db, monkeypatch):
    conn = target_db
    create_parent_tables(conn)
    owner, asset = seed(conn)
    conn.execute(MIGRATE)
    conn.execute(P4_RAG)
    conn.execute(
        """UPDATE agent.assets SET bucket='source',object_key=%s,status='ready',
        oss_etag='"abc"',verified_sha256=%s,mime_type='application/pdf',size_bytes=5 WHERE id=%s""",
        (f"assets/{owner}/rag/daily/sample.pdf", sha256(b"file!").digest(), asset),
    )
    member = conn.execute(
        "INSERT INTO agent.users(username,password_hash) VALUES ('member','x') RETURNING id"
    ).fetchone()[0]
    kb, other = [
        conn.execute(
            "INSERT INTO agent.knowledge_bases(name,owner_user_id) VALUES('fixture',%s) RETURNING id",
            (owner,),
        ).fetchone()[0]
        for _ in range(2)
    ]
    info = conn.info
    engine = create_async_engine(
        URL.create(
            "postgresql+asyncpg",
            username=info.user,
            database=info.dbname,
            query={"host": info.host},
        )
    )
    monkeypatch.setattr(
        import_admission, "settings", SimpleNamespace(oss_bucket="source")
    )
    return conn, engine, owner, member, asset, kb, other


async def admit(engine, owner, asset, kb, name="Policy"):
    async with async_sessionmaker(engine)() as db:
        return await accept_document(
            db, kb, owner, name, asset, allowed_types={"application/pdf"}
        )


@pytest.mark.asyncio
async def test_import_failure_delete_and_same_name_with_real_postgres(import_db):
    conn, engine, owner, _, asset, kb, _ = import_db
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    cleared = []

    async def fail_after_claim(_execution, task, user_id, _created_at):
        assert task.source.id == asset and user_id == owner
        raise TimeoutError

    async def clear_version(document_scope):
        cleared.append(document_scope)

    async def accept():
        async with sessions() as db:
            return await accept_document(
                db, kb, owner, "Policy", asset, allowed_types={"application/pdf"}
            )

    async def poll():
        return await poll_import_once(
            sessions,
            engine,
            fail_after_claim,
            SimpleNamespace(clear_version=clear_version),
            "source",
            {"application/pdf"},
        )

    try:
        original = await accept()
        assert await accept() == original
        assert await poll()
        assert (await accept()).status == "failed"
        published = await authorized_scope(sessions, owner, kb, max_pairs=10)
        assert not published.documents
        async with sessions() as db:
            deleted = await request_document_deletion(
                db, kb, original.document_id, owner
            )
        assert deleted.status == "deleting"
        assert await poll()
        assert cleared == [
            DocumentScope(kb, original.document_id, original.document_version_id)
        ]
        replacement = await accept()
        assert replacement.status == "pending"
        assert replacement.document_version_id != original.document_version_id
        assert conn.execute(
            "SELECT COUNT(*) FROM agent.assets WHERE id=%s", (asset,)
        ).fetchone() == (1,)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_whole_library_delete_marks_all_versions_and_reuses_worker(import_db):
    import asyncio

    from app.rag.runtime.pipeline import _update_processing
    from app.rag.services.import_admission import (
        ImportUnavailable,
        _owner,
        document_status,
    )
    from app.rag.services.knowledge_base_service import (
        KnowledgeBaseUnavailable,
        delete_knowledge_base,
        read_knowledge_base,
        resolve_original,
    )
    from app.rag.services.recall import RecallAccessDenied

    conn, engine, owner, member, asset, kb, other = import_db
    outsider = conn.execute(
        "INSERT INTO agent.users(username,password_hash) VALUES ('outsider','x') RETURNING id"
    ).fetchone()[0]
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    docs = {
        status: await admit(engine, owner, asset, kb, name=status)
        for status in (
            "pending",
            "processing",
            "ready",
            "failed",
            "deleting",
        )
    }
    untouched = await admit(engine, owner, asset, other, name="still referenced")
    for status, item in {**docs, "other": untouched}.items():
        actual = (
            "ready"
            if status == "other"
            else "pending"
            if status == "processing"
            else status
        )
        progress = {"ready": 100, "deleting": 97, "failed": 61}.get(actual, 0)
        conn.execute(
            "UPDATE agent.knowledge_base_documents SET status=%s,progress=%s,"
            "updated_at=clock_timestamp()+interval '1 minute' WHERE document_id=%s",
            (actual, progress, item.document_id),
        )
    # Ensure the importing worker takes the document that we stop while it holds its execution lock.
    conn.execute(
        "UPDATE agent.knowledge_base_documents SET updated_at=clock_timestamp() WHERE document_id=%s",
        (docs["processing"].document_id,),
    )
    scopes = {
        name: DocumentScope(kb, item.document_id, item.document_version_id)
        for name, item in docs.items()
    }
    untouched_scope = DocumentScope(
        other, untouched.document_id, untouched.document_version_id
    )
    vectors = {scopes["ready"], scopes["failed"], scopes["processing"], untouched_scope}
    cleared = []
    entered = asyncio.Event()
    release = asyncio.Event()
    fail_clear = True

    async def clear(scope):
        if scope == scopes["ready"] and fail_clear:
            raise TimeoutError
        vectors.discard(scope)
        cleared.append(scope)

    async def in_flight(execution, task, uid, _created):
        assert task.scope == scopes["processing"]
        entered.set()
        await release.wait()
        async with execution.transaction() as db:
            # The real pipeline must pass both these checks to publish.
            with pytest.raises(ImportUnavailable):
                await _owner(db, kb, uid, locked=True)
            assert not await _update_processing(
                db, task.scope, status="ready", progress=100
            )
        raise TimeoutError  # The worker's normal failure update must not overwrite deleting.

    async def poll():
        return await poll_import_once(
            sessions,
            engine,
            in_flight,
            SimpleNamespace(clear_version=clear),
            "source",
            {"application/pdf"},
        )

    async def delete(uid):
        async with sessions() as db:
            await delete_knowledge_base(db, uid, kb)

    job = asyncio.create_task(poll())
    try:
        await asyncio.wait_for(entered.wait(), 3)
        assert (await authorized_scope(sessions, owner, kb, max_pairs=10)).documents
        with pytest.raises(RecallAccessDenied):
            await authorized_scope(sessions, member, kb, max_pairs=10)
        for uid in (member, outsider):
            with pytest.raises(KnowledgeBaseUnavailable):
                await delete(uid)
        earlier = conn.execute(
            "SELECT updated_at FROM agent.knowledge_base_documents WHERE document_id=%s",
            (docs["deleting"].document_id,),
        ).fetchone()[0]

        await asyncio.wait_for(delete(owner), 3)
        states = conn.execute(
            "SELECT name,status,progress,updated_at FROM agent.knowledge_base_documents WHERE knowledge_base_id=%s",
            (kb,),
        ).fetchall()
        assert len(states) == len(docs) and {row[1] for row in states} == {"deleting"}
        assert {row[0]: row[2] for row in states}["ready"] == 99
        assert next(row[3] for row in states if row[0] == "deleting") == earlier
        with pytest.raises(KnowledgeBaseUnavailable):
            await delete(owner)
        async with sessions() as db:
            with pytest.raises(KnowledgeBaseUnavailable):
                await read_knowledge_base(db, owner, kb)
            with pytest.raises(KnowledgeBaseUnavailable):
                await resolve_original(db, owner, kb, docs["ready"].document_id)
            with pytest.raises(ImportUnavailable):
                await document_status(db, kb, docs["ready"].document_id, owner)
        with pytest.raises(RecallAccessDenied):
            await authorized_scope(sessions, owner, kb, max_pairs=10)
        assert not any(
            row.knowledge_base_id == kb
            for row in (
                await authorized_scope(sessions, owner, None, max_pairs=10)
            ).documents
        )
        with pytest.raises(ImportUnavailable):
            await admit(engine, owner, asset, kb, name="new")

        release.set()
        assert await job
        assert conn.execute(
            "SELECT status FROM agent.knowledge_base_documents WHERE document_id=%s",
            (docs["processing"].document_id,),
        ).fetchone() == ("deleting",)
        for _ in range(len(docs) - 1):
            assert await poll()
        assert not await poll()
        assert conn.execute(
            "SELECT status FROM agent.knowledge_base_documents WHERE knowledge_base_id=%s",
            (kb,),
        ).fetchall() == [("deleting",)]
        assert scopes["ready"] in vectors
        fail_clear = False
        assert await poll() and not await poll()
        assert set(cleared) == set(scopes.values()) and len(cleared) == len(docs)
        assert vectors == {untouched_scope}
        assert conn.execute(
            "SELECT status FROM agent.knowledge_base_documents WHERE document_id=%s",
            (untouched.document_id,),
        ).fetchone() == ("ready",)
        assert conn.execute(
            "SELECT status FROM agent.assets WHERE id=%s", (asset,)
        ).fetchone() == ("ready",)
    finally:
        release.set()
        await asyncio.gather(job, return_exceptions=True)
        await engine.dispose()


@pytest.mark.asyncio
async def test_library_delete_waits_for_admission_and_marks_its_new_document(
    import_db, monkeypatch
):
    import asyncio

    from app.rag.services.knowledge_base_service import delete_knowledge_base

    conn, engine, owner, _, asset, kb, _ = import_db
    sessions = async_sessionmaker(engine)
    entered, release = asyncio.Event(), asyncio.Event()
    read_source = import_admission._source

    async def paused_source(*args):
        entered.set()
        await release.wait()
        return await read_source(*args)

    async def delete():
        async with sessions() as db:
            await delete_knowledge_base(db, owner, kb)

    monkeypatch.setattr(import_admission, "_source", paused_source)
    admission = asyncio.create_task(admit(engine, owner, asset, kb))
    deletion = None
    try:
        await asyncio.wait_for(entered.wait(), 3)
        deletion = asyncio.create_task(delete())
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(asyncio.shield(deletion), 0.1)
        release.set()
        document = await asyncio.wait_for(admission, 3)
        await asyncio.wait_for(deletion, 3)
        assert conn.execute(
            "SELECT status FROM agent.knowledge_base_documents WHERE document_id=%s",
            (document.document_id,),
        ).fetchone() == ("deleting",)
    finally:
        release.set()
        for task in (admission, deletion):
            if task is not None:
                await asyncio.gather(task, return_exceptions=True)
        await engine.dispose()


@pytest.mark.asyncio
async def test_disabled_library_blocks_pending_claim_and_keeps_pending(import_db):
    import asyncio

    from sqlalchemy import text

    conn, engine, owner, _, asset, kb, _ = import_db
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    calls = []

    async def process(_execution, task, *_args):
        calls.append(task.document_id)

    async def poll():
        return await poll_import_once(
            sessions, engine, process, None, "source", {"application/pdf"}
        )

    try:
        item = await admit(engine, owner, asset, kb)
        async with sessions.begin() as db:
            await db.execute(
                text("UPDATE agent.knowledge_bases SET status='disabled' WHERE id=:kb"),
                {"kb": kb},
            )
            pending = asyncio.create_task(poll())
            async with asyncio.timeout(4):
                while not conn.execute("""
                    SELECT EXISTS (SELECT 1 FROM pg_stat_activity
                    WHERE datname=current_database() AND wait_event_type='Lock'
                      AND query LIKE '%knowledge_bases%FOR UPDATE%')
                """).fetchone()[0]:
                    await asyncio.sleep(0.01)
            assert not pending.done()
        assert not await pending
        assert calls == []
        assert conn.execute(
            "SELECT status FROM agent.knowledge_base_documents WHERE document_id=%s",
            (item.document_id,),
        ).fetchone() == ("pending",)
        conn.execute(
            "UPDATE agent.knowledge_bases SET status='active' WHERE id=%s", (kb,)
        )
        assert await poll()
        assert calls == [item.document_id]
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["disable", "delete"])
async def test_revoke_between_import_and_ready_publication(import_db, monkeypatch, change):
    import asyncio
    from contextlib import asynccontextmanager

    from app.rag.runtime import pipeline
    from app.rag.schemas.knowledge_base import KnowledgeBaseStatusUpdate
    from app.rag.services.knowledge_base_service import delete_knowledge_base, update_status

    conn, engine, owner, _, asset, kb, _ = import_db
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    entered, release = asyncio.Event(), asyncio.Event()
    claims = []

    @asynccontextmanager
    async def open_verified(**kwargs):
        assert kwargs == {"user_id": owner, "asset_id": asset}
        yield None

    async def parse(_source, _task):
        return SimpleNamespace(status="parsed", warnings=[])

    async def embed_rows(_batch, _created, _embed, _deadline):
        return [object()]

    async def noop(*_args):
        pass

    async def verify_search_ready(*_args):
        entered.set()
        await release.wait()

    milvus = SimpleNamespace(write_batch=noop, verify_count=noop,
                             verify_search_ready=verify_search_ready)
    chunker = SimpleNamespace(build_chunks=lambda *_: [object()],
                              batches=lambda chunks: [chunks])
    monkeypatch.setattr(pipeline, "embed_rows", embed_rows)

    async def run_import(execution, task, user_id, created_at):
        claims.append(task.document_id)
        await pipeline.run_import_pipeline(
            execution, task, user_id, created_at,
            assets=SimpleNamespace(open_verified=open_verified), parser=parse,
            chunker=chunker, milvus=milvus, embed=None,
            source_bucket="source", allowed_types={"application/pdf"},
        )

    async def poll():
        return await poll_import_once(sessions, engine, run_import, milvus,
                                      "source", {"application/pdf"})

    job = None
    try:
        item = await admit(engine, owner, asset, kb)
        job = asyncio.create_task(poll())
        await asyncio.wait_for(entered.wait(), 3)
        assert conn.execute(
            "SELECT status,progress FROM agent.knowledge_base_documents WHERE document_id=%s",
            (item.document_id,),
        ).fetchone() == ("processing", 95)
        async with sessions() as db:
            if change == "delete":
                await delete_knowledge_base(db, owner, kb)
            else:
                await update_status(db, owner, kb, KnowledgeBaseStatusUpdate(status="disabled"))
        release.set()
        assert await asyncio.wait_for(job, 3)
        assert conn.execute(
            "SELECT status,progress FROM agent.knowledge_base_documents WHERE document_id=%s",
            (item.document_id,),
        ).fetchone() in ([("failed", 95)] if change == "disable" else [("deleting", 95), None])
        if change == "disable":
            async with sessions() as db:
                await update_status(db, owner, kb, KnowledgeBaseStatusUpdate(status="active"))
            assert not await poll()
        assert claims == [item.document_id]
    finally:
        release.set()
        if job is not None:
            await asyncio.gather(job, return_exceptions=True)
        await engine.dispose()
