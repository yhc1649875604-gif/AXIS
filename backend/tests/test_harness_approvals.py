"""Approval persistence and response ownership on a disposable PostgreSQL database."""
from datetime import timedelta
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import select
from test_agent_runs_migration import (
    SQL, chat_request, event_sessions, execute_harness_fixture_sql,
    ledger_sessions, pg16, run_sessions,
)

from app.core.agent_run_state import AgentRunStatus as Status, RunProtocol
from app.core.exceptions import ChatRunError
from app.harness.models.approval import Approval
from app.harness.repositories.agent_run_repository import RunScope
from app.harness.schemas.interaction import InteractionResponse
from app.harness.services.agent_run_service import AgentRunService
from app.harness.services.harness_approvals import HarnessApprovals
from app.harness.services.harness_events import HarnessEvents
from app.harness.services.harness_scheduling import HarnessScheduling


@pytest_asyncio.fixture
async def approval_case(pg16, event_sessions, request):
    sessions, refs, conninfo = event_sessions
    engine = sessions.kw['bind']
    runs = AgentRunService(sessions, HarnessEvents(sessions, conninfo))
    scheduling = HarnessScheduling(runs, validate=lambda *_: None)
    approvals = HarnessApprovals(scheduling)
    scope = RunScope(refs['user_id'], refs['conversation_id'])
    task = chat_request('synthetic task').model_copy(update={'planning_mode': getattr(request, 'param', 'auto')})
    accepted = await scheduling.submit(scope, task, kind='start')
    run = await runs.claim(scope, accepted.run_id, timedelta(seconds=60), protocol=RunProtocol.HARNESS)
    try:
        yield approvals, scope, run
    finally:
        await engine.dispose()


def answer(row, decision, **kwargs):
    return InteractionResponse(response_id=uuid4(), request_hash=row.request_hash,
                               decision=decision, **kwargs)


def approval_receipts(snapshot):
    assert "consumed_interactions" not in snapshot.values
    assert "project_default" not in snapshot.values
    return [message.additional_kwargs["consumed_approval_id"] for message in snapshot.values["messages"]
            if "consumed_approval_id" in message.additional_kwargs]


@pytest.mark.asyncio
async def test_out_of_order_duplicate_and_resume(approval_case):
    service, scope, run = approval_case
    first = await service.request(scope, run.id, run.generation, kind='input', anchor='question-a', payload={'question': 'A?'})
    second = await service.request(scope, run.id, run.generation, kind='input', anchor='question-b', payload={'question': 'B?'})
    assert (await service.request(scope, run.id, run.generation, kind='input', anchor='question-a', payload={'question': 'A?'})).id == first.id
    with pytest.raises(ChatRunError):
        await service.request(scope, run.id, run.generation, kind='input', anchor='question-a', payload={'question': 'changed?'})
    assert await service.park(scope, run.id, run.generation)
    from sqlalchemy import func, update

    async with service.sessions.begin() as db:
        await db.execute(update(Approval).where(Approval.run_id == run.id).values(
            created_at=func.clock_timestamp() - timedelta(days=2)))
    data = answer(second, 'provide_input', text='B synthetic answer')
    result = await service.respond(scope, run.id, second.id, data)
    assert await service.respond(scope, run.id, second.id, data) == result
    assert await service.resume(scope, run.id, timedelta(seconds=60)) is None
    await service.respond(scope, run.id, first.id, answer(first, 'provide_input', text='A synthetic answer'))
    resumed = await service.resume(scope, run.id, timedelta(seconds=60))
    assert resumed.generation == run.generation + 1 and resumed.status == Status.RUNNING
    message = await service.input_message(scope, run.id, resumed.generation, first.id)
    assert message.role == 'user' and message.content_blocks[0]['text'] == 'A synthetic answer'
    await service.acknowledge(scope, run.id, resumed.generation, [first.id, second.id])
    async with service.sessions.begin() as db:
        rows = (await db.scalars(select(Approval).order_by(Approval.id))).all()
        timestamps = [row.consumed_at for row in rows]
    await service.acknowledge(scope, run.id, resumed.generation, [first.id, second.id])
    async with service.sessions.begin() as db:
        rows = (await db.scalars(select(Approval).order_by(Approval.id))).all()
        assert [row.consumed_at for row in rows] == timestamps
        assert not await db.scalar(select(service.ready(run.id)))


