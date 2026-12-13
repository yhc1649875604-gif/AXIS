"""P2.03 reliable background identity and consumption on PostgreSQL."""

import asyncio
from dataclasses import replace

import pytest
from sqlalchemy import select
from test_agent_runs_migration import ledger_sessions, pg16, run_sessions, start_ledger_run

from app.harness.models.run_execution import RunExecution
from app.core.exceptions import ChatRunError
from app.harness.services.run_execution_service import ExecutionOutcome, ExecutionRequest, RunExecutionService


@pytest.mark.asyncio
async def test_background_acceptance_latest_attempt_and_consumption(ledger_sessions):
    sessions, refs = ledger_sessions
    try:
        scope, run = await start_ledger_run(sessions, refs)
        ledger = RunExecutionService(sessions)
        request = ExecutionRequest(scope, run.id, run.generation, 'tool', 'ai-message', 'synthetic_read', 'original-call')
        metadata = {'message_id': request.message_id, 'tool_call_id': request.tool_call_id,
                    'arguments': {'conversation_id': scope.conversation_id}, 'configuration_fingerprint': 'a' * 64}
        accepted = await asyncio.gather(*(ledger.accept_background(request, metadata) for _ in range(4)))
        assert len(set(accepted)) == 1
        task = accepted[0]
        with pytest.raises(ChatRunError):
            await ledger.accept_background(request, {**metadata, 'arguments': {'conversation_id': 999}})
        with pytest.raises(ChatRunError):
            await ledger.reserve(request)
        worker_request = replace(request, background=True)
        first = (await ledger.reserve(worker_request)).row
        assert first.execution_id == task and first.attempt == 1 and first.status == 'running'
        await ledger.settle(worker_request, first, ExecutionOutcome('not_started', code='safe_retry'))
        restarted = RunExecutionService(sessions)
        assert await restarted.background_results(scope, run.id, run.generation, []) == ({}, [str(task)])
        with pytest.raises(ChatRunError):
            await restarted.background_results(scope, run.id, run.generation, [str(task)])
        contenders = await asyncio.gather(*(restarted.reserve(worker_request, retry_after=1) for _ in range(3)))
        assert sum(item.granted for item in contenders) == 1
        retry = contenders[0].row
        assert retry.execution_id == task and retry.attempt == 2
        assert retry.background_request is None
        assert await restarted.background_results(scope, run.id, run.generation, []) == ({}, [str(task)])
        await restarted.settle(worker_request, retry, ExecutionOutcome('succeeded', result={'value': 42}))
        expected = {str(task): {'status': 'succeeded', 'attempt': 2, 'result': {'value': 42}, 'error': None}}
        assert await restarted.background_results(scope, run.id, run.generation, []) == (expected, [])
        # Read alone must never acknowledge consumption. Only the Graph's durable
        # marker may do so during the following safe node, also after restart.
        assert await RunExecutionService(sessions).background_results(scope, run.id, run.generation, []) == (expected, [])
        assert await restarted.background_results(scope, run.id, run.generation, [str(task)]) == ({}, [])
        async with sessions.begin() as db:
            stamp = (await db.get(RunExecution, (task, 1))).background_consumed_at
            assert stamp is not None
        assert await restarted.background_results(scope, run.id, run.generation, [str(task)]) == ({}, [])
        with pytest.raises(ChatRunError):
            await restarted.background_results(scope, run.id, run.generation, [])
        assert not (await restarted.reserve(worker_request, retry_after=2)).granted
        async with sessions.begin() as db:
            rows = (await db.scalars(select(RunExecution).where(RunExecution.execution_id == task))).all()
            assert len(rows) == 2
            assert (await db.get(RunExecution, (task, 1))).background_consumed_at == stamp
    finally:
        await sessions.kw['bind'].dispose()


from test_harness_approvals import approval_case
from test_agent_runs_migration import event_sessions


