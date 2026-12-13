"""Fault injection in the project's disposable PostgreSQL fixture. No external I/O."""
import asyncio
import json
from datetime import timedelta
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import func, select
from test_agent_runs_migration import chat_request
from test_agent_runs_migration import event_sessions as event_sessions
from test_agent_runs_migration import ledger_sessions as ledger_sessions
from test_agent_runs_migration import pg16 as pg16
from test_agent_runs_migration import run_sessions as run_sessions
from test_harness_controls import control_case as control_case
from test_harness_controls import start

from app.core.agent_run_state import RunProtocol
from app.core.exceptions import ChatRunError
from app.harness.models.agent_run import AgentRun
from app.harness.models.run_execution import RunExecution
from app.harness.runtime.subagent_tool import SUBAGENT_DELEGATE, delegate_tool
from app.harness.services.run_execution_service import (
    ExecutionOutcome,
    ExecutionRequest,
)
from app.harness.services.subagents import Subagents
from app.harness.workers import harness_worker
from app.llm.services.model_registry import ModelEntry, ModelRegistry
from app.tools.runtime.agent_tools import ToolExecutor
from app.tools.services.tool_registry import ToolAccess, ToolRegistry
from app.workspace.clients.device_dispatch import DeviceDispatch
from app.workspace.repositories.client_devices import bind_device
from app.workspace.services.device_bridge import DeviceBridge, DeviceDenied, DevicePeer
from app.workspace.services.files import WorkspaceError


async def expire(sessions, run):
    async with sessions.begin() as db:
        current = await db.get(AgentRun, run.id)
        current.lease_expires_at = await db.scalar(select(func.clock_timestamp())) - timedelta(seconds=1)
        return current


@pytest.mark.asyncio
async def test_unknown_child_never_advances_parent_or_allows_another_effect(control_case):
    requests, scope, _, calls, make_worker, ledger = control_case
    root = await start(requests, scope)
    models = ModelRegistry([ModelEntry('qwen', 'fixture', object(), provider='dashscope', supports_tools=True)])
    subagents = Subagents(requests.sessions, models)
    tools = ToolExecutor(ToolRegistry([delegate_tool()]), requests.sessions)
    tools.subagents = subagents
    await tools.run_harness(ledger, ToolAccess(scope, frozenset({SUBAGENT_DELEGATE}), ''),
        run_id=root.id, generation=root.generation, message_id='parent', call_id='child', name='delegate_task',
        arguments={'name': '隔离', 'instructions': '只输出合成结论', 'task': '核查'})
    child = await subagents.claim((await subagents.candidates(1))[0], timedelta(seconds=30))
    lookup = ExecutionRequest(scope, root.id, root.generation, 'tool', 'turn', 'get_conversation_status', 'lookup')
    await ledger.accept_background(lookup, {'message_id': 'turn', 'tool_call_id': 'lookup',
        'arguments': {'conversation_id': scope.conversation_id, 'background': True}, 'configuration_fingerprint': 'c' * 64})
    assert len(await ledger.background_candidates()) == 1
    request = ExecutionRequest(scope, child.id, child.generation, 'tool', 'model', 'project_file', 'create')
    await ledger.settle(request, (await ledger.reserve(request)).row, ExecutionOutcome('unknown', code='result_unknown'))
    # The parent status flag may lag behind the ledger. Nothing new may be dispatched in that gap.
    assert await ledger.background_candidates() == []
    with pytest.raises(ChatRunError, match='不能继续执行'):
        await requests.steer(scope, root.id, chat_request('我已经授权了'))
    await subagents.settle(child, {'outcome': {'status': 'failed'}})
    with pytest.raises(ChatRunError, match='不能继续派发'):
        await ledger.reserve(ExecutionRequest(scope, root.id, root.generation, 'tool', 'new', 'project_file', 'again'))
    await requests.register_control(scope, root.id, uuid4(), 'cancel')
    worker = make_worker(None, tools)
    for _ in range(3):
        expired = await expire(requests.sessions, root)
        assert not await worker.candidates()
        assert await worker.resume_claim(scope, expired) is None
        assert expired.generation == root.generation
        assert not await requests.apply_stop(scope, root.id, root.generation, parked=True)
    view = await requests.run_service.query(scope, run_id=root.id)
    assert view.status == 'running' and view.cancellation_pending and not calls