@pytest.mark.asyncio
@pytest.mark.parametrize("approval_case", ["required"], indirect=True)
async def test_graph_interrupt_recovery_and_consumed_history(approval_case, monkeypatch):
    from types import SimpleNamespace
    from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
    from app.core.chat_context_policy import MemoryPolicy
    from app.harness.models.agent_run import AgentRun
    from sqlalchemy import func, update, text as sql_text
    from app.harness.runtime import harness_graph
    from app.harness.repositories.harness_checkpointer import open_harness_checkpointer
    from app.conversation.repositories.message_repository import list_harness_messages
    from app.conversation.services.chat_context_service import ChatContextService
    from app.llm.services.model_registry import ModelEntry, ModelRegistry
    from app.harness.services.run_execution_service import RunExecutionService
    from app.harness.workers.harness_worker import HarnessWorker
    from test_harness_controls import Election, TextMedia

    service, scope, run = approval_case
    scheduling = service.scheduling
    scheduling.approvals = service
    model = ModelRegistry([ModelEntry('qwen', 'synthetic', object(), provider='dashscope', supports_tools=True)])
    history = ChatContextService(scheduling.run_service, summaries=False, get_summary_model=None,
                                 get_budget=model.get_budget, policy=MemoryPolicy(), scheduled=True)
    ledger = RunExecutionService(service.sessions, events=service.events)
    ledger.start_guard = scheduling.ensure_operation_allowed
    calls = []
    approved_todo = None

    async def fake_model(*args, **kwargs):
        calls.append(args[6])
        assert '规划模式：required' in str(args[6][0].content)
        if len(calls) == 1:
            return AIMessage(id='first', content='', tool_calls=[
                {'id': 'todo-1', 'name': 'write_todos', 'args': {'todos': [{'content': 'Generate synthetic text'}], 'reason': 'first plan'}},
                {'id': 'input-1', 'name': 'request_user_input', 'args': {'question': 'Which format?'}},
                {'id': 'input-2', 'name': 'request_user_input', 'args': {'question': 'Which length?'}},
                {'id': 'blocked', 'name': 'get_conversation_status', 'args': {'conversation_id': scope.conversation_id}},
            ])
        if len(calls) == 2:
            return AIMessage(id='progress', content='', tool_calls=[{'name': 'write_todos', 'id': 'progress-call',
                'args': {'todos': [{**approved_todo, 'status': 'completed'}], 'reason': 'synthetic task completed'}}])
        if len(calls) == 3:
            return AIMessage(id='change', content='', tool_calls=[{'name': 'write_todos', 'id': 'change-call',
                'args': {'todos': [{**approved_todo, 'status': 'completed'}, {'content': 'UNAPPROVED_EXTRA'}], 'reason': 'propose additional scope'}}])
        return AIMessage(id='final', content='Synthetic reply', response_metadata={'finish_reason': 'stop'})

    async def no_tool(*args, **kwargs):
        pytest.fail('Old tool call dispatched before approval')

    monkeypatch.setattr(harness_graph, 'invoke_harness_model', fake_model)
    tools = SimpleNamespace(registry=SimpleNamespace(discover=lambda *a, **kw: []), run_harness=no_tool)
    config = {'configurable': {'thread_id': str(run.id)}}

    def worker(saver):
        graph = harness_graph.HarnessGraph(saver, models=model, ledger=ledger, tools=tools,
                                           history=history, media=TextMedia(), requests=scheduling)
        return HarnessWorker(SimpleNamespace(runs=scheduling.run_service, requests=scheduling, events=service.events), graph, Election())

    async with open_harness_checkpointer(service.events.conninfo) as saver:
        execution = worker(saver)
        await execution.execute(scope, run, False)
        snapshot = await execution.graph.graph.aget_state(config)
        assert snapshot.values['planning_mode'] == 'required'
        assert snapshot.values['todos'] == [] and not snapshot.values['planning_completed']
        assert any(part.value['kind'] == 'approval' for task in snapshot.tasks for part in task.interrupts)
    async with service.sessions.begin() as db:
        original = await db.get(AgentRun, run.id)
        assert original.status == Status.WAITING
    rows = await service.list(scope, run.id)
    assert [row['kind'] for row in rows] == ['plan', 'input', 'input']
    approved_todo = rows[0]['payload']['candidate'][0]
    for row, text in [(rows[2], 'short'), (rows[1], 'plain text')]:
        data = InteractionResponse(response_id=uuid4(), request_hash=row['request_hash'], decision='provide_input', text=text)
        first = await service.respond(scope, run.id, row['id'], data)
        assert await service.respond(scope, run.id, row['id'], data) == first
    async with service.sessions.begin() as db:
        visible, _ = await list_harness_messages(db, scope.user_id, scope.conversation_id, None, 20)
        assert [m.content_blocks[0]['text'] for m in visible][-1:] == ['synthetic task']
        assert not any(m.content_blocks[0]['text'] in ('plain text', 'short') for m in visible)
    assert await service.resume(scope, run.id, timedelta(seconds=60)) is None
    await service.respond(scope, run.id, rows[0]['id'], InteractionResponse(response_id=uuid4(), request_hash=rows[0]['request_hash'], decision='approve'))
    resumed = await service.resume(scope, run.id, timedelta(seconds=60))
    # Inject a failure immediately after the safe node checkpoint has persisted
    # all responses, before their durable consumption acknowledgement.
    original_ack = service.acknowledge

    async def fail_before_ack(scope, run_id, generation, ids):
        if ids:
            raise RuntimeError('synthetic crash before interaction acknowledgement')
        return await original_ack(scope, run_id, generation, ids)

    monkeypatch.setattr(service, 'acknowledge', fail_before_ack)
    async with open_harness_checkpointer(service.events.conninfo) as saver:
        execution = worker(saver)
        with pytest.raises(RuntimeError, match='synthetic crash'):
            await execution.execute(scope, resumed, True)
        snapshot = await execution.graph.graph.aget_state(config)
        assert snapshot.values['planning_completed'] and len(snapshot.values['task_message_ids']) == 3
        assert not any(row['consumed'] for row in await service.list(scope, run.id))
    monkeypatch.setattr(service, 'acknowledge', original_ack)
    async with service.sessions.begin() as db:
        await db.execute(update(AgentRun).where(AgentRun.id == run.id).values(lease_expires_at=func.clock_timestamp() - timedelta(seconds=1)))
    async with open_harness_checkpointer(service.events.conninfo) as saver:
        execution = worker(saver)
        recovered = await execution.resume_claim(scope, resumed)
        assert recovered is not None
        await execution.execute(scope, recovered, True)
        snapshot = await execution.graph.graph.aget_state(config)
        assert snapshot.values['todos'] == [{**approved_todo, 'status': 'completed'}]
        assert len(approval_receipts(snapshot)) == 3
        assert len(calls) == 3
        assert (await service.list(scope, run.id))[-1]['status'] == 'pending'
    change = (await service.list(scope, run.id))[-1]
    await service.respond(scope, run.id, change['id'], InteractionResponse(response_id=uuid4(), request_hash=change['request_hash'], decision='replan', reason='Keep original scope'))
    resumed = await service.resume(scope, run.id, timedelta(seconds=60))
    async with open_harness_checkpointer(service.events.conninfo) as saver:
        execution = worker(saver)
        await execution.execute(scope, resumed, True)
        snapshot = await execution.graph.graph.aget_state(config)
        assert snapshot.values['planning_completed']
        assert snapshot.values['todos'] == [{**approved_todo, 'status': 'completed'}]
        assert snapshot.values['steer_cursor'] == 0
        assert len(snapshot.values['task_message_ids']) == 3
        assert len(set(approval_receipts(snapshot))) == 4
        assert len([m for m in snapshot.values['messages'] if isinstance(m, ToolMessage)]) == 6
        assert len([m for m in snapshot.values['messages'] if isinstance(m, HumanMessage)]) == 3
        assert snapshot.values['outcome']['status'] == 'completed'
    assert len(calls) == 4
    assert len(await service.list(scope, run.id)) == 4
    async with service.sessions.begin() as db:
        original = await db.get(AgentRun, run.id)
        assert original.status == Status.COMPLETED
        assert all(row['consumed'] for row in await service.list(scope, run.id))
        visible, _ = await list_harness_messages(db, scope.user_id, scope.conversation_id, None, 20)
        assert [m.content_blocks[0]['text'] for m in visible][-4:] == ['synthetic task', 'plain text', 'short', 'Synthetic reply']
        events = (await db.execute(sql_text("SELECT seq,event_type,data FROM agent.run_events WHERE root_run_id=:id ORDER BY seq"), {'id':run.id})).all()
        assert [row[0] for row in events] == list(range(1,len(events)+1))
        assert sum(row[1]=='todo.updated' for row in events) == 2
        assert sum(row[1]=='approval.consumed' for row in events) == 4