@pytest.mark.asyncio
async def test_background_graph_wait_worker_restart_and_checkpoint_ack(approval_case, monkeypatch):
    from datetime import timedelta
    from types import SimpleNamespace

    from langchain_core.messages import AIMessage, ToolMessage
    from sqlalchemy import func, update
    from app.core.agent_run_state import AgentRunStatus as Status
    from app.core.chat_context_policy import MemoryPolicy
    from app.harness.models.agent_run import AgentRun
    from app.harness.runtime import harness_graph
    from app.harness.repositories.harness_checkpointer import open_harness_checkpointer
    from app.tools.runtime.agent_tools import ToolExecutor, conversation_tool
    from app.conversation.services.chat_context_service import ChatContextService
    from app.llm.services.model_registry import ModelEntry, ModelRegistry
    from app.tools.services.tool_registry import ToolRegistry
    from app.harness.workers.harness_worker import HarnessWorker
    from test_harness_controls import Election, TextMedia

    approvals, scope, run = approval_case
    scheduling = approvals.scheduling
    scheduling.approvals = approvals
    model = ModelRegistry([ModelEntry('qwen', 'synthetic', object(), provider='dashscope', supports_tools=True)])
    history = ChatContextService(scheduling.run_service, summaries=False, get_summary_model=None,
        get_budget=model.get_budget, policy=MemoryPolicy(), scheduled=True)
    ledger = RunExecutionService(approvals.sessions, events=approvals.events)
    ledger.start_guard = scheduling.ensure_operation_allowed
    entry = conversation_tool(approvals.sessions, background_enabled=True)
    actual = []

    async def read(scope, query):
        actual.append(query.conversation_id)
        return await entry.execute(scope, query)

    tools = ToolExecutor(ToolRegistry([replace(entry, execute=read)]), approvals.sessions, approvals=approvals)
    calls = []
    task = None

    async def response(*args, **kwargs):
        nonlocal task
        calls.append(args[6])
        if len(calls) == 1:
            return AIMessage(id='background-submit', content='', tool_calls=[{'id': 'original', 'name': 'get_conversation_status',
                'args': {'conversation_id': scope.conversation_id, 'background': True}}])
        if len(calls) == 2:
            import json
            task = json.loads(next(m.content for m in args[6] if isinstance(m, ToolMessage)))['task_id']
            return AIMessage(id='background-read', content='', tool_calls=[{'id': 'read', 'name': 'read_background_result', 'args': {'task_id': task}}])
        return AIMessage(id='background-final', content='Confirmed actual conversation state.', response_metadata={'finish_reason': 'stop'})

    monkeypatch.setattr(harness_graph, 'invoke_harness_model', response)
    config = {'configurable': {'thread_id': str(run.id)}}

    def worker(saver):
        graph = harness_graph.HarnessGraph(saver, models=model, ledger=ledger, tools=tools, history=history,
            media=TextMedia(), requests=scheduling)
        return HarnessWorker(SimpleNamespace(runs=scheduling.run_service, requests=scheduling, events=approvals.events), graph, Election())

    conninfo = approvals.events.conninfo
    async with open_harness_checkpointer(conninfo) as saver:
        await worker(saver).execute(scope, run, False)
    assert len(calls) == 2 and not actual
    async with approvals.sessions.begin() as db:
        assert (await db.get(AgentRun, run.id)).status == Status.WAITING
    candidates = await ledger.background_candidates()
    assert len(candidates) == 1 and str(candidates[0][0].execution_id) == task
    async with open_harness_checkpointer(conninfo) as saver:
        await worker(saver).execute_background(*candidates[0])
    assert actual == [scope.conversation_id]
    resumed = await approvals.resume(scope, run.id, timedelta(seconds=30))
    assert resumed.generation == run.generation + 1
    original_results = ledger.background_results

    class AfterCheckpoint(RuntimeError):
        pass

    async def crash(scope, run_id, generation, consumed):
        if consumed:
            raise AfterCheckpoint
        return await original_results(scope, run_id, generation, consumed)

    monkeypatch.setattr(ledger, 'background_results', crash)
    async with open_harness_checkpointer(conninfo) as saver:
        with pytest.raises(AfterCheckpoint):
            await worker(saver).execute(scope, resumed, True)
        stored = await worker(saver).graph.graph.aget_state(config)
        markers = [m for m in stored.values['messages'] if isinstance(m, ToolMessage) and 'background_result' in m.additional_kwargs]
        assert len(markers) == 1 and markers[0].tool_call_id == 'original'
    async with approvals.sessions.begin() as db:
        await db.execute(update(AgentRun).where(AgentRun.id == run.id).values(lease_expires_at=func.clock_timestamp() - timedelta(seconds=1)))
        first = await db.scalar(select(RunExecution).where(RunExecution.run_id == run.id, RunExecution.background_request.is_not(None)))
        assert first.background_consumed_at is None
        expired = await db.get(AgentRun, run.id)
    monkeypatch.setattr(ledger, 'background_results', original_results)
    async with open_harness_checkpointer(conninfo) as saver:
        restarted = worker(saver)
        claimed = await restarted.resume_claim(scope, expired)
        await restarted.execute(scope, claimed, True)
        stored = await restarted.graph.graph.aget_state(config)
    messages = [m for m in stored.values['messages'] if isinstance(m, ToolMessage)]
    assert [m.tool_call_id for m in messages] == ['original', 'read']
    assert actual == [scope.conversation_id]
    async with approvals.sessions.begin() as db:
        assert (await db.get(AgentRun, run.id)).status == Status.COMPLETED
        assert (await db.get(RunExecution, (first.execution_id, 1))).background_consumed_at is not None