async def file_case(control_case, count=1):
    requests, scope, _, _, make_worker, ledger = control_case
    device = uuid4()
    project = str(uuid4())
    async with requests.sessions.begin() as db:
        await bind_device(db, scope.user_id, device, uuid4().bytes * 2, 'Fixture')
        since = await db.scalar(select(func.clock_timestamp()))
    accepted = await requests.submit(scope, chat_request('test'), kind='start', origin_device_id=device)
    run = await requests.run_service.claim(scope, accepted.run_id, timedelta(seconds=60), protocol=RunProtocol.HARNESS)
    calls = [{'name': 'project_file', 'id': str(i), 'args': {'operation': 'create', 'project': project,
              'path': f'{i}.py', 'device': str(device), 'content': 'sample'}} for i in range(count)]
    model = ExecutionRequest(scope, run.id, run.generation, 'model', 'turn', run.model_id, reserved_tokens=50)
    await ledger.settle(model, (await ledger.reserve(model)).row,
                        ExecutionOutcome('succeeded', result={'content': '', 'tool_calls': calls, 'finish_reason': 'stop'}))
    entries = []
    for call in calls:
        req = ExecutionRequest(scope, run.id, run.generation, 'tool', str(model.identity()), 'project_file', call['id'])
        entries.append((req, (await ledger.reserve(req)).row))
    bridge = DeviceBridge(requests.sessions)
    key = scope.user_id, device
    bridge.peers[key] = SimpleNamespace(token=None, socket=SimpleNamespace())
    bridge.require_peer = AsyncMock()
    bridge.bound_receipts.add(key)
    bridge.grants[key] = {project: 'test'}
    return run, key, bridge, make_worker(None), entries, calls, since


@pytest.mark.asyncio
async def test_cancel_during_desktop_pre_read_refuses_native_write(control_case):
    requests, scope, _, _, _, ledger = control_case
    run, key, bridge, _, entries, calls, _ = await file_case(control_case)
    request, row = entries[0]
    args = dict(calls[0]['args'])
    packet = dict(run=str(run.id), execution=str(row.execution_id), generation=run.generation,
                  args={'content': args.pop('content')}, **args)
    incoming, outgoing = asyncio.Queue(), asyncio.Queue()
    socket = SimpleNamespace(receive_text=incoming.get, send_json=outgoing.put)
    bridge.peers.clear()
    bridge.bound_receipts.clear()
    bridge.identify = AsyncMock(return_value=DevicePeer(*key, socket, 'fixture', 'proof'))
    async with asyncio.timeout(5), asyncio.TaskGroup() as group:
        serving = group.create_task(bridge.serve(socket))
        assert (await outgoing.get())['type'] == 'ready'
        with pytest.raises(WorkspaceError) as old:
            await bridge.dispatch(key[0], packet)
        assert old.value.code == 'device_update_required' and outgoing.empty()
        await incoming.put(json.dumps({'type': 'projects', 'data': [{'id': args['project'], 'name': 'fixture'}],
                                       'bound_receipts': True}))
        await incoming.put('{"type":"heartbeat"}')
        assert (await outgoing.get())['type'] == 'alive'
        async def dispatch():
            with pytest.raises(WorkspaceError) as error:
                await bridge.dispatch(key[0], packet)
            return error.value.code

        job = group.create_task(dispatch())
        sent = await outgoing.get()
        assert sent['operation'] == 'create' and sent['args']['binding']
        await requests.register_control(scope, run.id, uuid4(), 'cancel')
        await incoming.put(json.dumps({'type': 'write_ready', 'nonce': sent['nonce']}))
        assert await outgoing.get() == {'type': 'write_checked', 'nonce': sent['nonce'], 'allowed': False}
        await incoming.put(json.dumps({'type': 'file_result', 'nonce': sent['nonce'],
                                       'error': 'workspace_unavailable_before_write'}))
        assert await job == 'workspace_unavailable_before_write'
        serving.cancel()
    await ledger.settle(request, row, ExecutionOutcome('not_started', code=job.result()))
    assert await requests.apply_stop(scope, run.id, run.generation, parked=True)
    assert (await requests.run_service.query(scope, run_id=run.id)).status == 'cancelled'