@pytest.mark.asyncio
async def test_cancel_and_steer_invalidate_late_interaction(approval_case):
    service, scope, run = approval_case
    scheduling = service.scheduling
    scheduling.approvals = service
    row = await service.request(scope, run.id, run.generation, kind='input', anchor='old', payload={'question': 'old question'})
    await service.park(scope, run.id, run.generation)
    await scheduling.steer(scope, run.id, chat_request('new task restriction'))
    with pytest.raises(ChatRunError) as denied:
        await service.respond(scope, run.id, row.id, answer(row, 'provide_input', text='late answer'))
    assert denied.value.code == 'interaction_invalidated'
    resumed = await service.resume(scope, run.id, timedelta(seconds=60))
    _, steers = await scheduling.safe_inputs(scope, run.id, resumed.generation, 0)
    assert len(steers) == 1
    await scheduling.safe_inputs(scope, run.id, resumed.generation, steers[0][0])
    assert (await service.list(scope, run.id))[0]['status'] == 'invalidated'
    final = await service.request(scope, run.id, resumed.generation, kind='input', anchor='new', payload={'question': 'new question'})
    await service.park(scope, run.id, resumed.generation)
    await scheduling.register_control(scope, run.id, uuid4(), 'cancel')
    assert await scheduling.apply_stop(scope, run.id, resumed.generation)
    with pytest.raises(ChatRunError) as late:
        await service.respond(scope, run.id, final.id, answer(final, 'provide_input', text='late after cancel'))
    assert late.value.code == 'interaction_invalidated'


