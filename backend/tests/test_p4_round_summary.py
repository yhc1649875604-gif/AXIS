from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import select
from test_agent_runs_migration import (
    SQL,
    claim_summary_run,
    memory_document,
)
from test_agent_runs_migration import ledger_sessions as ledger_sessions
from test_agent_runs_migration import pg16 as pg16
from test_agent_runs_migration import run_sessions as run_sessions

from app.conversation.models.chat_memory import SharedChatMemory
from app.conversation.models.message import Message
from app.conversation.services.chat_context_service import ChatContextService
from app.core.agent_run_state import RunProtocol
from app.llm.services.model_registry import ModelEntry
from app.core.chat_context_policy import MemoryPolicy, ModelBudget
from app.harness.models.agent_run import AgentRun
from app.harness.repositories.agent_run_repository import RunScope
from app.harness.services.agent_run_service import AgentRunService


@pytest.mark.asyncio
async def test_v4_summary_follows_settled_rounds_and_preserves_last_five(
    run_sessions, pg16, monkeypatch
):
    sessions, refs = run_sessions
    # Only the approved shared-memory DDL section, on the disposable test cluster.
    ddl = (SQL / "review/HARNESS_P4__database_candidate.sql").read_text()
    with pg16(sessions.kw["bind"].url.database) as db:
        db.execute(
            ddl[
                ddl.index("CREATE TABLE agent.shared_chat_memories") : ddl.index(
                    "-- P4.03"
                )
            ]
        )
    scope = RunScope(refs["user_id"], refs["conversation_id"])
    runs = AgentRunService(sessions)
    context = ChatContextService(
        runs,
        summaries=True,
        policy=MemoryPolicy(trigger_tokens=128),
        get_summary_model=lambda: None,
        get_budget=lambda _: ModelBudget(context_tokens=16384),
    )
    entry = ModelEntry("qwen", "fixture", None, budget=ModelBudget(context_tokens=16384))
    calls = []

    async def compress(batch):
        calls.append(batch)
        document = memory_document("可靠摘要")
        document["superseded"] = ["过期事实"]
        return document

    monkeypatch.setattr(context.memory, "_compress", compress)
    try:
        async with sessions.begin() as db:
            user_rows = []
            for i in range(7):
                user = Message(
                    conversation_id=scope.conversation_id,
                    role="user",
                    content_blocks=[{"type": "text", "text": f"原始请求 {i}"}],
                )
                assistant = Message(
                    conversation_id=scope.conversation_id,
                    role="assistant",
                    content_blocks=[{"type": "text", "text": f"回复 {i}"}],
                )
                db.add_all([user, assistant])
                await db.flush()
                user_rows.append((user, assistant))
            # Earlier message ID can settle later, as with queued requests.
            order = [1, 0, 2, 3, 4, 5, 6]
            for i, index in enumerate(order):
                user, assistant = user_rows[index]
                db.add(
                    AgentRun(
                        user_id=scope.user_id,
                        conversation_id=scope.conversation_id,
                        user_message_id=user.id,
                        assistant_message_id=assistant.id,
                        client_request_id=uuid4(),
                        request_fingerprint="0" * 64,
                        model_id="qwen",
                        protocol_version=RunProtocol.HARNESS,
                        source_conversation_id=scope.conversation_id,
                        status="completed",
                        result_completeness="complete",
                        generation=1,
                        finished_at=datetime.now(UTC) - timedelta(seconds=60 - i),
                    )
                )
            db.add(
                SharedChatMemory(
                    conversation_id=scope.conversation_id,
                    user_id=scope.user_id,
                    protocol_version=3,
                    covered_message_id=user_rows[-1][0].id,
                    summary=memory_document("旧协议"),
                    summary_model_id="qwen",
                )
            )
        run = await claim_summary_run(runs, scope)

        # Force two batches here to verify recovery after a later failure.
        original_batch_end = context.memory.summary_batch_end
        monkeypatch.setattr(context.memory, "summary_batch_end", lambda entry, prior, groups, start: min(
            start + 1, original_batch_end(entry, prior, groups, start),
        ))
        async def fail_second(batch):
            if batch.target == user_rows[0][0].id:
                raise ValueError("fixture")
            return await compress(batch)

        monkeypatch.setattr(context.memory, "_compress", fail_second)
        messages = await context.build_harness_history(scope, run, entry, max_history=128)
        assert (await context.memory.read_round_summary(scope))[0] == user_rows[1][0].id
        assert messages[0].id == f"shared-summary-{user_rows[1][0].id}"
        assert "过期事实" not in messages[0].content
        assert messages[1].content == "原始请求 0"
        assert len(messages) == 13
        monkeypatch.setattr(context.memory, "_compress", compress)
        messages = await context.build_harness_history(scope, run, entry, max_history=128)
        assert (await context.memory.read_round_summary(scope))[0] == user_rows[0][0].id
        assert len(messages) == 11
        assert [m.content for m in messages[1::2]] == [
            f"原始请求 {i}" for i in range(2, 7)
        ]
        assert [batch.target for batch in calls] == [
            user_rows[1][0].id,
            user_rows[0][0].id,
        ]
        again = await context.build_harness_history(scope, run, entry, max_history=128)
        assert [m.id for m in again] == [m.id for m in messages]
        async with sessions.begin() as db:
            versions = (
                await db.scalars(select(SharedChatMemory.protocol_version))
            ).all()
            assert sorted(versions) == [3, 4]
    finally:
        await sessions.kw["bind"].dispose()