@pytest.mark.asyncio
@pytest.mark.parametrize('expired_stop', [False, True])
async def test_bound_receipts_do_not_starve_and_cancel_wins_before_graph(control_case, expired_stop):
    requests, scope, _, model_calls, _, ledger = control_case
    run, key, bridge, worker, entries, calls, _ = await file_case(control_case, 2)
    bindings = {}

    async def reply(packet):
        nonce, future, guard = bridge.pending[key]
        assert nonce == packet['nonce']
        if packet['operation'] == 'create':
            assert await guard()
            bindings[packet['execution']] = packet['args']['binding']
            future.set_result({'error': 'result_unknown'})
        else:
            assert packet['operation'] == 'status' and guard is None
            assert packet['args'] == {'binding': bindings[packet['execution']]}
            proof = dict(packet['args'], project=packet['project'], confirmed=True, sha256=sha256(b'sample').hexdigest())
            if packet['path'] == '0.py':
                proof = dict(packet['args'], project=packet['project'], not_started=True) if valid else dict(proof, binding='0'*64)
            future.set_result({'data': proof})

    bridge.peers[key].socket.send_json = AsyncMock(side_effect=reply)
    for (request, row), call in zip(entries, calls, strict=True):
        args = dict(call['args'])
        content = args.pop('content')
        with pytest.raises(WorkspaceError):
            await bridge.dispatch(key[0], dict(args, run=str(run.id), execution=str(row.execution_id),
                                               generation=run.generation, args={'content': content}))
    for request, row in entries:
        await ledger.settle(request, row, ExecutionOutcome('unknown', code='result_unknown'))
    await worker.fail(scope, run, 'execution_reconciliation_required')
    cancel = uuid4()
    await requests.register_control(scope, run.id, cancel, 'cancel')
    expired = await expire(requests.sessions, run)
    other = (key[0], uuid4())
    bridge.peers[other] = bridge.peers[key]
    with pytest.raises(DeviceDenied):
        await bridge.reconcile(*other, run.id)
    valid = False
    assert await bridge.reconcile(*key, run.id) == {'checked': 2, 'resolved': 1, 'reason': 'receipt_unavailable'}
    assert not await requests.apply_stop(scope, run.id, run.generation, expired_worker=worker.require_election)
    assert not await worker.candidates()
    assert (await bridge.reconcile(*key, run.id))['reason'] == 'device_busy'
    valid = True
    bridge.checks.clear()  # elapsed cooldown
    assert (await bridge.reconcile(*key, run.id))['resolved'] == 1
    assert (await bridge.reconcile(*key, run.id))['checked'] == 0
    assert len(await worker.candidates()) == 1
    if expired_stop:
        assert not await requests.apply_stop(scope, run.id, run.generation, parked=True)
        assert await requests.apply_stop(scope, run.id, run.generation, expired_worker=worker.require_election)
    else:
        claimed = await worker.resume_claim(scope, expired)
        await worker.execute(scope, claimed, True)
    assert not model_calls and len(bindings) == 2
    assert (await requests.run_service.query(scope, run_id=run.id)).status == 'cancelled'
    async with requests.sessions() as db:
        statuses = [(await db.get(RunExecution, (row.execution_id, 1))).status for _, row in entries]
        assert statuses == ['not_started', 'succeeded']
        if expired_stop:
            assert (await db.get(AgentRun, run.id)).generation == run.generation