@pytest.mark.asyncio
async def test_operation_approval_identity_and_rejection(approval_case):
    from dataclasses import replace
    from app.tools.runtime.agent_tools import ToolExecutor, conversation_tool
    from app.harness.services.run_execution_service import ExecutionRequest, RunExecutionService
    from app.tools.services.tool_registry import ToolRegistry, ToolAccess, READ_CONVERSATION
    from app.harness.models.run_execution import RunExecution

    service, scope, run = approval_case
    service.scheduling.approvals = service
    entry = conversation_tool(service.sessions)
    policy = entry.policy.model_copy(update={'requires_approval': True})
    counts = []

    async def actual(scope, query):
        counts.append(query.conversation_id)
        return await entry.execute(scope, query)

    executor = ToolExecutor(ToolRegistry([replace(entry, policy=policy, execute=actual)]), service.sessions, approvals=service)
    ledger = RunExecutionService(service.sessions, events=service.events)
    ledger.start_guard = service.scheduling.ensure_operation_allowed
    access = ToolAccess(scope, frozenset({READ_CONVERSATION}), '')
    name = 'get_conversation_status'
    args = {'conversation_id': scope.conversation_id}
    payload = await executor.approval_payload(access, name, args)

    async def request(anchor):
        execution = ExecutionRequest(scope, run.id, run.generation, 'tool', anchor[0], name, anchor[1])
        row = await service.request(scope, run.id, run.generation, kind='operation', anchor=anchor, payload=payload, target=execution.identity())
        return execution, row

    async def invoke(anchor):
        return await executor.run_harness(ledger, access, run_id=run.id, generation=run.generation,
                                          message_id=anchor[0], call_id=anchor[1], name=name, arguments=args)

    assert (await invoke(('unauthorized', 'attempt')))['error'] == 'approval_required'
    assert not counts
    identity, row = await request(('original', 'call'))
    await service.respond(scope, run.id, row.id, answer(row, 'approve'))
    with pytest.raises(ChatRunError):
        await service.authorize_operation(identity, {**payload, 'arguments': {'conversation_id': -1}})
    assert (await invoke(('original', 'call')))['conversation_id'] == scope.conversation_id
    assert (await invoke(('original', 'call')))['conversation_id'] == scope.conversation_id
    assert counts == [scope.conversation_id]
    async with service.sessions.begin() as db:
        executions = (await db.scalars(select(RunExecution).where(RunExecution.execution_id == identity.identity()))).all()
        assert len(executions) == 1 and executions[0].status == 'succeeded'
    old_identity, old_operation = await request(('old-approval', 'call'))
    await service.respond(scope, run.id, old_operation.id, answer(old_operation, 'approve'))
    question = await service.request(scope, run.id, run.generation, kind='input', anchor='new-limit', payload={'question': 'New limitation?'})
    await service.respond(scope, run.id, question.id, answer(question, 'provide_input', text='Do not use the previous query'))
    await service.acknowledge(scope, run.id, run.generation, [question.id])
    with pytest.raises(ChatRunError) as stale:
        await service.authorize_operation(old_identity, payload)
    assert stale.value.code == 'approval_required'
    assert (await invoke(('original', 'call')))['conversation_id'] == scope.conversation_id
    assert counts == [scope.conversation_id]
    identity, pending = await request(('rejected', 'call'))
    await service.respond(scope, run.id, pending.id, answer(pending, 'reject', reason='Do not query again'))
    with pytest.raises(ChatRunError) as denied:
        await request(('new-model-message', 'new-call'))
    assert denied.value.code == 'approval_denied'
    assert (await invoke(('new-model-message', 'new-call')))['error'] == 'approval_denied'
    assert counts == [scope.conversation_id]
    with pytest.raises(ChatRunError) as unconsumed:
        await service.reconsider(scope, run.id, pending.id, pending.request_hash)
    assert unconsumed.value.code == 'interaction_not_reconsiderable'
    await service.acknowledge(scope, run.id, run.generation, [pending.id])
    with pytest.raises(ChatRunError) as wrong_target:
        await service.reconsider(scope, run.id, pending.id, '0' * 64)
    assert wrong_target.value.code == 'interaction_identity_conflict'
    changed = await service.reconsider(scope, run.id, pending.id, pending.request_hash)
    assert changed['status'] == 'invalidated' and changed['decision'] == 'reject' and changed['consumed']
    assert await service.reconsider(scope, run.id, pending.id, pending.request_hash) == changed
    fresh_identity, fresh = await request(('explicitly-reconsidered', 'call'))
    assert fresh.status == 'pending' and fresh.id != pending.id
    with pytest.raises(ChatRunError) as no_reapproval:
        await service.authorize_operation(fresh_identity, payload, required=False)
    assert no_reapproval.value.code == 'approval_required'
    assert counts == [scope.conversation_id]
    await service.respond(scope, run.id, fresh.id, answer(fresh, 'approve'))
    assert (await invoke(('explicitly-reconsidered', 'call')))['conversation_id'] == scope.conversation_id
    assert counts == [scope.conversation_id, scope.conversation_id]


