"""P2.04 application deletion and retention on isolated PostgreSQL."""
import asyncio
from datetime import timedelta
from uuid import uuid4

import pytest
from langgraph.checkpoint.base import empty_checkpoint
from sqlalchemy import select, text, update

from app.core.agent_run_state import RunProtocol
from app.core.exceptions import ChatRunError, ConversationNotFoundError
from app.harness.models.agent_run import AgentRun
from app.conversation.models.conversation import Conversation
from app.conversation.models.message import Message
from app.harness.models.run_request import RunRequest
from app.harness.repositories.harness_checkpointer import open_harness_checkpointer
from app.harness.repositories.agent_run_repository import RunScope
from app.harness.services.agent_run_service import AgentRunService
from app.conversation.services.conversation_service import delete_conversation
from app.harness.workers.harness_cleanup import cleanup_terminal_history
from app.harness.services.harness_events import HarnessEvents
from app.harness.services.harness_scheduling import HarnessScheduling
from test_agent_runs_migration import (SQL, chat_request, event_sessions, execute_harness_fixture_sql,
                                       ledger_sessions, pg16, run_sessions)


@pytest.fixture
def cleanup_case(pg16, event_sessions):
    sessions, refs, conninfo = event_sessions
    with pg16(sessions.kw['bind'].url.database) as conn:
        execute_harness_fixture_sql(conn, (SQL / 'migrations/HARNESS_P2_04__terminal_run_cleanup_guard.sql').read_text())
    events = HarnessEvents(sessions, conninfo, include_interactions=True)
    scheduler = HarnessScheduling(AgentRunService(sessions, events), validate=lambda *_: None)
    return sessions, refs, conninfo, events, scheduler


async def finish(scheduler, scope, *, locate=False):
    accepted = await scheduler.submit(scope, chat_request('synthetic task'), kind='start')
    run = await scheduler.run_service.claim(scope, accepted.run_id, timedelta(seconds=30), protocol=RunProtocol.HARNESS)
    if locate:
        from app.harness.services.run_execution_service import ExecutionOutcome, ExecutionRequest, RunExecutionService
        ledger = RunExecutionService(scheduler.sessions, events=scheduler.events)
        req = ExecutionRequest(scope, run.id, run.generation, 'tool', 'msg', 'project_locate', 'one')
        await ledger.settle(req, (await ledger.reserve(req)).row,
                            ExecutionOutcome('succeeded', result={'data': {'authorized': False}}))
    await scheduler.run_service.complete(scope, run.id, run.generation,
        [{'type': 'text', 'text': 'synthetic answer'}], protocol=RunProtocol.HARNESS, result_completeness='complete')
    return run.id


async def put_checkpoint(saver, run_id):
    config = {'configurable': {'thread_id': str(run_id), 'checkpoint_ns': ''}}
    await saver.aput(config, empty_checkpoint(), {'source': 'input', 'step': 0, 'parents': {}}, {})
    assert await saver.aget_tuple(config) is not None
    return config


@pytest.mark.asyncio
async def test_delete_queue_race_checkpoint_retry_and_scope(cleanup_case, monkeypatch):
    sessions, refs, conninfo, events, scheduler = cleanup_case
    scope = RunScope(refs['user_id'], refs['conversation_id'])
    try:
        run_id = await finish(scheduler, scope)
        await scheduler.submit(scope, chat_request('queued'), kind='queue')
        candidate, = await scheduler.queue_candidates()
        async with open_harness_checkpointer(conninfo) as saver:
            config = await put_checkpoint(saver, run_id)
            # Delete acquires the existing conversation lock before a stale
            # scheduler candidate is allowed to attempt promotion.
            from app.conversation.repositories.conversation_repository import delete_conversation_r
            async with sessions.begin() as db:
                assert await delete_conversation_r(db, scope.conversation_id, scope.user_id)
                pending = asyncio.create_task(scheduler.promote(candidate))
                await asyncio.sleep(.05)
                assert not pending.done()
            assert await asyncio.wait_for(pending, 3) is None
            async with sessions.begin() as db:
                assert await db.get(Conversation, scope.conversation_id) is None
                assert await db.get(Conversation, refs['other_conversation_id']) is not None
                assert await db.scalar(select(Message.id).where(Message.conversation_id == scope.conversation_id)) is None
                assert await db.scalar(select(RunRequest.id).where(RunRequest.conversation_id == scope.conversation_id)) is None
                retained = await db.get(AgentRun, run_id)
                assert (retained.user_id, retained.source_conversation_id, retained.conversation_id) == (scope.user_id, scope.conversation_id, None)
            with pytest.raises(ConversationNotFoundError):
                await events.inspection(scope, run_id)
            with pytest.raises(ConversationNotFoundError):
                await scheduler.run_service.query(scope, run_id=run_id)
            original = saver.adelete_thread
            async def failed_delete(thread_id):
                raise OSError('synthetic checkpoint failure')
            monkeypatch.setattr(saver, 'adelete_thread', failed_delete)
            await cleanup_terminal_history(sessions, saver, events.preview)
            async with sessions.begin() as db:
                assert await db.get(AgentRun, run_id) is not None
            assert await saver.aget_tuple(config) is not None
            monkeypatch.setattr(saver, 'adelete_thread', original)
            await cleanup_terminal_history(sessions, saver, events.preview)
            assert await saver.aget_tuple(config) is None
            async with sessions.begin() as db:
                assert await db.get(AgentRun, run_id) is None
    finally:
        await sessions.kw['bind'].dispose()