@pytest.mark.asyncio
async def test_history_citation_rechecked_after_library_is_disabled(run_sessions, pg16):
    from sqlalchemy.dialects.postgresql import dialect
    from sqlalchemy.schema import CreateTable
    from test_rag_business_tables import MIGRATE, P4_RAG

    from app.assets.models.asset import Asset
    from app.core.exceptions import ChatRunError
    from app.rag.schemas.citation import CITATION_BLOCK_TYPE

    sessions, refs = run_sessions
    scope = RunScope(refs["user_id"], refs["conversation_id"])
    runs = AgentRunService(sessions)
    try:
        with pg16(sessions.kw["bind"].url.database) as db:
            db.execute(str(CreateTable(Asset.__table__).compile(dialect=dialect())))
            db.execute(MIGRATE)
            db.execute(P4_RAG)
            asset_id = db.execute(
                """
                INSERT INTO agent.assets(user_id,bucket,object_key,declared_mime_type,declared_size_bytes,upload_expires_at)
                VALUES (%s,'fixture','original','text/plain',1,now()) RETURNING id
            """,
                (scope.user_id,),
            ).fetchone()[0]
            kb_id = db.execute(
                "INSERT INTO agent.knowledge_bases(name,owner_user_id) VALUES ('资料',%s) RETURNING id",
                (scope.user_id,),
            ).fetchone()[0]
            doc_id, version = db.execute(
                """
                INSERT INTO agent.knowledge_base_documents(knowledge_base_id,source_asset_id,name,status,progress)
                VALUES (%s,%s,'文档','ready',100) RETURNING document_id,document_version_id
            """,
                (kb_id, asset_id),
            ).fetchone()
        async with sessions.begin() as db:
            user = await db.get(Message, refs["user_message_id"])
            assistant = await db.get(Message, refs["assistant_id"])
            assistant.content_blocks = [
                {"type": "text", "text": "历史回答"},
                {
                    "type": CITATION_BLOCK_TYPE,
                    "items": [
                        {
                            "citation_id": str(uuid4()),
                            "ordinal": 1,
                            "knowledge_base_id": str(kb_id),
                            "document_id": str(doc_id),
                            "document_version_id": str(version),
                            "source_kind": "chunk",
                            "locators": [],
                        }
                    ],
                },
            ]
            db.add(
                AgentRun(
                    user_id=scope.user_id,
                    conversation_id=scope.conversation_id,
                    user_message_id=user.id,
                    assistant_message_id=assistant.id,
                    client_request_id=uuid4(),
                    request_fingerprint="0" * 64,
                    model_id="qwen",
                    protocol_version=RunProtocol.HARNESS,
                    source_conversation_id=scope.conversation_id,
                    status="completed",
                    result_completeness="complete",
                    generation=1,
                    finished_at=datetime.now(UTC) - timedelta(seconds=1),
                )
            )
        current = await claim_summary_run(runs, scope)
        await runs.verify_history_citations(scope, current.id)
        with pg16(sessions.kw["bind"].url.database) as db:
            db.execute(
                "UPDATE agent.knowledge_bases SET status='disabled' WHERE id=%s",
                (kb_id,),
            )
        with pytest.raises(ChatRunError) as captured:
            await runs.verify_history_citations(scope, current.id)
        assert captured.value.code == "history_source_unavailable"
    finally:
        await sessions.kw["bind"].dispose()


