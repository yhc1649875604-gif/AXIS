import pytest
from sqlalchemy import select
from test_agent_runs_migration import chat_request, ledger_sessions as ledger_sessions, pg16 as pg16, run_sessions as run_sessions

from app.conversation.schemas.user_memory import UserMemoryEdit
from app.conversation.services.user_memory_service import edit_user_memory, read_user_memory, require_memory_generation
from app.core.exceptions import ChatRunError
from app.harness.models.agent_run import AgentRun
from app.harness.models.run_request import RunRequest
from app.harness.repositories.agent_run_repository import RunScope
from app.harness.services.agent_run_service import AgentRunService
from app.harness.services.harness_scheduling import HarnessScheduling


@pytest.mark.asyncio
async def test_reception_generation_and_manual_clear(ledger_sessions):
    sessions, refs = ledger_sessions
    scope = RunScope(refs["user_id"], refs["conversation_id"])
    scheduling = HarnessScheduling(AgentRunService(sessions), validate=lambda *_: None)
    try:
        async with sessions() as db:
            before = await read_user_memory(db, scope.user_id)
        assert before.generation == 0 and before.updated_at is None
        first_request = chat_request("first")
        first = await scheduling.submit(scope, first_request, kind="start")
        queued_request = chat_request("later")
        queued = await scheduling.submit(scope, queued_request, kind="queue")
        async with sessions() as db:
            edited = await edit_user_memory(db, scope.user_id, UserMemoryEdit(
                key_points="偏好", content="用户偏好技术说明", expected_generation=before.generation,
                expected_updated_at=before.updated_at))
        assert edited.generation == 1
        async with sessions.begin() as db:
            run = await db.get(AgentRun, first.run_id)
            request = await db.scalar(select(RunRequest).where(RunRequest.client_request_id == queued.client_request_id))
            assert run.memory_generation == request.memory_generation == 0
            assert run.user_message_id < request.message_id
            with pytest.raises(ChatRunError) as caught:
                await require_memory_generation(db, scope.user_id, run.memory_generation)
            assert caught.value.code == "memory_generation_changed"
        assert (await scheduling.submit(scope, first_request, kind="start")).run_id == first.run_id
        async with sessions() as db:
            with pytest.raises(ChatRunError, match="重新读取"):
                await edit_user_memory(db, scope.user_id, UserMemoryEdit(
                    key_points="", content="", expected_generation=0, expected_updated_at=None))
            cleared = await edit_user_memory(db, scope.user_id, UserMemoryEdit(
                key_points="", content="", expected_generation=edited.generation,
                expected_updated_at=edited.updated_at))
        assert cleared.generation == 2 and cleared.content == ""
        async with sessions() as db:
            assert (await read_user_memory(db, scope.user_id)) == cleared
    finally:
        await sessions.kw["bind"].dispose()


