import json
from datetime import timedelta
from types import SimpleNamespace

import pytest
from langchain_core.messages import AIMessage, ToolMessage
from langgraph.checkpoint.memory import InMemorySaver
from sqlalchemy import select
from sqlalchemy.orm import undefer

from app.core.agent_run_state import AgentRunStatus, RunProtocol
from app.core.exceptions import ChatRunError
from app.harness.models.agent_run import AgentRun
from app.harness.models.run_execution import RunExecution
from app.harness.repositories.agent_run_repository import RunScope
from app.harness.runtime.harness_graph import HarnessGraph
from app.harness.runtime.subagent_tool import SUBAGENT_DELEGATE, delegate_tool
from app.harness.schemas.subagent import StaticSubagentInput
from app.harness.services.agent_run_service import AgentRunService
from app.harness.services.harness_scheduling import HarnessScheduling
from app.harness.services.run_execution_service import RunExecutionService
from app.harness.services.static_subagents import save_static_subagent
from app.harness.services.subagents import Subagents
from app.llm.services.model_registry import ModelEntry, ModelRegistry
from app.tools.runtime.agent_tools import ToolExecutor
from app.tools.services.tool_registry import ToolAccess, ToolRegistry
from test_agent_runs_migration import chat_request, ledger_sessions as ledger_sessions, pg16 as pg16, run_sessions as run_sessions


@pytest.mark.asyncio
async def test_static_and_dynamic_child_checkpoint_and_replay(ledger_sessions, monkeypatch):
    sessions, refs = ledger_sessions
    scope = RunScope(refs["user_id"], refs["conversation_id"])
    runs = AgentRunService(sessions)
    scheduling = HarnessScheduling(runs, validate=lambda *_: None)
    result = await scheduling.submit(scope, chat_request("主任务内部历史"), kind="start")
    parent = await runs.claim(scope, result.run_id, timedelta(seconds=60), protocol=RunProtocol.HARNESS)
    models = ModelRegistry([ModelEntry("qwen", "fixture", object(), provider="dashscope", supports_tools=True)])
    ledger = RunExecutionService(sessions)
    agent = Subagents(sessions, models)
    tools = ToolExecutor(ToolRegistry([delegate_tool()]), sessions)
    tools.subagents = agent
    graph = HarnessGraph(InMemorySaver(), models=models, ledger=ledger, tools=tools,
                         history=None, media=SimpleNamespace(adapt=_adapt))
    access = ToolAccess(scope, frozenset({SUBAGENT_DELEGATE}), "")
    async with sessions() as db:
        static = await save_static_subagent(db, scope.user_id,
            StaticSubagentInput(name="静态", description="演示", system_prompt="静态指导"), models)

    async def invoke(_ledger, _scope, _run_id, _generation, _anchor, _entry, outbound, *, tools, **_):
        assert not tools
        assert "主任务内部历史" not in str(outbound)
        assert "共同验收任务" in str(outbound)
        return AIMessage(id="child-result", content="已完成子任务", response_metadata={"finish_reason": "stop"})

    monkeypatch.setattr("app.harness.runtime.harness_graph.invoke_harness_model", invoke)
    configs = [
        {"agent_id": str(static.id), "task": "共同验收任务"},
        {"name": "动态", "instructions": "动态指导", "task": "共同验收任务", "background": True},
    ]
    pending_messages = []
    for index, args in enumerate(configs):
        identity = dict(run_id=parent.id, generation=parent.generation,
                        message_id="decision", call_id=f"call-{index}", name="delegate_task", arguments=args)
        accepted = await tools.run_harness(ledger, access, **identity)
        assert accepted["status"] == "accepted"
        pending = graph.mark_accepted(ToolMessage(id=f"response-{index}", tool_call_id=f"call-{index}",
                                                  content=json.dumps(accepted)), accepted)
        if not args.get("background"):
            pending.additional_kwargs["synchronous_delegate"] = True
        pending_messages.append(pending)
        assert await tools.run_harness(ledger, access, **identity) == accepted
        candidates = await agent.candidates(6)
        assert len(candidates) == 1 and candidates[0].parent_run_id == parent.id
        child = await agent.claim(candidates[0], timedelta(seconds=60))
        state = await graph.drive_child(child)
        assert (await graph.drive_child(child)).get("outcome") == state["outcome"]
        await agent.settle(child, state)
        async with sessions.begin() as db:
            saved = await db.get(AgentRun, child.id, options=(undefer(AgentRun.delegate_execution_id),))
            first = await db.scalar(select(RunExecution).where(RunExecution.execution_id == saved.delegate_execution_id))
            assert saved.status == AgentRunStatus.COMPLETED and saved.user_message_id is None
            assert first.status == "succeeded" and first.result["data"]["conclusion"] == "已完成子任务"
    parent_context = SimpleNamespace(scope=scope, run_id=parent.id, generation=parent.generation, parent_run_id=None)
    paired, waiting = await graph.sync_background({"messages": pending_messages}, parent_context)
    assert not waiting and len(paired) == 2
    assert paired[0].id == "response-0" and paired[0].tool_call_id == "call-0"
    assert json.loads(paired[0].content)["data"]["conclusion"] == "已完成子任务"
    assert json.loads(paired[1].content)["status"] == "accepted"
    assert paired[1].additional_kwargs["background_result"]["status"] == "succeeded"
    assert await graph.sync_background({"messages": paired}, parent_context) == ([], [])
    with pytest.raises(ChatRunError, match="当前子 Run"):
        await tools.run_harness(ledger, access, run_id=parent.id, generation=parent.generation,
            message_id="decision", call_id="command", name="delegate_task",
            arguments={"name": "动态", "instructions": "受限工具", "tools": ["execute_command"], "task": "只检查授权边界"})
    await sessions.kw["bind"].dispose()