@pytest.mark.asyncio
async def test_background_independent_capacity_cancel_and_long_policy(approval_case):
    from app.harness.models.agent_run import AgentRun
    from app.core.agent_run_state import AgentRunStatus as Status
    from app.tools.runtime.agent_tools import ToolExecutor, conversation_tool
    from app.harness.services.run_execution_service import ExecutionLimits
    from app.tools.services.tool_registry import READ_CONVERSATION, ToolAccess, ToolRegistry
    from uuid import uuid4

    approvals, scope, run = approval_case
    scheduling = approvals.scheduling
    scheduling.approvals = approvals
    ledger = RunExecutionService(approvals.sessions, ExecutionLimits(tool_slots=1, tool_seconds=0.001), events=approvals.events)
    ledger.start_guard = scheduling.ensure_operation_allowed
    entry = conversation_tool(approvals.sessions, background_enabled=True)
    started, finish = asyncio.Event(), asyncio.Event()

    async def slow_read(scope, query):
        started.set()
        await finish.wait()
        return await entry.execute(scope, query)

    tools = ToolExecutor(ToolRegistry([replace(entry, execute=slow_read)]), approvals.sessions, approvals=approvals)
    access = ToolAccess(scope, frozenset({READ_CONVERSATION}), '')
    arguments = {'conversation_id': scope.conversation_id, 'background': True}
    kwargs = dict(run_id=run.id, generation=run.generation, message_id='accept', call_id='call',
        name=entry.tool.name, arguments=arguments)
    accepted = await tools.run_harness(ledger, access, **kwargs)
    assert accepted['status'] == 'accepted'
    assert await approvals.park(scope, run.id, run.generation, background=True)
    async with approvals.sessions.begin() as db:
        current = await db.get(AgentRun, run.id)
        assert current.status == Status.WAITING and current.lease_expires_at is None
    job = asyncio.create_task(tools.run_harness(ledger, access, **kwargs, worker_background=True))
    try:
        await asyncio.wait_for(started.wait(), 2)
        await asyncio.sleep(.025)  # Longer than the ordinary tool limit, shorter than trusted policy.
        async with approvals.sessions.begin() as db:
            assert await ledger._capacity(db, run.id, 'tool', 0) == 'waiting'
            first = await db.scalar(select(RunExecution).where(RunExecution.background_request.is_not(None)))
            assert first.status == 'running'
        await scheduling.register_control(scope, run.id, uuid4(), 'cancel')
        assert not await scheduling.apply_stop(scope, run.id, run.generation)
        async with approvals.sessions.begin() as db:
            assert (await db.get(AgentRun, run.id)).status == Status.WAITING
            assert await ledger._capacity(db, run.id, 'tool', 0) == 'waiting'
    finally:
        finish.set()
        value = await job
    assert value['conversation_id'] == scope.conversation_id
    assert await scheduling.apply_stop(scope, run.id, run.generation)
    async with approvals.sessions.begin() as db:
        assert (await db.get(AgentRun, run.id)).status == Status.CANCELLED
        assert await ledger._capacity(db, run.id, 'tool', 0) == 'running'
    assert await ledger.background_candidates() == []