@pytest.mark.asyncio
async def test_maintenance_orders_sources_and_discards_clear_race(ledger_sessions, monkeypatch):
    from datetime import timedelta
    from app.conversation.models.conversation import Conversation
    from app.conversation.models.user_memory import UserMemory
    from app.conversation.schemas.user_memory import MemoryMaintenanceResult
    from app.conversation.services.memory_maintenance import MemoryMaintenance
    from app.core.agent_run_state import RunProtocol

    sessions, refs = ledger_sessions
    runs = AgentRunService(sessions)
    scheduling = HarnessScheduling(runs, validate=lambda *_: None)
    scope = RunScope(refs["user_id"], refs["conversation_id"])
    maintenance = MemoryMaintenance(sessions, None, "qwen")
    try:
        async with sessions.begin() as db:
            other = Conversation(user_id=scope.user_id, title="第二会话", model_id="qwen")
            db.add(other)
            await db.flush()
            second_scope = RunScope(scope.user_id, other.id)

        async def accept(target, text):
            accepted = await scheduling.submit(target, chat_request(text), kind="start")
            return await runs.claim(target, accepted.run_id, timedelta(seconds=60), protocol=RunProtocol.HARNESS)

        async def settle(target, run):
            await runs.complete(target, run.id, run.generation, [{"type": "text", "text": "正式回复"}],
                                protocol=RunProtocol.HARNESS, result_completeness="complete")

        old = await accept(scope, "旧偏好")
        newer = await accept(second_scope, "最新纠正")
        assert old.user_message_id < newer.user_message_id
        await settle(second_scope, newer)
        await settle(scope, old)
        async with sessions.begin() as db:
            assert (await db.get(AgentRun, newer.id)).memory_maintenance_status == "pending"
        seen = []

        async def generate(snapshot):
            seen.append(snapshot.sources)
            assert sessions.kw["bind"].pool.checkedout() == 0
            return MemoryMaintenanceResult(changed=True, key_points="最新纠正", content="用户最新纠正")

        monkeypatch.setattr(maintenance, "generate", generate)
        assert await maintenance.run_once()
        assert await maintenance.run_once()
        assert len(seen) == 1 and seen[0][0][0] == newer.user_message_id
        async with sessions.begin() as db:
            doc = await db.get(UserMemory, scope.user_id)
            assert doc.source_watermark == newer.user_message_id
            assert (await db.get(AgentRun, old.id)).memory_maintenance_status == "skipped"
        unchanged = await accept(scope, "一次性信息")
        await settle(scope, unchanged)

        async def no_change(snapshot):
            return MemoryMaintenanceResult(changed=False, key_points="忽略", content="不写入")

        monkeypatch.setattr(maintenance, "generate", no_change)
        assert await maintenance.run_once()
        async with sessions.begin() as db:
            doc = await db.get(UserMemory, scope.user_id)
            assert (doc.key_points, doc.content) == ("最新纠正", "用户最新纠正")
            assert doc.source_watermark == unchanged.user_message_id
            assert (await db.get(AgentRun, unchanged.id)).memory_maintenance_status == "succeeded"
        third = await accept(scope, "迟到候选")
        await settle(scope, third)

        async def clear_during_generation(snapshot):
            async with sessions() as db:
                await edit_user_memory(db, scope.user_id, UserMemoryEdit(key_points="", content="",
                    expected_generation=0, expected_updated_at=snapshot.updated_at))
            return MemoryMaintenanceResult(changed=True, key_points="迟到", content="禁止恢复")

        monkeypatch.setattr(maintenance, "generate", clear_during_generation)
        assert await maintenance.run_once()
        async with sessions.begin() as db:
            doc = await db.get(UserMemory, scope.user_id)
            assert (doc.generation, doc.key_points, doc.content) == (1, "", "")
            row = await db.get(AgentRun, third.id)
            assert row.status == "completed" and row.memory_maintenance_status == "skipped"
        assert not await maintenance.run_once()
    finally:
        await sessions.kw["bind"].dispose()


@pytest.mark.asyncio
async def test_memory_read_replay_rejects_invalidated_generation(ledger_sessions):
    from datetime import timedelta
    from app.core.agent_run_state import RunProtocol
    from app.conversation.runtime.memory_tool import MEMORY_READ, READ_MEMORY, memory_tool
    from app.harness.services.run_execution_service import RunExecutionService
    from app.tools.runtime.agent_tools import ToolExecutor
    from app.tools.services.tool_registry import ToolAccess, ToolRegistry

    sessions, refs = ledger_sessions
    scope = RunScope(refs['user_id'], refs['conversation_id'])
    runs = AgentRunService(sessions)
    scheduling = HarnessScheduling(runs, validate=lambda *_: None)
    ledger = RunExecutionService(sessions)
    executor = ToolExecutor(ToolRegistry([memory_tool(sessions)]), sessions)
    try:
        async with sessions() as db:
            edited = await edit_user_memory(db, scope.user_id, UserMemoryEdit(
                key_points='偏好', content='用户偏好说明', expected_generation=0, expected_updated_at=None))
        accepted = await scheduling.submit(scope, chat_request('请看记忆'), kind='start')
        run = await runs.claim(scope, accepted.run_id, timedelta(seconds=60), protocol=RunProtocol.HARNESS)
        access = ToolAccess(scope, frozenset({MEMORY_READ}), 'memory_read')
        params = dict(run_id=run.id, generation=run.generation, message_id='memory-fixture',
                      call_id='memory-fixture', name=READ_MEMORY, arguments={})
        assert (await executor.run_harness(ledger, access, **params))['content'] == edited.content
        async with sessions() as db:
            await edit_user_memory(db, scope.user_id, UserMemoryEdit(key_points='', content='',
                expected_generation=edited.generation, expected_updated_at=edited.updated_at))
        assert await executor.run_harness(ledger, access, **params) == {'error': 'memory_generation_changed'}
    finally:
        await sessions.kw['bind'].dispose()