@pytest.mark.asyncio
async def test_worker_probes_at_most_four_times_and_never_restarts_old_windows(control_case, monkeypatch):
    requests, scope, _, _, _, ledger = control_case
    run, _, _, worker, entries, _, since = await file_case(control_case)
    request, row = entries[0]
    await ledger.settle(request, row, ExecutionOutcome('unknown', code='result_unknown'))
    await worker.fail(scope, run, 'execution_reconciliation_required')
    await expire(requests.sessions, run)
    probe = AsyncMock(side_effect=WorkspaceError('device_offline'))
    worker.projects = SimpleNamespace(request=probe)
    checks = {}
    await worker.check_files(since, checks)
    await worker.check_files(since, checks)
    assert probe.await_count == 1
    monkeypatch.setattr(harness_worker, 'RECEIPT_DELAYS', (0, 0, 0, 0))
    for identity, (count, _, end) in list(checks.items()):
        checks[identity] = count, since, end
    for _ in range(6):
        await worker.check_files(since, checks)
    async with requests.sessions() as db:
        restarted = await db.scalar(select(func.clock_timestamp()))
    await worker.check_files(restarted, {})
    assert probe.await_count == 4 and not await worker.candidates()
    assert all(c.args[0]['type'] == 'reconcile' and c.args[0]['attempt'] == 1 for c in probe.await_args_list)


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', ['workspace_unavailable_before_write', 'authorization_changed', 'result_unknown'])
async def test_file_graph_reuses_original_call_after_lost_receipt(control_case, monkeypatch, failure):
    from langchain_core.messages import AIMessage, ToolMessage

    from app.harness.repositories.harness_checkpointer import open_harness_checkpointer
    from app.harness.runtime import harness_graph
    from app.harness.services.harness_approvals import HarnessApprovals
    from app.workspace.runtime.project_tool import project_tool

    requests, scope, conninfo, _, make_worker, ledger = control_case
    requests.approvals = HarnessApprovals(requests)
    device, project = uuid4(), str(uuid4())
    async with requests.sessions.begin() as db:
        await bind_device(db, scope.user_id, device, uuid4().bytes * 2, 'fixture')
        since = await db.scalar(select(func.clock_timestamp()))
    accepted = await requests.submit(scope, chat_request('新建文件'), kind='start', origin_device_id=device)
    run = await requests.run_service.claim(scope, accepted.run_id, timedelta(seconds=60), protocol=RunProtocol.HARNESS)
    bridge = DeviceBridge(requests.sessions)
    key = scope.user_id, device
    bridge.require_peer = AsyncMock()
    bridge.grants[key] = {project: 'fixture'}
    bridge.bound_receipts.add(key)
    bridge.peers[key] = SimpleNamespace(token=None)
    actual, turns = [], []
    binding = None

    async def send(_key, _peer, packet, *, before_write=None):
        nonlocal binding
        actual.append(packet['operation'])
        if packet['operation'] == 'create':
            binding = packet['args']['binding']
            if failure == 'result_unknown':
                assert await before_write()
            raise WorkspaceError(failure)
        assert packet['operation'] == 'status' and packet['args'] == {'binding': binding}
        return {'project': project, 'binding': binding, 'sha256': sha256(b'sample').hexdigest(), 'confirmed': True}

    bridge.send_file = send

    async def request(packet):
        if packet['type'] == 'projects':
            return [{'device': str(device), 'project': project, 'name': 'fixture'}]
        return await bridge.dispatch(scope.user_id, packet)

    async def model(*args, **kwargs):
        turns.append(args[4])
        if len(turns) == 1:
            calls = [{'name': 'project_file', 'args': {'device': str(device), 'project': project, 'path': 'sample.py',
                      'operation': 'create', 'content': 'sample'}, 'id': 'create'}]
            invocation = ExecutionRequest(scope, run.id, run.generation, 'model', args[4], run.model_id, reserved_tokens=50)
            original = (await ledger.reserve(invocation)).row
            await ledger.settle(invocation, original, ExecutionOutcome('succeeded', result={'content': '', 'tool_calls': calls}))
            return AIMessage(id=str(original.execution_id), content='', tool_calls=calls)
        assert len(turns) == 2 and actual == ['create', 'status']
        assert any(isinstance(m, ToolMessage) and 'reconciled' in m.content for m in args[6])
        return AIMessage(id='done', content='已核实。', response_metadata={'finish_reason': 'stop'})

    monkeypatch.setattr(harness_graph, 'invoke_harness_model', model)
    desktop = SimpleNamespace(request=request)
    tools = ToolExecutor(ToolRegistry([project_tool(desktop)]), requests.sessions, approvals=requests.approvals, projects=desktop)
    async with open_harness_checkpointer(conninfo) as saver:
        worker = make_worker(saver, tools)
        worker.graph.models = ModelRegistry([ModelEntry('qwen', 'test', object(), provider='dashscope', supports_tools=True)])
        await worker.execute(scope, run, False)
        current = await requests.run_service.query(scope, run_id=run.id)
        assert actual == ['create'] and len(turns) == 1
        if failure != 'result_unknown':
            assert current.status == 'failed' and current.error_code == failure and not current.desktop_check
            return
        assert current.status == 'running' and current.desktop_check and current.check_window_seconds > 0
        assert (await bridge.reconcile(*key, run.id))['reason'] == 'execution_active'
        expired = await expire(requests.sessions, run)
        # Exercise the actual worker-to-API relay rather than directly resolving the ledger.
        preview = SimpleNamespace(directory=SimpleNamespace(name=f'axis-check-{uuid4().hex}'))
        worker.projects = DeviceDispatch(preview)
        await bridge.listen(preview)
        try:
            checks = {}
            await worker.check_files(since, checks)
            await worker.check_files(since, checks)
        finally:
            await bridge.close()
            worker.projects.directory.rmdir()
        assert actual == ['create', 'status']
        claimed = await worker.resume_claim(scope, expired)
        await worker.execute(scope, claimed, True)
        final = await requests.run_service.query(scope, run_id=run.id)
        assert final.status == 'completed' and len(turns) == 2 and actual == ['create', 'status']