@pytest.mark.asyncio
async def test_background_unknown_and_oversize_result_protection(ledger_sessions):
    sessions, refs = ledger_sessions
    try:
        scope, run = await start_ledger_run(sessions, refs)
        from app.harness.services.run_execution_service import ExecutionLimits
        ledger = RunExecutionService(sessions, ExecutionLimits(tool_slots=1))
        request = ExecutionRequest(scope, run.id, run.generation, 'tool', 'sample', 'synthetic_read', 'large')
        def metadata(request):
            return {'message_id': request.message_id, 'tool_call_id': request.tool_call_id,
                    'arguments': {'value': 1}, 'configuration_fingerprint': 'c' * 64}
        oversized = await ledger.accept_background(request, metadata(request))
        worker = replace(request, background=True)
        row = (await ledger.reserve(worker)).row
        await ledger.settle(worker, row, ExecutionOutcome('succeeded', result={'value': 'x' * 10000}))
        results, pending = await ledger.background_results(scope, run.id, run.generation, [])
        assert not pending and results[str(oversized)] == {'status': 'failed', 'attempt': 1, 'result': None, 'error': 'background_result_unavailable'}
        await ledger.background_results(scope, run.id, run.generation, [str(oversized)])
        other = replace(request, tool_call_id='unknown')
        unknown = await ledger.accept_background(other, metadata(other))
        worker = replace(other, background=True)
        row = (await ledger.reserve(worker)).row
        await ledger.settle(worker, row, ExecutionOutcome('unknown', code='lost_result'))
        assert await ledger.background_results(scope, run.id, run.generation, [str(oversized)]) == ({}, [str(unknown)])
        with pytest.raises(ChatRunError):
            await ledger.background_results(scope, run.id, run.generation, [str(oversized), str(unknown)])
        assert not (await ledger.reserve(worker, retry_after=1)).granted
        async with sessions.begin() as db:
            assert await ledger._capacity(db, run.id, 'tool', 0) == 'waiting'
            assert (await db.get(RunExecution, (oversized, 1))).status == 'succeeded'
    finally:
        await sessions.kw['bind'].dispose()


from test_harness_controls import control_case, start


@pytest.mark.asyncio
async def test_ended_checkpoint_only_finalizes_business(control_case):
    from datetime import timedelta
    from sqlalchemy import func, update
    from app.harness.models.agent_run import AgentRun
    from app.core.agent_run_state import AgentRunStatus as Status
    from app.harness.repositories.harness_checkpointer import open_harness_checkpointer

    requests, scope, conninfo, model_calls, make_worker, _ = control_case
    run = await start(requests, scope)
    async with open_harness_checkpointer(conninfo) as saver:
        worker = make_worker(saver)
        state = await worker.graph.drive(scope, run.id, run.generation)
        assert state['outcome']['status'] == 'completed'
    assert len(model_calls) == 1
    async with requests.sessions.begin() as db:
        assert (await db.get(AgentRun, run.id)).status == Status.RUNNING
        await db.execute(update(AgentRun).where(AgentRun.id == run.id).values(lease_expires_at=func.clock_timestamp() - timedelta(seconds=1)))
        expired = await db.get(AgentRun, run.id)
    async with open_harness_checkpointer(conninfo) as saver:
        worker = make_worker(saver)
        claimed = await worker.resume_claim(scope, expired)
        await worker.execute(scope, claimed, True)
        await worker.execute(scope, claimed, True)  # terminal cannot initiate another reply
    assert len(model_calls) == 1
    async with requests.sessions.begin() as db:
        current = await db.get(AgentRun, run.id)
        assert current.status == Status.COMPLETED and current.result_completeness == 'complete'