@pytest.mark.asyncio
async def test_expiration_keeps_business_message_and_protects_unknown(cleanup_case, monkeypatch):
    from app.harness.workers import harness_cleanup
    from app.harness.services import harness_events
    sessions, refs, conninfo, events, scheduler = cleanup_case
    scope = RunScope(refs['user_id'], refs['conversation_id'])
    try:
        run_id = await finish(scheduler, scope, locate=True)
        async with open_harness_checkpointer(conninfo) as saver:
            config = await put_checkpoint(saver, run_id)
            await cleanup_terminal_history(sessions, saver, events.preview)
            assert await saver.aget_tuple(config) is not None
            assert (await events.inspection(scope, run_id))['history_available']
            # Shorten only the clock threshold, exercising actual expiry SQL
            # and official Saver without mutating immutable Run timestamps.
            monkeypatch.setattr(harness_cleanup, 'HISTORY_AGE', timedelta(0))
            monkeypatch.setattr(harness_events, 'HISTORY_AGE', timedelta(0))
            await cleanup_terminal_history(sessions, saver, events.preview)
            assert await saver.aget_tuple(config) is not None
            async with sessions.begin() as db:
                row = await db.get(AgentRun, run_id)
                assert row.memory_maintenance_status == 'pending'
                row.memory_maintenance_status = 'skipped'
                row.memory_maintenance_attempt = 1
            await cleanup_terminal_history(sessions, saver, events.preview)
            assert await saver.aget_tuple(config) is None
            snapshot = await events.inspection(scope, run_id)
            assert not snapshot['history_available'] and not snapshot['planning_available']
            assert await events._page(scope, run_id, 0) == []
            async def unexpected_delete(thread_id):
                pytest.fail("Checkpoint already reclaimed")
            with monkeypatch.context() as patch:
                patch.setattr(saver, 'adelete_thread', unexpected_delete)
                await cleanup_terminal_history(sessions, saver, events.preview)
            async with sessions.begin() as db:
                assert await db.get(Conversation, scope.conversation_id) is not None
                run = await db.get(AgentRun, run_id)
                assert await db.get(Message, run.assistant_message_id) is not None
                # A reconstructed uncertain outcome is a real FK-protected
                # execution record; all its identifying evidence must survive.
                await db.execute(text('''INSERT INTO agent.run_executions
                    (execution_id,attempt,run_id,kind,invocation_key,operation,run_generation,status,error_code,started_at,finished_at)
                    VALUES (:id,1,:run,'tool',:fingerprint,'get_conversation_status',1,'unknown','fixture_unknown',clock_timestamp(),clock_timestamp())'''),
                    {'id': uuid4(), 'run': run_id, 'fingerprint': 'a'*64})
            config = await put_checkpoint(saver, run_id)
            async with sessions() as db:
                await delete_conversation(db, scope.conversation_id, scope.user_id)
            await cleanup_terminal_history(sessions, saver, events.preview)
            assert await saver.aget_tuple(config) is not None
            async with sessions.begin() as db:
                assert await db.get(AgentRun, run_id) is not None
                assert await db.scalar(text("SELECT count(*) FROM agent.run_executions WHERE status='unknown'")) == 1
    finally:
        await sessions.kw['bind'].dispose()