@pytest.mark.asyncio
async def test_cancel_memory_eligibility_and_maintenance_lease_recovery(ledger_sessions):
    from datetime import timedelta
    from uuid import uuid4
    from sqlalchemy import func, update
    from app.core.agent_run_state import RunProtocol
    from app.conversation.services.memory_maintenance import MemoryMaintenance
    from app.harness.services.run_execution_service import ExecutionOutcome, ExecutionRequest, RunExecutionService

    sessions, refs = ledger_sessions
    scope = RunScope(refs['user_id'], refs['conversation_id'])
    runs = AgentRunService(sessions)
    scheduling = HarnessScheduling(runs, validate=lambda *_: None)
    ledger = RunExecutionService(sessions)
    maintenance = MemoryMaintenance(sessions, None, 'qwen')
    try:
        first = await scheduling.submit(scope, chat_request('尚未消费'), kind='start')
        stop = await scheduling.register_control(scope, first.run_id, uuid4(), 'cancel')
        assert stop.status == 'applied'
        assert (await runs.query(scope, run_id=first.run_id)).status == 'cancelled'
        async with sessions.begin() as db:
            assert (await db.get(AgentRun, first.run_id)).memory_maintenance_status is None
        second = await scheduling.submit(scope, chat_request('实际消费'), kind='start')
        run = await runs.claim(scope, second.run_id, timedelta(seconds=60), protocol=RunProtocol.HARNESS)
        request = ExecutionRequest(scope, run.id, run.generation, 'model', 'fixture-model', 'qwen', reserved_tokens=300)
        decision = await ledger.reserve(request)
        assert decision.granted
        await ledger.settle(request, decision.row, ExecutionOutcome('succeeded', result={'content': 'fixture'}, usage=(10, 5)))
        await scheduling.register_control(scope, run.id, uuid4(), 'cancel')
        assert await scheduling.apply_stop(scope, run.id, run.generation, parked=True)
        first_claim = await maintenance.claim()
        assert first_claim.run_id == run.id and first_claim.attempt == 1
        async with sessions.begin() as db:
            await db.execute(update(AgentRun).where(AgentRun.id == run.id).values(memory_maintenance_lease_until=func.clock_timestamp() - timedelta(seconds=1)))
        recovered = await maintenance.claim()
        assert recovered.run_id == run.id and recovered.attempt == 2
        await maintenance.finish(first_claim, 'failed')
        async with sessions.begin() as db:
            row = await db.get(AgentRun, run.id)
            assert row.status == 'cancelled' and row.memory_maintenance_status == 'running' and row.memory_maintenance_attempt == 2
        await maintenance.finish(recovered, 'skipped')
        assert await maintenance.claim() is None
    finally:
        await sessions.kw['bind'].dispose()