@pytest.mark.asyncio
async def test_amend_and_approve_preserves_plan_identity(approval_case):
    from app.harness.runtime.harness_planning import normalize_todos

    service, scope, run = approval_case
    draft = normalize_todos([{'content': 'draft A'}, {'content': 'draft B'}], [], 'synthetic initial proposal')
    row = await service.request(scope, run.id, run.generation, kind='plan', anchor='draft',
        payload={'previous': [], 'candidate': draft, 'ordered': True, 'reason': 'synthetic plan'})
    response = answer(row, 'amend_and_approve', todos=[{**draft[0], 'content': 'approved A'}, {'content': 'approved C'}])
    confirmed = await service.respond(scope, run.id, row.id, response)
    approved = confirmed['decision_payload']['todos']
    assert [item['content'] for item in approved] == ['approved A', 'approved C']
    assert approved[0]['id'] == draft[0]['id'] and approved[1]['id'] not in {item['id'] for item in draft}
    assert await service.plan_contract(scope, run.id, run.generation, [row.id], approved)
    with pytest.raises(ChatRunError):
        await service.plan_contract(scope, run.id, run.generation, [row.id], list(reversed(approved)))
    progress = [{**approved[0], 'status': 'completed'}, approved[1]]
    assert await service.plan_contract(scope, run.id, run.generation, [row.id], progress)