@pytest.mark.asyncio
async def test_history_attachment_selection_respects_consumed_round_and_rechecks_asset(ledger_sessions):
    from app.core.exceptions import ChatRunError

    sessions, refs = ledger_sessions
    scope = RunScope(refs["user_id"], refs["conversation_id"])
    runs = AgentRunService(sessions)
    context = ChatContextService(runs, summaries=False, get_summary_model=None,
                                 get_budget=None, policy=MemoryPolicy(), scheduled=True)
    image = {"type": "image", "asset_id": str(uuid4())}
    pending = {"type": "image", "asset_id": str(uuid4())}
    entry = SimpleNamespace(media=frozenset({"image"}), media_unavailable_reason=None)
    try:
        async with sessions.begin() as db:
            user = await db.get(Message, refs["user_message_id"])
            user.content_blocks = [{"type": "text", "text": "历史图片"}, image]
            db.add(Message(conversation_id=scope.conversation_id, role="user", content_blocks=[pending]))
            db.add(AgentRun(
                user_id=scope.user_id, conversation_id=scope.conversation_id,
                user_message_id=user.id, assistant_message_id=refs["assistant_id"],
                client_request_id=uuid4(), request_fingerprint="0" * 64,
                model_id="qwen", protocol_version=RunProtocol.HARNESS,
                source_conversation_id=scope.conversation_id, status="completed",
                result_completeness="complete", generation=1,
                finished_at=datetime.now(UTC) - timedelta(seconds=1),
            ))
        current = await claim_summary_run(runs, scope)
        calls = []

        async def adapt(actual_scope, blocks):
            assert actual_scope == scope
            calls.append(blocks)
            if len(calls) == 2:
                raise ChatRunError("asset_unavailable", "fixture", 404)
            return [{"type": "image_url", "image_url": {"url": "data:image/png;base64,fixture"}}]

        adapter = SimpleNamespace(adapt=adapt)
        request = [{"type": "text", "text": "请分析之前的图片"}]
        result = await context.historical_media(scope, current.id, entry, request, adapter)
        assert result[-1]["type"] == "image_url" and calls == [[image]]
        result = await context.historical_media(scope, current.id, entry, request, adapter)
        assert "不可用" in result[-1]["text"] and len(calls) == 2
        result = await context.historical_media(scope, current.id, entry,
            [{"type": "text", "text": pending["asset_id"]}], adapter)
        assert "不可用" in result[0]["text"] and len(calls) == 2
        assert not await context.historical_media(scope, current.id, entry,
            [{"type": "text", "text": "你好"}], adapter)
    finally:
        await sessions.kw["bind"].dispose()