@pytest.mark.asyncio
async def test_audit_retention_and_effective_approval_protection(cleanup_case, monkeypatch):
    from app.harness.models.approval import Approval
    from app.harness.models.run_execution import RunExecution
    from app.harness.workers import harness_cleanup
    sessions, refs, conninfo, events, scheduler = cleanup_case
    scope = RunScope(refs['user_id'], refs['conversation_id'])
    try:
        run_id = await finish(scheduler, scope)
        execution_id = uuid4()
        async with sessions.begin() as db:
            await db.execute(text('''INSERT INTO agent.run_executions
                (execution_id,attempt,run_id,kind,invocation_key,operation,run_generation,status,error_code,finished_at)
                VALUES (:id,1,:run,'tool',:fingerprint,'get_conversation_status',1,'denied','fixture_denied',clock_timestamp())'''),
                {'id': execution_id, 'run': run_id, 'fingerprint': 'b'*64})
            approval = Approval(user_id=scope.user_id, run_id=run_id, source_conversation_id=scope.conversation_id,
                request_kind='operation', request_key='c'*64, target_id=uuid4(), request_payload={'synthetic': True},
                request_hash='d'*64)
            db.add(approval)
            await db.flush()
            approval_id = approval.id
        async with open_harness_checkpointer(conninfo) as saver:
            config = await put_checkpoint(saver, run_id)
            async with sessions() as db:
                await delete_conversation(db, scope.conversation_id, scope.user_id)
            monkeypatch.setattr(harness_cleanup, 'AUDIT_AGE', timedelta(0))
            await cleanup_terminal_history(sessions, saver, events.preview)
            assert await saver.aget_tuple(config) is not None
            async with sessions.begin() as db:
                assert await db.get(RunExecution, (execution_id, 1)) is not None
                assert (await db.get(Approval, approval_id)).status == 'pending'
                # Simulate the explicit safe resolution after independent
                # reconciliation, never as a side effect of cleanup itself.
                await db.execute(update(Approval).where(Approval.id == approval_id).values(status='invalidated'))
            monkeypatch.setattr(harness_cleanup, 'AUDIT_AGE', timedelta(days=30))
            await cleanup_terminal_history(sessions, saver, events.preview)
            assert await saver.aget_tuple(config) is None
            async with sessions.begin() as db:
                assert await db.get(AgentRun, run_id) is not None
                assert await db.get(RunExecution, (execution_id, 1)) is not None
                assert await db.get(Approval, approval_id) is not None
            monkeypatch.setattr(harness_cleanup, 'AUDIT_AGE', timedelta(0))
            await cleanup_terminal_history(sessions, saver, events.preview)
            async with sessions.begin() as db:
                assert await db.get(AgentRun, run_id) is None
                assert await db.get(RunExecution, (execution_id, 1)) is None
                assert await db.get(Approval, approval_id) is None
    finally:
        await sessions.kw['bind'].dispose()


@pytest.mark.asyncio
async def test_active_delete_rejected_and_summary_removed(cleanup_case, pg16):
    sessions, refs, conninfo, events, scheduler = cleanup_case
    scope = RunScope(refs['user_id'], refs['conversation_id'])
    with pg16(sessions.kw['bind'].url.database) as conn:
        conn.execute((SQL / 'migrations/P2_12_01__shared_chat_memory.sql').read_text())
        for c, u in ((scope.conversation_id, scope.user_id), (refs['other_conversation_id'], refs['other_id'])):
            conn.execute('INSERT INTO agent.shared_chat_memories (conversation_id,user_id,protocol_version) VALUES (%s,%s,1)', (c,u))
    try:
        accepted = await scheduler.submit(scope, chat_request('active'), kind='start')
        run = await scheduler.run_service.claim(scope, accepted.run_id, timedelta(seconds=30), protocol=RunProtocol.HARNESS)
        await scheduler.submit(scope, chat_request('queued'), kind='queue')
        async with sessions() as db:
            with pytest.raises(ConversationNotFoundError):
                await delete_conversation(db, scope.conversation_id, refs['other_id'])
            with pytest.raises(ChatRunError, match='先结束'):
                await delete_conversation(db, scope.conversation_id, scope.user_id)
        candidate, = await scheduler.queue_candidates()
        assert candidate.status == 'pending'
        await scheduler.run_service.complete(scope, run.id, run.generation, [{'type':'text','text':'done'}],
            protocol=RunProtocol.HARNESS, result_completeness='complete')
        async with sessions() as db:
            await delete_conversation(db, scope.conversation_id, scope.user_id)
            remaining = (await db.execute(text('SELECT conversation_id,user_id FROM agent.shared_chat_memories'))).all()
            assert remaining == [(refs['other_conversation_id'], refs['other_id'])]
    finally:
        await sessions.kw['bind'].dispose()