@pytest.mark.asyncio
async def test_input_secret_and_role_guard(approval_case, monkeypatch):
    from app.harness.runtime import harness_model_request
    from app.conversation.models.message import Message

    service, scope, run = approval_case
    monkeypatch.setattr(harness_model_request, 'known_model_secrets', lambda: ('SYNTHETIC_CREDENTIAL_SENTINEL',))
    row = await service.request(scope, run.id, run.generation, kind='input', anchor='question', payload={'question': 'format?'})
    with pytest.raises(ChatRunError) as secret:
        await service.respond(scope, run.id, row.id, answer(row, 'provide_input', text='SYNTHETIC_CREDENTIAL_SENTINEL'))
    assert secret.value.code == 'interaction_contains_secret'
    await service.respond(scope, run.id, row.id, answer(row, 'provide_input', text='plain text'))
    async with service.sessions.begin() as db:
        approval = await db.get(Approval, row.id)
        message = await db.get(Message, approval.input_message_id)
        message.role = 'assistant'
    with pytest.raises(ChatRunError) as wrong_role:
        await service.input_message(scope, run.id, run.generation, row.id)
    assert wrong_role.value.code == 'interaction_identity_conflict'


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["steer_waiting", "pause_before_park", "steer_during_decision"])
async def test_waiting_graph_steer_resumes_original_run(approval_case, monkeypatch, scenario):
    from types import SimpleNamespace
    from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
    from app.core.chat_context_policy import MemoryPolicy
    from app.harness.models.agent_run import AgentRun
    from app.harness.runtime import harness_graph
    from app.harness.repositories.harness_checkpointer import open_harness_checkpointer
    from app.conversation.services.chat_context_service import ChatContextService
    from app.llm.services.model_registry import ModelEntry, ModelRegistry
    from app.harness.services.run_execution_service import RunExecutionService
    from app.harness.workers.harness_worker import HarnessWorker
    from test_harness_controls import Election, TextMedia

    service, scope, run = approval_case
    scheduling = service.scheduling
    scheduling.approvals = service
    model = ModelRegistry([ModelEntry('qwen', 'synthetic', object(), provider='dashscope', supports_tools=True)])
    history = ChatContextService(scheduling.run_service, summaries=False, get_summary_model=None,
                                 get_budget=model.get_budget, policy=MemoryPolicy(), scheduled=True)
    ledger = RunExecutionService(service.sessions, events=service.events)
    ledger.start_guard = scheduling.ensure_operation_allowed
    calls = []

    async def fake_model(*args, **kwargs):
        calls.append(args[6])
        if len(calls) == 1:
            return AIMessage(id='ask', content='', tool_calls=[
                {'id': 'question', 'name': 'request_user_input', 'args': {'question': 'Old question?'}},
            ])
        return AIMessage(id='final', content='New scope reply', response_metadata={'finish_reason': 'stop'})

    async def no_tool(*args, **kwargs):
        pytest.fail('Superseded tool dispatched')

    monkeypatch.setattr(harness_graph, 'invoke_harness_model', fake_model)
    tools = SimpleNamespace(registry=SimpleNamespace(discover=lambda *a, **kw: []), run_harness=no_tool)
    config = {'configurable': {'thread_id': str(run.id)}}

    def worker(saver):
        graph = harness_graph.HarnessGraph(saver, models=model, ledger=ledger, tools=tools,
                                           history=history, media=TextMedia(), requests=scheduling)
        return HarnessWorker(SimpleNamespace(runs=scheduling.run_service, requests=scheduling, events=service.events), graph, Election())

    if scenario == "pause_before_park":
        original_request = service.request

        async def pause_after_request(*args, **kwargs):
            row = await original_request(*args, **kwargs)
            await scheduling.register_control(scope, run.id, uuid4(), 'pause')
            return row

        monkeypatch.setattr(service, 'request', pause_after_request)
    async with open_harness_checkpointer(service.events.conninfo) as saver:
        await worker(saver).execute(scope, run, False)
    if scenario == "pause_before_park":
        monkeypatch.setattr(service, 'request', original_request)
        async with service.sessions.begin() as db:
            assert (await db.get(AgentRun, run.id)).status == Status.PAUSED
        await scheduling.register_control(scope, run.id, uuid4(), 'resume')
        resumed = await scheduling.resume_paused(scope, run.id, timedelta(seconds=60))
        async with open_harness_checkpointer(service.events.conninfo) as saver:
            await worker(saver).execute(scope, resumed, True)
        async with service.sessions.begin() as db:
            assert (await db.get(AgentRun, run.id)).status == Status.WAITING
    old = (await service.list(scope, run.id))[0]
    assert old['status'] == 'pending'
    if scenario == "steer_during_decision":
        await service.respond(scope, run.id, old['id'], InteractionResponse(
            response_id=uuid4(), request_hash=old['request_hash'], decision='provide_input', text='Old answer'))
        original_decisions = service.decisions

        async def steer_before_decisions(*args, **kwargs):
            await scheduling.steer(scope, run.id, chat_request('New synthetic restriction'))
            return await original_decisions(*args, **kwargs)

        monkeypatch.setattr(service, 'decisions', steer_before_decisions)
    else:
        await scheduling.steer(scope, run.id, chat_request('New synthetic restriction'))
        with pytest.raises(ChatRunError) as exc:
            await service.respond(scope, run.id, old['id'], InteractionResponse(
                response_id=uuid4(), request_hash=old['request_hash'], decision='provide_input', text='Late old answer'))
        assert exc.value.code == 'interaction_invalidated'
    resumed = await service.resume(scope, run.id, timedelta(seconds=60))
    assert resumed.id == run.id
    async with open_harness_checkpointer(service.events.conninfo) as saver:
        execution = worker(saver)
        await execution.execute(scope, resumed, True)
        snapshot = await execution.graph.graph.aget_state(config)
    assert snapshot.values['steer_cursor'] > 0
    assert len(snapshot.values['task_message_ids']) == 2
    assert approval_receipts(snapshot) == []
    assert len([message for message in snapshot.values['messages'] if isinstance(message, HumanMessage)]) == 2
    assert len([message for message in snapshot.values['messages'] if isinstance(message, ToolMessage)]) == 1
    assert len(calls) == 2
    async with service.sessions.begin() as db:
        assert (await db.get(AgentRun, run.id)).status == Status.COMPLETED