@pytest.mark.asyncio
async def test_round_summary_crosses_read_batches_without_holding_read_transaction(run_sessions, pg16, monkeypatch):
    sessions, refs = run_sessions
    ddl = (SQL / "review/HARNESS_P4__database_candidate.sql").read_text()
    with pg16(sessions.kw["bind"].url.database) as db:
        db.execute(ddl[ddl.index("CREATE TABLE agent.shared_chat_memories"):ddl.index("-- P4.03")])
    scope = RunScope(refs["user_id"], refs["conversation_id"])
    runs = AgentRunService(sessions)
    context = ChatContextService(runs, summaries=True, get_summary_model=lambda: None,
        get_budget=lambda _: ModelBudget(context_tokens=16384), policy=MemoryPolicy(trigger_tokens=128))
    anchors = []
    compressed = []
    engine = sessions.kw["bind"]

    async def compress(batch):
        assert engine.pool.checkedout() == 0
        compressed.append(batch.target)
        return memory_document("可靠摘要")

    monkeypatch.setattr(context.memory, "_compress", compress)
    try:
        async with sessions.begin() as db:
            for index in range(38):
                user = Message(conversation_id=scope.conversation_id, role="user",
                               content_blocks=[{"type": "text", "text": f"历史请求 {index}"}])
                assistant = Message(conversation_id=scope.conversation_id, role="assistant",
                                    content_blocks=[{"type": "text", "text": f"历史回答 {index}"}])
                db.add_all([user, assistant])
                await db.flush()
                anchors.append(user.id)
                db.add(AgentRun(user_id=scope.user_id, conversation_id=scope.conversation_id,
                    user_message_id=user.id, assistant_message_id=assistant.id,
                    client_request_id=uuid4(), request_fingerprint="0" * 64, model_id="qwen",
                    protocol_version=RunProtocol.HARNESS, source_conversation_id=scope.conversation_id,
                    status="completed", result_completeness="complete", generation=1,
                    finished_at=datetime.now(UTC) - timedelta(seconds=40-index)))
        run = await claim_summary_run(runs, scope)
        entry = ModelEntry("qwen", "fixture", None, budget=ModelBudget(context_tokens=16384))
        result = await context.build_harness_history(scope, run, entry, max_history=128)
        assert compressed == [anchors[-6]]
        assert (await context.memory.read_round_summary(scope))[0] == anchors[-6]
        assert [message.id for message in result[1::2]] == [f"message-{key}" for key in anchors[-5:]]
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_run_summary_removes_only_complete_safe_execution_groups(monkeypatch):
    from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
    from app.harness.runtime import harness_graph
    from app.llm.services.model_registry import ModelEntry, ModelRegistry

    def group(key, name, *, reference=False, status="success"):
        call_id = f"call-{key}"
        return [AIMessage(id=key, content="", tool_calls=[{"name": name, "args": {"conversation_id": 1}, "id": call_id}]),
                ToolMessage(id=f"result-{key}", tool_call_id=call_id, status=status, content='{"conversation_id":1,"model_id":"qwen"}',
                            additional_kwargs={"skill_ref": {"id": "fixture"}} if reference else {"summary_safe": True})]

    graph = object.__new__(harness_graph.HarnessGraph)
    graph.models = ModelRegistry([ModelEntry("deepseek", "fixture", object(), supports_structured_output=True)])
    graph.history = ChatContextService(None, summaries=True, get_summary_model=None,
                                       get_budget=None, policy=MemoryPolicy())
    graph.ledger = object()
    context = SimpleNamespace(current_message_id="task", scope=RunScope(1, 1), run_id=1, generation=1)
    state = {"messages": [HumanMessage(id="history", content="历史"),
                          HumanMessage(id="task", content="当前要求"),
                          *group("safe", "another_registered_read"),
                          *group("protected", "load_skill", reference=True),
                          *group("failure", "get_conversation_status", status="error"),
                          *group("latest", "get_conversation_status")],
             "context_summary": {"conversation": {"summary": "shared"}}}
    calls = []

    async def response(*args, **kwargs):
        calls.append((args, kwargs))
        return AIMessage(content='{"completed":["查询"],"results":[],"errors":[],"remaining":[]}', response_metadata={"finish_reason": "stop"})

    monkeypatch.setattr(harness_graph, "invoke_harness_model", response)
    result = await graph.compact_run_groups(state, context, "result-latest", None)
    assert [message.id for message in result.update["messages"]] == ["safe", "result-safe"]
    assert result.update["context_summary"]["conversation"] == state["context_summary"]["conversation"]
    assert result.update["context_summary"]["run"]["anchor"] == "safe"
    assert calls[0][0][4].startswith("run-summary-")
    assert calls[0][1]["response_format"]["json_schema"]["name"] == "run_execution_summary"
    assert not await graph.compact_run_groups({**state, "context_summary": result.update["context_summary"]},
                                             context, "result-latest", None)