@pytest.mark.asyncio
async def test_background_actual_output_limit_and_uncommitted_result_recovery(approval_case, monkeypatch):
    from types import SimpleNamespace
    from sqlalchemy.exc import SQLAlchemyError
    from app.tools.runtime.agent_tools import ToolExecutor, conversation_tool
    from app.harness.services.run_execution_service import ExecutionLimits
    from app.tools.services.tool_registry import READ_CONVERSATION, ToolAccess, ToolRegistry
    from app.harness.workers.harness_worker import HarnessWorker
    from test_harness_controls import Election

    approvals, scope, run = approval_case
    scheduling = approvals.scheduling
    scheduling.approvals = approvals
    ledger = RunExecutionService(approvals.sessions, ExecutionLimits(tool_slots=1), events=approvals.events)
    ledger.start_guard = scheduling.ensure_operation_allowed
    entry = conversation_tool(approvals.sessions, background_enabled=True)
    actual = []

    async def read(scope, query):
        actual.append(query.conversation_id)
        raw = await entry.execute(scope, query)
        return {**raw, 'model_id': 'x' * 10000} if len(actual) == 1 else raw

    tools = ToolExecutor(ToolRegistry([replace(entry, execute=read)]), approvals.sessions, approvals=approvals)
    access = ToolAccess(scope, frozenset({READ_CONVERSATION}), '')
    args = dict(run_id=run.id, generation=run.generation, message_id='fixture', call_id='large',
                name=entry.tool.name, arguments={'conversation_id': scope.conversation_id, 'background': True})
    first = await tools.run_harness(ledger, access, **args)
    assert (await tools.run_harness(ledger, access, **args, worker_background=True))['error'] == 'invalid_result'
    results, pending = await ledger.background_results(scope, run.id, run.generation, [])
    assert not pending and results[first['task_id']]['result'] is None
    assert results[first['task_id']]['status'] == 'failed'
    await ledger.background_results(scope, run.id, run.generation, [first['task_id']])
    args['call_id'] = 'write-failure'
    second = await tools.run_harness(ledger, access, **args)
    assert await approvals.park(scope, run.id, run.generation, background=True)
    original = ledger.settle

    async def lost_commit(*args, **kwargs):
        raise SQLAlchemyError('synthetic result commit failure')

    monkeypatch.setattr(ledger, 'settle', lost_commit)
    with pytest.raises(SQLAlchemyError):
        await tools.run_harness(ledger, access, **args, worker_background=True)
    assert len(actual) == 2
    monkeypatch.setattr(ledger, 'settle', original)
    worker = HarnessWorker(SimpleNamespace(runs=scheduling.run_service, requests=scheduling, events=approvals.events),
                           SimpleNamespace(ledger=ledger, tools=tools, checkpointer=object()), Election())
    stopping = asyncio.Event()
    task = asyncio.create_task(worker.run(stopping))
    try:
        for _ in range(30):
            async with approvals.sessions.begin() as db:
                current = await db.scalar(select(RunExecution).where(RunExecution.execution_id == __import__('uuid').UUID(second['task_id'])))
                if current.status == 'unknown':
                    assert await ledger._capacity(db, run.id, 'tool', 0) == 'waiting'
                    break
            await asyncio.sleep(.05)
        else:
            pytest.fail('unowned execution did not enter unknown')
    finally:
        stopping.set()
        await asyncio.wait_for(task, 3)
    assert len(actual) == 2 and await ledger.background_candidates() == []