@pytest.mark.asyncio
@pytest.mark.parametrize('scenario', ['normal', 'steer_after_start', 'pause_after_reservation'])
async def test_graph_operation_approval_resumes_original_execution(approval_case, monkeypatch, scenario):
    from dataclasses import replace
    from types import SimpleNamespace
    from langchain_core.messages import AIMessage, ToolMessage
    from app.core.chat_context_policy import MemoryPolicy
    from app.harness.models.agent_run import AgentRun
    from app.harness.models.run_execution import RunExecution
    from app.harness.runtime import harness_graph
    from app.harness.repositories.harness_checkpointer import open_harness_checkpointer
    from app.tools.runtime.agent_tools import ToolExecutor, conversation_tool
    from app.conversation.services.chat_context_service import ChatContextService
    from app.llm.services.model_registry import ModelEntry, ModelRegistry
    from app.harness.services.run_execution_service import ExecutionRequest, RunExecutionService
    from app.tools.services.tool_registry import ToolRegistry
    from app.harness.workers.harness_worker import HarnessWorker
    from test_harness_controls import Election, TextMedia

    service, scope, run = approval_case
    scheduling = service.scheduling
    scheduling.approvals = service
    model = ModelRegistry([ModelEntry('qwen', 'synthetic', object(), provider='dashscope', supports_tools=True)])
    history = ChatContextService(scheduling.run_service, summaries=False, get_summary_model=None,
                                 get_budget=model.get_budget, policy=MemoryPolicy(), scheduled=True)
    ledger = RunExecutionService(service.sessions, events=service.events)
    ledger.start_guard = scheduling.ensure_operation_allowed
    entry = conversation_tool(service.sessions)
    calls = []
    executed = []
    name = 'get_conversation_status'

    async def actual(tool_scope, query):
        executed.append(query.conversation_id)
        value = await entry.execute(tool_scope, query)
        if scenario == "steer_after_start":
            await scheduling.steer(scope, run.id, chat_request('Do not make any further queries'))
        return value

    async def fake_model(*args, **kwargs):
        calls.append(args[6])
        if len(calls) == 1:
            return AIMessage(id='operation', content='', tool_calls=[
                {'id': 'call', 'name': name, 'args': {'conversation_id': scope.conversation_id}},
            ])
        return AIMessage(id='final', content='Synthetic final reply', response_metadata={'finish_reason': 'stop'})

    monkeypatch.setattr(harness_graph, 'invoke_harness_model', fake_model)
    policy = entry.policy.model_copy(update={'requires_approval': True})
    tools = ToolExecutor(ToolRegistry([replace(entry, policy=policy, execute=actual)]), service.sessions, approvals=service)
    config = {'configurable': {'thread_id': str(run.id)}}

    def worker(saver):
        graph = harness_graph.HarnessGraph(saver, models=model, ledger=ledger, tools=tools,
                                           history=history, media=TextMedia(), requests=scheduling)
        return HarnessWorker(SimpleNamespace(runs=scheduling.run_service, requests=scheduling, events=service.events), graph, Election())

    async with open_harness_checkpointer(service.events.conninfo) as saver:
        await worker(saver).execute(scope, run, False)
    assert not executed
    approval = (await service.list(scope, run.id))[0]
    assert approval['kind'] == 'operation' and approval['status'] == 'pending'
    execution_id = ExecutionRequest(scope, run.id, run.generation, 'tool', 'operation', name, 'call').identity()
    assert approval['target_id'] == str(execution_id)
    await service.respond(scope, run.id, approval['id'], InteractionResponse(
        response_id=uuid4(), request_hash=approval['request_hash'], decision='approve'))
    resumed = await service.resume(scope, run.id, timedelta(seconds=60))
    if scenario == "pause_after_reservation":
        original_authorize = service.authorize_operation

        async def pause_before_authorize(*args, **kwargs):
            await scheduling.register_control(scope, run.id, uuid4(), 'pause')
            return await original_authorize(*args, **kwargs)

        monkeypatch.setattr(service, 'authorize_operation', pause_before_authorize)
        async with open_harness_checkpointer(service.events.conninfo) as saver:
            await worker(saver).execute(scope, resumed, True)
        assert not executed
        async with service.sessions.begin() as db:
            assert (await db.get(AgentRun, run.id)).status == Status.PAUSED
            row = await db.get(RunExecution, (execution_id, 1))
            assert row.status == 'waiting' and row.started_at is None
        monkeypatch.setattr(service, 'authorize_operation', original_authorize)
        await scheduling.register_control(scope, run.id, uuid4(), 'resume')
        resumed = await scheduling.resume_paused(scope, run.id, timedelta(seconds=60))
    async with open_harness_checkpointer(service.events.conninfo) as saver:
        execution = worker(saver)
        await execution.execute(scope, resumed, True)
        snapshot = await execution.graph.graph.aget_state(config)
    if scenario == "pause_after_reservation" and snapshot.next:
        # The original approval Interrupt is recreated with the same durable
        # request ID; a scheduler pass can consume the already saved response.
        async with service.sessions.begin() as db:
            assert (await db.get(AgentRun, run.id)).status == Status.WAITING
        resumed = await service.resume(scope, run.id, timedelta(seconds=60))
        async with open_harness_checkpointer(service.events.conninfo) as saver:
            execution = worker(saver)
            await execution.execute(scope, resumed, True)
            snapshot = await execution.graph.graph.aget_state(config)
    assert executed == [scope.conversation_id]
    assert len(calls) == 2
    results = [message for message in snapshot.values['messages'] if isinstance(message, ToolMessage)]
    assert len(results) == 1 and results[0].tool_call_id == 'call'
    assert str(scope.conversation_id) in results[0].content
    assert approval_receipts(snapshot) == [approval['id']]
    assert bool(snapshot.values['steer_cursor']) == (scenario == 'steer_after_start')
    async with service.sessions.begin() as db:
        assert (await db.get(AgentRun, run.id)).status == Status.COMPLETED
        rows = (await db.scalars(select(RunExecution).where(RunExecution.execution_id == execution_id))).all()
        assert len(rows) == 1 and rows[0].status == 'succeeded'