@pytest.mark.asyncio
async def test_input_message_dependency_must_be_resolved_before_deletion(cleanup_case):
    from app.harness.models.approval import Approval
    sessions, refs, conninfo, events, scheduler = cleanup_case
    scope = RunScope(refs['user_id'], refs['conversation_id'])
    try:
        run_id = await finish(scheduler, scope)
        async with sessions.begin() as db:
            await db.execute(text('''INSERT INTO agent.approvals
                (user_id,run_id,source_conversation_id,request_kind,request_key,target_id,request_payload,request_hash,
                 status,response_id,decision,response_hash,input_message_id,decided_at)
                VALUES(:owner,:run,:conversation,'input',:key,:target,jsonb_build_object('synthetic', true),:hash,
                'provided',:response,'provide_input',:hash,:message,clock_timestamp())'''),
                {'owner':scope.user_id,'run':run_id,'conversation':scope.conversation_id,
                 'key':'a'*64,'target':uuid4(),'hash':'b'*64,'response':uuid4(),'message':refs['user_message_id']})
        async with sessions() as db:
            with pytest.raises(ChatRunError, match='补充输入仍有'):
                await delete_conversation(db, scope.conversation_id, scope.user_id)
            assert await db.get(Conversation, scope.conversation_id) is not None
            assert await db.get(Message, refs['user_message_id']) is not None
            assert await db.scalar(select(Approval.id).where(Approval.run_id==run_id)) is not None
        async with sessions.begin() as db:
            await db.execute(text('UPDATE agent.approvals SET consumed_at=clock_timestamp() WHERE run_id=:run'),{'run':run_id})
            audit = Approval(user_id=scope.user_id, run_id=run_id, source_conversation_id=scope.conversation_id,
                request_kind='operation', request_key='c'*64, target_id=uuid4(), request_payload={'synthetic': True},
                request_hash='d'*64)
            db.add(audit)
            await db.flush()
            audit_id = audit.id
        async with sessions() as db:
            with pytest.raises(ChatRunError, match='补充输入仍有'):
                await delete_conversation(db, scope.conversation_id, scope.user_id)
        async with sessions.begin() as db:
            await db.execute(update(Approval).where(Approval.id == audit_id).values(status='invalidated'))
            # Terminal internal plan/input tool records are common in an actual
            # successful HITL Run and must not indefinitely protect ordinary chat.
            for operation in ('write_todos', 'request_user_input', 'read_background_result'):
                await db.execute(text("""INSERT INTO agent.run_executions
                    (execution_id,attempt,run_id,kind,invocation_key,operation,run_generation,status,error_code,finished_at)
                    VALUES (:id,1,:run,'tool',:fingerprint,:operation,1,'denied','fixture_denied',clock_timestamp())"""),
                    {'id': uuid4(), 'run': run_id, 'fingerprint': uuid4().hex * 2, 'operation': operation})
        async with sessions() as db:
            await delete_conversation(db, scope.conversation_id, scope.user_id)
            assert await db.get(Message, refs['user_message_id']) is None
            assert await db.scalar(select(Approval.id).where(Approval.run_id==run_id)) == audit_id
    finally:
        await sessions.kw['bind'].dispose()


@pytest.mark.asyncio
async def test_cleanup_excludes_checkpoint_inspection(cleanup_case, monkeypatch):
    from app.harness.workers import harness_cleanup
    from app.harness.services import harness_events
    sessions, refs, conninfo, events, scheduler = cleanup_case
    scope = RunScope(refs['user_id'], refs['conversation_id'])
    try:
        run_id = await finish(scheduler, scope)
        async with open_harness_checkpointer(conninfo) as saver:
            config = await put_checkpoint(saver, run_id)
            monkeypatch.setattr(harness_cleanup, 'HISTORY_AGE', timedelta(0))
            monkeypatch.setattr(harness_events, 'HISTORY_AGE', timedelta(0))
            async with sessions.begin() as db:
                row = await db.get(AgentRun, run_id)
                row.memory_maintenance_status = 'skipped'
                row.memory_maintenance_attempt = 1
            entering, release = asyncio.Event(), asyncio.Event()
            original = saver.adelete_thread
            async def gated_delete(thread_id):
                entering.set()
                await release.wait()
                await original(thread_id)
            monkeypatch.setattr(saver, 'adelete_thread', gated_delete)
            cleaning = asyncio.create_task(cleanup_terminal_history(sessions, saver, events.preview))
            await asyncio.wait_for(entering.wait(), 3)
            inspection = asyncio.create_task(events.inspection(scope, run_id))
            try:
                await asyncio.sleep(.05)
                assert not inspection.done()
            finally:
                release.set()
                await asyncio.wait_for(cleaning, 3)
            snapshot = await asyncio.wait_for(inspection, 3)
            assert not snapshot['history_available'] and not snapshot['planning_available']
            assert await saver.aget_tuple(config) is None
    finally:
        await sessions.kw['bind'].dispose()