@pytest.mark.asyncio
async def test_summary_storage_migration_preserves_large_json_and_blocks_lossy_rollback(run_sessions, pg16):
    import psycopg
    from psycopg.types.json import Jsonb

    sessions, refs = run_sessions
    ddl = (SQL / 'review/HARNESS_P4__database_candidate.sql').read_text()
    path = SQL / 'review'
    with pg16(sessions.kw['bind'].url.database) as conn:
        assert conn.info.dbname.startswith('runtime_') and conn.info.host.startswith('/tmp/run-pg-')
        conn.execute(ddl[ddl.index('CREATE TABLE agent.shared_chat_memories'):ddl.index('-- P4.03')])
        identifier = conn.execute('SELECT system_identifier FROM pg_control_system()').fetchone()[0]

        def fixture_sql(name):
            sql = (path / name).read_text()
            return (sql.replace('harness_p1_dev', conn.info.dbname)
                    .replace('axis_review_role', conn.info.user)
                    .replace('AXIS_TARGET_SYSTEM_ID', str(identifier)))

        original = memory_document('retained prior document')
        conn.execute('''INSERT INTO agent.shared_chat_memories
            (conversation_id,user_id,protocol_version,covered_message_id,summary,summary_model_id)
            VALUES (%s,%s,4,%s,%s,'fixture')''',
            (refs['conversation_id'], refs['user_id'], refs['user_message_id'], Jsonb(original)))
        migration = fixture_sql('HARNESS_P4__summary_capacity_candidate.sql')
        rollback = fixture_sql('HARNESS_P4__summary_capacity_rollback.sql')
        def catalog():
            return conn.execute("""SELECT conname, contype, convalidated, pg_get_constraintdef(oid)
                FROM pg_constraint WHERE conrelid='agent.shared_chat_memories'::regclass
                ORDER BY conname""").fetchall()

        def snapshot():
            return (catalog(), conn.execute("SELECT to_jsonb(m) FROM agent.shared_chat_memories m").fetchall(),
                    conn.execute("SELECT col_description('agent.shared_chat_memories'::regclass, attnum)"
                                 " FROM pg_attribute WHERE attrelid='agent.shared_chat_memories'::regclass"
                                 " AND attname='summary'").fetchone())

        def change_guard(definition):
            conn.execute("ALTER TABLE agent.shared_chat_memories DROP CONSTRAINT shared_memory_summary_ck,"
                         " ADD CONSTRAINT shared_memory_summary_ck " + definition)

        def reject(statement, reason):
            before = snapshot()
            with pytest.raises(psycopg.errors.RaiseException, match=reason):
                conn.execute(statement)
            assert conn.info.transaction_status == psycopg.pq.TransactionStatus.INERROR
            conn.execute('ROLLBACK')
            assert snapshot() == before

        conn.execute("ALTER TABLE agent.shared_chat_memories ADD CONSTRAINT fixture_preserve CHECK (protocol_version > 0)")
        before = snapshot()
        old_guard = next(row[3] for row in before[0] if row[0] == 'shared_memory_summary_ck')
        for good, bad in ((f"'{conn.info.dbname}'", "'wrong_db'"),
                          (f"'{conn.info.user}'", "'wrong_role'"), (str(identifier), '0')):
            reject(migration.replace(good, bad, 1), '目标实例、库或角色不匹配')

        for drift in (old_guard.replace('(covered_message_id > 0)', '(covered_message_id >= 0)'),
                      old_guard + ' NO INHERIT', old_guard + ' NOT VALID'):
            change_guard(drift)
            reject(migration, '已批准前置不符')
        change_guard(old_guard)
        conn.execute(migration)
        after = snapshot()
        assert after[1] == before[1] and after[2] != before[2]
        assert [r for r in after[0] if r[0] != 'shared_memory_summary_ck'] == [
            r for r in before[0] if r[0] != 'shared_memory_summary_ck']
        new_guard = next(row[3] for row in after[0] if row[0] == 'shared_memory_summary_ck')
        assert old_guard.replace(' AND (octet_length((summary)::text) <= 8192)', '') == new_guard
        for good, bad in ((f"'{conn.info.dbname}'", "'wrong_db'"),
                          (f"'{conn.info.user}'", "'wrong_role'"), (str(identifier), '0')):
            reject(rollback.replace(good, bad, 1), '目标实例、库或角色不匹配')
        change_guard(new_guard.replace('(covered_message_id > 0)', '(covered_message_id >= 0)'))
        reject(rollback, '不符合回退前置')
        change_guard(new_guard)
        large = memory_document('合成可追踪事实。' * 16000)
        conn.execute('UPDATE agent.shared_chat_memories SET summary=%s', (Jsonb(large),))
        size, stored = conn.execute('SELECT octet_length(summary::text), summary FROM agent.shared_chat_memories').fetchone()
        assert size > 8192 and stored == large
        reject(rollback, '禁止回退')
        print(f'PostgreSQL {conn.info.server_version}: validated exact guards, isolated JSONB readback {size} bytes')
        conn.execute('UPDATE agent.shared_chat_memories SET summary=%s', (Jsonb(original),))
        conn.execute(rollback)
        assert snapshot() == before
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute('UPDATE agent.shared_chat_memories SET summary=%s', (Jsonb(large),))
    await sessions.kw['bind'].dispose()