@pytest.mark.asyncio
async def test_full_memory_queue_rechecks_and_claims_deferred_run(ledger_sessions, monkeypatch):
    from datetime import timedelta
    from app.conversation.schemas.user_memory import MemoryMaintenanceResult
    from app.conversation.services import memory_maintenance
    from app.core.agent_run_state import RunProtocol
    from app.harness.repositories import agent_run_repository

    sessions, refs = ledger_sessions
    scope = RunScope(refs['user_id'], refs['conversation_id'])
    runs = AgentRunService(sessions)
    scheduling = HarnessScheduling(runs, validate=lambda *_: None)
    maintenance = memory_maintenance.MemoryMaintenance(sessions, None, 'qwen')
    monkeypatch.setattr(agent_run_repository, 'MAX_USER_MEMORY_JOBS', 1)
    monkeypatch.setattr(memory_maintenance, 'MAX_USER_MEMORY_JOBS', 1)
    try:
        async def finish(text):
            accepted = await scheduling.submit(scope, chat_request(text), kind='start')
            run = await runs.claim(scope, accepted.run_id, timedelta(seconds=60), protocol=RunProtocol.HARNESS)
            await runs.complete(scope, run.id, run.generation, [{'type': 'text', 'text': '完成'}],
                                protocol=RunProtocol.HARNESS, result_completeness='complete')
            return run

        first = await finish('合成表达一')
        deferred = await finish('合成表达二')
        async with sessions.begin() as db:
            row = await db.get(AgentRun, deferred.id)
            assert (row.status, row.memory_maintenance_status, row.memory_maintenance_attempt) == ('completed', 'skipped', 0)
        seen = []

        async def generate(snapshot):
            seen.append(snapshot.claim.run_id)
            return MemoryMaintenanceResult(changed=False, key_points='', content='')

        monkeypatch.setattr(maintenance, 'generate', generate)
        assert await maintenance.run_once()
        assert await maintenance.run_once()
        assert not await maintenance.run_once()
        assert seen == [first.id, deferred.id]
        async with sessions.begin() as db:
            row = await db.get(AgentRun, deferred.id)
            assert (row.status, row.memory_maintenance_status, row.memory_maintenance_attempt) == ('completed', 'succeeded', 1)
    finally:
        await sessions.kw['bind'].dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize('change', ['edit', 'delete_source'])
async def test_maintenance_rejects_candidate_after_concurrent_source_change(ledger_sessions, monkeypatch, change):
    from datetime import timedelta
    from app.conversation.models.user_memory import UserMemory
    from app.conversation.schemas.user_memory import MemoryMaintenanceResult
    from app.conversation.services.conversation_service import delete_conversation
    from app.conversation.services.memory_maintenance import MemoryMaintenance
    from app.core.agent_run_state import RunProtocol

    sessions, refs = ledger_sessions
    scope = RunScope(refs['user_id'], refs['conversation_id'])
    service = AgentRunService(sessions)
    scheduling = HarnessScheduling(service, validate=lambda *_: None)
    worker = MemoryMaintenance(sessions, None, 'qwen')
    try:
        async with sessions() as db:
            await edit_user_memory(db, scope.user_id, UserMemoryEdit(
                key_points='先前有效事实', content='先前有效事实', expected_generation=0, expected_updated_at=None))
        accepted = await scheduling.submit(scope, chat_request('迟到候选来源'), kind='start')
        run = await service.claim(scope, accepted.run_id, timedelta(seconds=60), protocol=RunProtocol.HARNESS)
        await service.complete(scope, run.id, run.generation, [{'type': 'text', 'text': '完成'}],
                               protocol=RunProtocol.HARNESS, result_completeness='complete')

        async def candidate(snapshot):
            assert snapshot.sources[0][0] == run.user_message_id
            async with sessions() as db:
                if change == 'edit':
                    await edit_user_memory(db, scope.user_id, UserMemoryEdit(
                        key_points='用户更新', content='用户更新', expected_generation=1,
                        expected_updated_at=snapshot.updated_at))
                else:
                    await delete_conversation(db, scope.conversation_id, scope.user_id)
            return MemoryMaintenanceResult(changed=True, key_points='迟到候选', content='迟到候选')

        monkeypatch.setattr(worker, 'generate', candidate)
        assert await worker.run_once()
        async with sessions.begin() as db:
            memory = await db.get(UserMemory, scope.user_id)
            assert memory.content == ('用户更新' if change == 'edit' else '先前有效事实')
            assert memory.source_watermark is None
        assert not await worker.run_once()
    finally:
        await sessions.kw['bind'].dispose()