@pytest.mark.asyncio
@pytest.mark.parametrize("approval_case", ["required"], indirect=True)
async def test_required_plan_blocks_unplanned_completion_and_steer_mode_change(approval_case, monkeypatch):
    from types import SimpleNamespace
    from langchain_core.messages import AIMessage
    from app.core.chat_context_policy import MemoryPolicy
    from app.harness.runtime import harness_graph
    from app.harness.repositories.harness_checkpointer import open_harness_checkpointer
    from app.conversation.services.chat_context_service import ChatContextService
    from app.llm.services.model_registry import ModelEntry, ModelRegistry
    from app.harness.services.run_execution_service import RunExecutionService
    from app.harness.workers.harness_worker import HarnessWorker
    from test_harness_controls import Election, TextMedia

    service, scope, run = approval_case
    scheduling = service.scheduling
    scheduling.approvals = service
    with pytest.raises(ChatRunError) as exc:
        await scheduling.steer(scope, run.id, chat_request('unapproved mode change').model_copy(update={'planning_mode': 'required'}))
    assert exc.value.code == 'planning_unavailable'
    await scheduling.steer(scope, run.id, chat_request('additional scope'))
    model = ModelRegistry([ModelEntry('qwen', 'synthetic', object(), provider='dashscope', supports_tools=True)])
    history = ChatContextService(scheduling.run_service, summaries=False, get_summary_model=None,
                                 get_budget=model.get_budget, policy=MemoryPolicy(), scheduled=True)
    ledger = RunExecutionService(service.sessions, events=service.events)
    ledger.start_guard = scheduling.ensure_operation_allowed

    async def direct_response(*args, **kwargs):
        assert '规划模式：required' in str(args[6][0].content)
        assert any('additional scope' in str(message.content) for message in args[6])
        return AIMessage(id='unplanned', content='Unplanned answer', response_metadata={'finish_reason': 'stop'})

    monkeypatch.setattr(harness_graph, 'invoke_harness_model', direct_response)
    tools = SimpleNamespace(registry=SimpleNamespace(discover=lambda *a, **kw: []))
    async with open_harness_checkpointer(service.events.conninfo) as saver:
        graph = harness_graph.HarnessGraph(saver, models=model, ledger=ledger, tools=tools,
            history=history, media=TextMedia(), requests=scheduling)
        worker = HarnessWorker(SimpleNamespace(runs=scheduling.run_service, requests=scheduling, events=service.events), graph, Election())
        await worker.execute(scope, run, False)
        snapshot = await graph.graph.aget_state({'configurable': {'thread_id': str(run.id)}})
        assert snapshot.values['planning_mode'] == 'required'
        assert not snapshot.values['planning_completed']
    result = await scheduling.run_service.query(scope, run_id=run.id)
    assert result.status == Status.FAILED and result.error_code == 'planning_required'