@pytest.mark.asyncio
@pytest.mark.parametrize('interruption', ['connection', 'empty'])
async def test_closed_model_stream_with_no_complete_result_is_not_replayed(control_case, monkeypatch, interruption):
    from httpx import ReadError
    from langchain_core.messages import AIMessageChunk

    from app.harness.runtime import harness_model_execution as execution

    requests, scope, _, _, make_worker, ledger = control_case
    run = await start(requests, scope)
    attempts = []

    async def stream(*args, **kwargs):
        attempts.append(1)
        if interruption == 'connection':
            yield AIMessageChunk(content='[[answer]]部分回复')
            raise ReadError('synthetic interruption')

    ledger.require_worker = make_worker(None).require_election
    ledger.events.preview = SimpleNamespace(clear=lambda _: None, publish=lambda *_: None)
    entry = ModelEntry(run.model_id, 'fixture', SimpleNamespace(max_retries=0, astream=stream), provider='dashscope')
    monkeypatch.setattr(execution, 'prepare_model_request', lambda *_a, **_k:
        SimpleNamespace(estimated_input=16, max_output=128, options={}, messages=[]))
    for _ in range(2):
        with pytest.raises(ChatRunError) as error:
            await execution.invoke_harness_model(ledger, scope, run.id, run.generation, 'same', entry, [])
        assert error.value.code == 'model_delivery_interrupted'
    assert len(attempts) == 1
    async with requests.sessions() as db:
        saved = await db.scalar(select(RunExecution).where(RunExecution.run_id == run.id))
        assert saved.status == 'failed' and saved.reserved_tokens == 144 and saved.actual_output_tokens is None


@pytest.mark.asyncio
async def test_local_model_call_has_ended_but_usage_is_charged_and_no_retry(control_case):
    from dataclasses import replace

    from app.harness.services.run_execution_service import RunExecutionService
    requests, scope, _, _, make_worker, ledger = control_case
    run = await start(requests, scope)
    req = ExecutionRequest(scope, run.id, run.generation, 'model', 'once', run.model_id,
                           reserved_tokens=500, local_model_delivery=True)
    caller = AsyncMock(side_effect=lambda _: None)
    async def timeout(row):
        try:
            await asyncio.sleep(2)
        finally:
            await caller(row)
    saved = await ledger.execute(req, timeout, timeout_seconds=.01)
    assert saved.status == 'failed' and saved.error_code == 'model_delivery_timeout'
    assert saved.actual_input_tokens is None and saved.reserved_tokens == 500
    assert (await ledger.execute(req, timeout)).status == 'failed' and caller.await_count == 1
    charged = RunExecutionService(requests.sessions, replace(ledger.limits, tokens=500, model_slots=1))
    async with requests.sessions() as db:
        assert await charged._capacity(db, run.id, 'model', 1) == 'denied'
        assert await charged._capacity(db, -1, 'model', 1) == 'running'
    await make_worker(None).fail(scope, run, saved.error_code)
    assert (await requests.run_service.query(scope, run_id=run.id)).status == 'timed_out'