async def _adapt(_scope, blocks):
    return blocks


@pytest.mark.asyncio
async def test_child_approval_is_visible_on_parent_and_bound_to_one_execution(ledger_sessions):
    from uuid import uuid4
    from app.harness.schemas.interaction import InteractionResponse
    from app.harness.services.harness_approvals import HarnessApprovals
    from app.harness.services.run_execution_service import ExecutionRequest

    sessions, refs = ledger_sessions
    scope = RunScope(refs['user_id'], refs['conversation_id'])
    runs = AgentRunService(sessions)
    scheduling = HarnessScheduling(runs, validate=lambda *_: None)
    approvals = HarnessApprovals(scheduling)
    model = ModelRegistry([ModelEntry('qwen','fixture',object(),provider='dashscope',supports_tools=True)])
    ledger = RunExecutionService(sessions)
    subagents = Subagents(sessions, model)
    tools = ToolExecutor(ToolRegistry([delegate_tool()]), sessions)
    tools.subagents = subagents
    access = ToolAccess(scope, frozenset({SUBAGENT_DELEGATE}), '')
    try:
        admitted = await scheduling.submit(scope, chat_request('合成委派权限验收'), kind='start')
        parent = await runs.claim(scope, admitted.run_id, timedelta(seconds=60), protocol=RunProtocol.HARNESS)
        for number in ('one', 'two'):
            await tools.run_harness(ledger, access, run_id=parent.id, generation=parent.generation,
                message_id='decision', call_id=number, name='delegate_task',
                arguments={'name': number, 'instructions': '实际审批绑定', 'task': '验证'} )
        children = [await subagents.claim(row, timedelta(seconds=60)) for row in await subagents.candidates(3)]
        action, other = (ExecutionRequest(scope, child.id, child.generation, 'tool', 'child', 'call_remote_mcp', 'one') for child in children)
        payload = {'operation': action.operation, 'arguments': {}, 'target': {'revision': 1}, 'effect_key': 'fixture-effect'}
        child = children[0]
        request = await approvals.request(scope, child.id, child.generation, kind='operation',
            anchor=['child', 'one'], payload=payload, target=action.identity())
        assert request.run_id == parent.id and request.request_payload['delegated_run_id'] == str(child.id)
        assert (await approvals.list(scope, parent.id))[0]['id'] == request.id
        with pytest.raises(ChatRunError) as missing:
            await approvals.authorize_operation(action, payload)
        assert missing.value.code == 'approval_required'
        await approvals.respond(scope, parent.id, request.id, InteractionResponse(
            response_id=uuid4(), request_hash=request.request_hash, decision='approve'))
        assert await approvals.authorize_operation(action, payload) == request.id
        with pytest.raises(ChatRunError) as wrong_child:
            await approvals.authorize_operation(other, payload)
        assert wrong_child.value.code == 'approval_required'
        await approvals.acknowledge(scope, child.id, child.generation, [request.id])
        assert (await approvals.list(scope, parent.id))[0]['consumed']
    finally:
        await sessions.kw['bind'].dispose()


@pytest.mark.asyncio
async def test_parent_enforces_active_and_lifetime_child_limits(ledger_sessions):
    from sqlalchemy import func

    sessions, refs = ledger_sessions
    scope = RunScope(refs['user_id'], refs['conversation_id'])
    runs = AgentRunService(sessions)
    scheduling = HarnessScheduling(runs, validate=lambda *_: None)
    models = ModelRegistry([ModelEntry('qwen', 'fixture', object(), provider='dashscope', supports_tools=True)])
    ledger = RunExecutionService(sessions)
    agent = Subagents(sessions, models)
    tools = ToolExecutor(ToolRegistry([delegate_tool()]), sessions)
    tools.subagents = agent
    access = ToolAccess(scope, frozenset({SUBAGENT_DELEGATE}), '')
    try:
        receipt = await scheduling.submit(scope, chat_request('synthetic capacities'), kind='start')
        parent = await runs.claim(scope, receipt.run_id, timedelta(seconds=60), protocol=RunProtocol.HARNESS)

        async def delegate(index):
            return await tools.run_harness(ledger, access, run_id=parent.id, generation=parent.generation,
                message_id='decision', call_id=f'call-{index}', name='delegate_task',
                arguments={'name': 'fixture', 'instructions': 'one task', 'task': 'verify limit', 'background': True})

        for i in range(3):
            assert (await delegate(i))['status'] == 'accepted'
        assert await delegate(1) == await delegate(1)
        with pytest.raises(ChatRunError) as active:
            await delegate(3)
        assert active.value.code == 'subagent_limit'
        children = await agent.candidates(10)
        assert len(children) == 3
        for candidate in children:
            child = await agent.claim(candidate, timedelta(seconds=60))
            await agent.settle(child, {'outcome': {'status': 'completed', 'reply_id': 'reply'},
                                      'messages': [AIMessage(id='reply', content='fixture result')]})
        for i in range(3, 10):
            assert (await delegate(i))['status'] == 'accepted'
            child = await agent.claim((await agent.candidates(10))[0], timedelta(seconds=60))
            await agent.settle(child, {'outcome': {'status': 'completed', 'reply_id': 'reply'},
                                      'messages': [AIMessage(id='reply', content='fixture result')]})
        with pytest.raises(ChatRunError) as lifetime:
            await delegate(10)
        assert lifetime.value.code == 'subagent_limit'
        async with sessions.begin() as db:
            assert await db.scalar(select(func.count()).where(AgentRun.parent_run_id == parent.id)) == 10
            assert not await db.scalar(select(AgentRun.id).where(AgentRun.parent_run_id == parent.id,
                                                               AgentRun.finished_at.is_(None)).limit(1))
    finally:
        await sessions.kw['bind'].dispose()


@pytest.mark.asyncio
async def test_steer_waits_for_child_settlement_and_consumes_original_ticket(ledger_sessions):
    sessions, refs = ledger_sessions
    scope = RunScope(refs['user_id'], refs['conversation_id'])
    runs = AgentRunService(sessions)
    scheduling = HarnessScheduling(runs, validate=lambda *_: None)
    models = ModelRegistry([ModelEntry('qwen', 'fixture', object(), provider='dashscope', supports_tools=True)])
    ledger = RunExecutionService(sessions)
    subagents = Subagents(sessions, models)
    tools = ToolExecutor(ToolRegistry([delegate_tool()]), sessions)
    tools.subagents = subagents
    graph = HarnessGraph(InMemorySaver(), models=models, ledger=ledger, tools=tools, history=None, media=None)
    access = ToolAccess(scope, frozenset({SUBAGENT_DELEGATE}), '')
    try:
        accepted = await scheduling.submit(scope, chat_request('旧任务'), kind='start')
        parent = await runs.claim(scope, accepted.run_id, timedelta(seconds=60), protocol=RunProtocol.HARNESS)
        ticket = await tools.run_harness(
            ledger, access, run_id=parent.id, generation=parent.generation,
            message_id='delegation', call_id='original', name='delegate_task',
            arguments={'name': '合成子任务', 'instructions': '执行旧任务', 'task': '给出结论', 'background': True},
        )
        child = await subagents.claim((await subagents.candidates(6))[0], timedelta(seconds=60))
        context = SimpleNamespace(scope=scope, run_id=parent.id, generation=parent.generation, parent_run_id=None)
        message = graph.mark_accepted(
            ToolMessage(id='one-response', tool_call_id='original', content=json.dumps(ticket)), ticket,
        )
        await scheduling.steer(scope, parent.id, chat_request('改做新任务'))
        assert await scheduling.safe_inputs(scope, parent.id, parent.generation, 0) == ('background', [])
        execution_id = child.delegate_execution_id
        async with sessions.begin() as db:
            first = await db.get(RunExecution, (execution_id, 1))
            assert first.status == 'waiting' and first.background_consumed_at is None

        # A reply arriving after Steer must not publish the old child result.
        await subagents.settle(child, {
            'outcome': {'status': 'completed', 'reply_id': 'late'},
            'messages': [AIMessage(id='late', content='旧范围结果')],
        })
        stop, inputs = await scheduling.safe_inputs(scope, parent.id, parent.generation, 0)
        assert stop is None and len(inputs) == 1
        updates, pending = await graph.sync_background({'messages': [message]}, context)
        assert not pending and len(updates) == 1
        saved = updates[0]
        assert saved.id == message.id and saved.tool_call_id == 'original' and saved.content == message.content
        assert saved.additional_kwargs['superseded_by_steer'] is True
        assert saved.additional_kwargs['background_result']['error'] == 'parent_scope_changed'
        assert await graph.sync_background({'messages': [saved]}, context) == ([], [])
        async with sessions.begin() as db:
            first = await db.get(RunExecution, (execution_id, 1))
            assert first.status == 'failed' and first.result is None and first.background_consumed_at is not None
    finally:
        await sessions.kw['bind'].dispose()
