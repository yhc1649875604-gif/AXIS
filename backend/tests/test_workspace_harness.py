"""Exercise Workspace dispatch and recovery with PostgreSQL and a controlled model."""

import json
import os
from datetime import timedelta

import pytest
from langchain_core.messages import AIMessage, ToolMessage
from sqlalchemy import func, select, update
from test_agent_runs_migration import (P3_DDL, P3_DEVICE_DDL, SQL, event_sessions, execute_device_fixture_sql,
                                       execute_harness_fixture_sql, ledger_sessions, pg16, run_sessions)
from test_harness_controls import control_case, start

from app.harness.models.agent_run import AgentRun
from app.harness.models.run_execution import RunExecution
from app.harness.repositories.harness_checkpointer import open_harness_checkpointer
from app.harness.runtime import harness_graph
from app.harness.workers import harness_cleanup
from app.tools.runtime.agent_tools import ToolExecutor
from app.tools.services.tool_registry import ToolRegistry
from app.workspace.clients.remote_files import RemoteWorkspaceFiles
from app.workspace.repositories.workspace_state import runs
from app.workspace.runtime.tools import workspace_tools
from app.workspace.services.files import WorkspaceError, WorkspaceFiles
from app.workspace.services.workspace import WorkspaceService


class LocalFixture:
    def __init__(self, root):
        self.files = WorkspaceFiles(root)

    async def request(self, operation, user_id, run_id, **params):
        return getattr(self.files, operation)(user_id, run_id, **params)


def migrate_fixture(pg16, sessions):
    with pg16(sessions.kw['bind'].url.database) as conn:
        assert conn.info.user == 'run_test' and conn.info.dbname.startswith('runtime_')
        assert conn.info.host.startswith('/tmp/run-pg-')
        execute_harness_fixture_sql(
            conn, (SQL / 'migrations/HARNESS_P2_04__terminal_run_cleanup_guard.sql').read_text(),
        )
        execute_device_fixture_sql(conn, P3_DDL.replace(P3_DEVICE_DDL, ''))


def model_call(name, **arguments):
    return AIMessage(id=f'model-{name}', content='', tool_calls=[
        {'name': name, 'id': f'call-{name}', 'args': arguments},
    ])


class InterruptedBeforeCheckpoint(RuntimeError):
    pass


@pytest.mark.asyncio
async def test_workspace_offloads_before_checkpoint_and_recovers_without_reexecution(
    pg16, control_case, tmp_path, monkeypatch,
):
    requests, scope, conninfo, _, make_worker, _ = control_case
    sessions = requests.sessions
    migrate_fixture(pg16, sessions)
    run = await start(requests, scope)
    if os.getenv('AXIS_P3_FIXTURE_IMAGE'):
        remote = RemoteWorkspaceFiles('axis-test.invalid', os.environ['AXIS_P3_FIXTURE_ROOT'], os.environ['AXIS_P3_FIXTURE_IMAGE'])
    else:
        root = tmp_path / 'authority'
        root.mkdir(mode=0o700)
        remote = LocalFixture(root)
    workspace = WorkspaceService(sessions, remote)
    names = [f'work/{n}-' + '文件' * 32 for n in range(8)]
    for name in names:
        await workspace.request(scope, run.id, run.generation, 'write', path=name, content=b'x')

    async def model(*args, **kwargs):
        results = [m for m in args[6] if isinstance(m, ToolMessage)]
        if not results:
            return model_call('search_files', path='work', query='文件', mode='name')
        if len(results) == 1:
            reference = json.loads(results[0].content)['result_ref']
            return model_call('read_file', path=reference, limit=2000)
        return AIMessage(id='model-finish', content='fixture complete', response_metadata={'finish_reason': 'stop'})

    monkeypatch.setattr(harness_graph, 'invoke_harness_model', model)
    tools = ToolExecutor(ToolRegistry(workspace_tools(workspace)), sessions, workspace=workspace)
    original = tools.run_harness
    transport_request = remote.request
    calls = []

    async def record(operation, *args, **kwargs):
        calls.append(operation)
        return await transport_request(operation, *args, **kwargs)

    async def interrupt_after_save(*args, **kwargs):
        result = await original(*args, **kwargs)
        assert result['offloaded'] is True
        raise InterruptedBeforeCheckpoint

    monkeypatch.setattr(remote, 'request', record)
    monkeypatch.setattr(tools, 'run_harness', interrupt_after_save)
    config = {'configurable': {'thread_id': str(run.id)}}
    async with open_harness_checkpointer(conninfo) as saver:
        worker = make_worker(saver, tools)
        with pytest.raises(InterruptedBeforeCheckpoint):
            await worker.execute(scope, run, False)
        before = await worker.graph.graph.aget_state(config)
        assert before.next == ('tools',)
        assert not any(isinstance(m, ToolMessage) for m in before.values['messages'])

    async with sessions.begin() as db:
        row = (await db.scalars(select(RunExecution).where(RunExecution.operation == 'search_files'))).one()
        reference = row.result['result_ref']
        assert reference == f'result:{row.execution_id}'
        assert names[0] not in json.dumps(row.result, ensure_ascii=False)
        await db.execute(update(AgentRun).where(AgentRun.id == run.id).values(lease_expires_at=func.clock_timestamp()))
    monkeypatch.setattr(tools, 'run_harness', original)
    async with open_harness_checkpointer(conninfo) as saver:
        worker = make_worker(saver, tools)
        resumed = await worker.resume_claim(scope, run)
        assert resumed is not None and resumed.generation > run.generation
        await worker.execute(scope, resumed, True)
        after = await worker.graph.graph.aget_state(config)
        offload, page = [json.loads(m.content) for m in after.values['messages'] if isinstance(m, ToolMessage)]
        assert offload['result_ref'] == reference
        assert offload['offloaded'] is True
        assert page['data']['next'] is not None
        assert page['data']['lines'][0]['text'].startswith('{')
        assert calls == ['search', 'save_result', 'read']

        await harness_cleanup.cleanup_terminal_history(
            sessions, saver, requests.run_service.events.preview, workspace=workspace,
        )
        async with sessions.begin() as db:
            assert await db.scalar(select(runs.c.workspace_state).where(runs.c.id == run.id)) == 'ready'
        # Exercise workspace retirement after the independent memory task has closed.
        # The pending-maintenance retention guard has its own P4 regression.
        async with sessions.begin() as db:
            await db.execute(update(AgentRun).where(AgentRun.id == run.id).values(memory_maintenance_status='skipped', memory_maintenance_attempt=1))
        monkeypatch.setattr(harness_cleanup, 'HISTORY_AGE', timedelta(seconds=0))

        async def blocked_reclaim(operation, *args, **kwargs):
            if operation == 'reclaim':
                raise WorkspaceError('storage_unavailable')
            return await record(operation, *args, **kwargs)

        monkeypatch.setattr(remote, 'request', blocked_reclaim)
        await harness_cleanup.cleanup_terminal_history(
            sessions, saver, requests.run_service.events.preview, workspace=workspace,
        )
        async with sessions.begin() as db:
            assert await db.scalar(select(runs.c.workspace_state).where(runs.c.id == run.id)) == 'reclaiming'
        assert await saver.aget_tuple(config) is not None
        monkeypatch.setattr(remote, 'request', record)
        await harness_cleanup.cleanup_terminal_history(
            sessions, saver, requests.run_service.events.preview, workspace=workspace,
        )
        async with sessions.begin() as db:
            assert await db.scalar(select(runs.c.workspace_state).where(runs.c.id == run.id)) == 'reclaimed'
        with pytest.raises(WorkspaceError, match='not_found'):
            await remote.request('read', scope.user_id, run.id, path=reference)
        await harness_cleanup.cleanup_terminal_history(
            sessions, saver, requests.run_service.events.preview, workspace=workspace,
        )
        assert await saver.aget_tuple(config) is None


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', ['result_storage_failed', 'storage_unavailable'])
async def test_workspace_write_is_not_repeated_after_effect_failure(
    pg16, control_case, tmp_path, monkeypatch, failure,
):
    from app.tools.services.tool_registry import ToolAccess
    from app.workspace.runtime.tools import WORKSPACE_WRITE

    requests, scope, _, _, _, ledger = control_case
    sessions = requests.sessions
    migrate_fixture(pg16, sessions)
    run = await start(requests, scope)
    remote = LocalFixture(tmp_path)
    workspace = WorkspaceService(sessions, remote)
    tools = ToolExecutor(ToolRegistry(workspace_tools(workspace)), sessions, workspace=workspace)
    access = ToolAccess(scope, frozenset({WORKSPACE_WRITE}), '', result_budget=256)
    transport = remote.request
    writes = 0

    async def fault(operation, *args, **kwargs):
        nonlocal writes
        if operation == 'save_result':
            raise WorkspaceError('storage_unavailable')
        result = await transport(operation, *args, **kwargs)
        if operation == 'write':
            writes += 1
            if failure == 'storage_unavailable':
                raise WorkspaceError('storage_unavailable')
            # Simulate a write whose large acknowledgement cannot be offloaded.
            return {'sha256': result, 'details': 'fixture' * 100}
        return result

    monkeypatch.setattr(remote, 'request', fault)
    for _ in range(2):
        result = await tools.run_harness(
            ledger, access, run_id=run.id, generation=run.generation,
            message_id='synthetic-write', call_id='write-once', name='write_file',
            arguments={'path': 'work/once.txt', 'content': 'durable effect'},
        )
        assert result == {'error': 'execution_reconciliation_required' if failure == 'storage_unavailable' else failure}
    assert writes == 1
    async with sessions.begin() as db:
        row = (await db.scalars(select(RunExecution).where(RunExecution.operation == 'write_file'))).one()
        assert row.status == ('unknown' if failure == 'storage_unavailable' else 'failed')
        assert row.error_code == failure
        assert row.attempt == 1 and not row.result
    assert remote.files.read(scope.user_id, run.id, 'work/once.txt')['lines'][0]['text'] == 'durable effect'


@pytest.mark.asyncio
async def test_child_result_offloads_into_waiting_parent_workspace(pg16, control_case, tmp_path):
    from app.harness.runtime.subagent_tool import SUBAGENT_DELEGATE, delegate_tool
    from app.harness.services.subagents import Subagents
    from app.harness.services.run_execution_service import RunExecutionService
    from app.llm.services.model_registry import ModelEntry, ModelRegistry
    from app.tools.services.tool_registry import ToolAccess

    requests, scope, _, _, _, _ = control_case
    sessions = requests.sessions
    migrate_fixture(pg16, sessions)
    parent = await start(requests, scope)
    local = tmp_path / 'delegate-results'
    local.mkdir(mode=0o700)
    fixture = LocalFixture(local)
    workspace = WorkspaceService(sessions, fixture)
    models = ModelRegistry([ModelEntry('qwen', 'fixture', object(), provider='dashscope', supports_tools=True)])
    subagents = Subagents(sessions, models, workspace=workspace)
    ledger = RunExecutionService(sessions)
    tools = ToolExecutor(ToolRegistry([delegate_tool()]), sessions)
    tools.subagents = subagents
    access = ToolAccess(scope, frozenset({SUBAGENT_DELEGATE}), '', result_budget=512)
    accepted = await tools.run_harness(ledger, access, run_id=parent.id, generation=parent.generation,
        message_id='parent-decision', call_id='child-call', name='delegate_task',
        arguments={'name': '隔离子任务', 'instructions': '只输出合成结论', 'task': '验证卸载'})
    assert accepted['status'] == 'accepted'
    child = await subagents.claim((await subagents.candidates(6))[0], timedelta(seconds=60))
    async with sessions.begin() as db:
        row = await db.get(AgentRun, parent.id)
        row.status, row.lease_expires_at = 'waiting', None
    conclusion = '实际合成结果' * 750
    await subagents.settle(child, {'outcome': {'status': 'completed', 'reply_id': 'reply'},
                                  'messages': [AIMessage(id='reply', content=conclusion)]})
    async with sessions.begin() as db:
        row = (await db.scalars(select(RunExecution).where(RunExecution.run_id == parent.id))).one()
        assert row.status == 'succeeded'
        assert row.result['data']['result_ref'] == f'result:{row.execution_id}'
        assert conclusion not in json.dumps(row.result, ensure_ascii=False)
    files = list(local.rglob(str(row.execution_id)))
    assert len(files) == 1
    assert json.loads(files[0].read_text())['data']['conclusion'] == conclusion


@pytest.mark.asyncio
async def test_delegated_workspace_reference_is_exact_and_rechecked(pg16, control_case, tmp_path):
    from hashlib import sha256
    from app.harness.runtime.subagent_tool import SUBAGENT_DELEGATE, delegate_tool
    from app.harness.services.subagents import Subagents
    from app.harness.services.run_execution_service import RunExecutionService
    from app.llm.services.model_registry import ModelEntry, ModelRegistry
    from app.tools.services.tool_registry import ToolAccess
    from app.workspace.runtime.tools import WORKSPACE_READ

    requests, scope, _, _, _, _ = control_case
    sessions = requests.sessions
    migrate_fixture(pg16, sessions)
    parent = await start(requests, scope)
    root = tmp_path / 'parent-references'
    root.mkdir(mode=0o700)
    workspace = WorkspaceService(sessions, LocalFixture(root))
    models = ModelRegistry([ModelEntry('qwen', 'fixture', object(), provider='dashscope', supports_tools=True)])
    agent = Subagents(sessions, models, workspace=workspace)
    ledger = RunExecutionService(sessions)
    tools = ToolExecutor(ToolRegistry([delegate_tool(), *workspace_tools(workspace)]), sessions, workspace=workspace)
    tools.subagents = agent
    access = ToolAccess(scope, frozenset({SUBAGENT_DELEGATE, WORKSPACE_READ}), '')
    source = b'authoritative synthetic parent evidence'
    digest = await workspace.request(scope, parent.id, parent.generation, 'write', path='work/proof.txt', content=source)
    await workspace.request(scope, parent.id, parent.generation, 'write', path='work/private.txt', content=b'not shared')
    assert digest == sha256(source).hexdigest()
    accepted = await tools.run_harness(ledger, access, run_id=parent.id, generation=parent.generation,
        message_id='decision', call_id='delegate', name='delegate_task', arguments={
            'name': 'check', 'instructions': 'read only', 'task': 'check assigned file',
            'tools': ['read_file'], 'isolated_workspace': True,
            'context_refs': [{'path': 'work/proof.txt', 'sha256': digest}],
        })
    assert accepted['status'] == 'accepted'
    child = await agent.claim((await agent.candidates(6))[0], timedelta(seconds=60))
    async with sessions.begin() as db:
        row = await db.get(AgentRun, parent.id)
        row.status, row.lease_expires_at = 'waiting', None
    provided = await workspace.read_delegated(scope, child.id, child.generation, 'parent:work/proof.txt')
    assert provided['sha256'] == digest and provided['lines'][0]['text'] == source.decode()
    with pytest.raises(WorkspaceError, match='workspace_not_authorized'):
        await workspace.read_delegated(scope, child.id, child.generation, 'parent:work/private.txt')
    async with sessions.begin() as db:
        row = await db.get(AgentRun, parent.id)
        row.status, row.lease_expires_at = 'running', await db.scalar(select(func.clock_timestamp())) + timedelta(minutes=1)
    await workspace.request(scope, parent.id, parent.generation, 'write', path='work/proof.txt', content=b'changed',
                            overwrite=True, expected=digest)
    with pytest.raises(WorkspaceError, match='source_changed'):
        await workspace.read_delegated(scope, child.id, child.generation, 'parent:work/proof.txt')


@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['granted', 'unnamed', 'denied', 'query', 'other_target', 'no_write'])
async def test_desktop_folder_rechecked_when_input_resumes(control_case, monkeypatch, case):
    """A new folder grant alone is not an input response or an operation approval."""
    from hashlib import sha256
    from types import SimpleNamespace
    from uuid import uuid4

    from test_agent_runs_migration import chat_request

    from app.core.agent_run_state import AgentRunStatus, RunProtocol
    from app.harness.schemas.interaction import InteractionResponse
    from app.harness.services.harness_approvals import HarnessApprovals
    from app.llm.services.model_registry import ModelEntry, ModelRegistry
    from app.workspace.repositories.client_devices import bind_device
    from app.workspace.runtime.project_tool import project_locate_tool, project_tool

    requests, scope, conninfo, _, make_worker, _ = control_case
    requests.approvals = approvals = HarnessApprovals(requests)
    device, folder = uuid4(), str(uuid4())
    async with requests.sessions.begin() as db:
        await bind_device(db, scope.user_id, device, os.urandom(32), 'Test Mac')
    text = '桌面文件夹授权了吗？' if case == 'query' else '请在桌面新建 hello.py'
    if case == 'unnamed':
        text = '在桌面新建一个 Python 示例文件，名字自定。'
    lookup_path = '' if case == 'unnamed' else 'hello.py'
    accepted = await requests.submit(scope, chat_request(text), kind='start', origin_device_id=device)
    lease = timedelta(seconds=60)
    run = await requests.run_service.claim(scope, accepted.run_id, lease, protocol=RunProtocol.HARNESS)
    grants, effects = [], []

    async def dispatch(packet):
        if packet['type'] == 'projects':
            return grants.copy()
        assert packet['device'] == str(device) and packet['run'] == str(run.id)
        effects.append(packet['type'])
        if packet['type'] == 'locate':
            location = 'downloads' if grants and case == 'other_target' else 'desktop'
            assert packet['target'] == {'location': location, 'path': lookup_path}
            return {'authorized': True, 'project': folder, 'path': lookup_path} if grants else {'authorized': False}
        assert grants and packet['project'] == folder and packet['operation'] == 'create' and packet['path'] == 'hello.py'
        return {'sha256': sha256(packet['args']['content'].encode()).hexdigest()}

    async def model(*args, tools, **kwargs):
        messages = args[6]
        names = {getattr(tool, 'name', None) for tool in tools}
        assert 'project_locate' in names and ('project_file' in names) == bool(grants)
        assert '＋ → 授权文件夹' in messages[0].content and '补充信息卡' in messages[0].content
        n = sum(isinstance(message, ToolMessage) for message in messages)
        if n in (0, 2):
            location = 'downloads' if n == 2 and case == 'other_target' else 'desktop'
            name, query = 'project_locate', dict(device=str(device), location=location, path=lookup_path)
        elif (n == 1 and case in ('denied', 'query')) or (n == 3 and case in ('other_target', 'no_write')):
            assert kwargs['withhold_answer']
            return AIMessage(id='end', content='已在桌面创建 hello.py。', response_metadata={'finish_reason': 'stop'})
        elif n == 1:
            name, query = 'request_user_input', {'question': '请授权桌面后回复。'}
        elif n == 3:
            name = 'project_file'
            query = dict(device=str(device), project=folder, operation='create', path='hello.py', content='print(1)')
        else:
            return AIMessage(id='end', content='创建完成', response_metadata={'finish_reason': 'stop'})
        return AIMessage(id=f'model-{n}', content='', tool_calls=[{'name': name, 'id': f'call-{n}', 'args': query}])

    monkeypatch.setattr(harness_graph, 'invoke_harness_model', model)
    desktop = SimpleNamespace(request=dispatch)
    tools = ToolExecutor(ToolRegistry([project_locate_tool(desktop), project_tool(desktop)]), requests.sessions,
                         approvals=approvals, projects=desktop)
    async with open_harness_checkpointer(conninfo) as saver:
        worker = make_worker(saver, tools)
        worker.graph.models = ModelRegistry([
            ModelEntry('qwen', 'test', object(), provider='dashscope', supports_tools=True),
        ])
        await worker.execute(scope, run, False)
        assert effects == ['locate']
        if case in ('denied', 'query'):
            result = await requests.run_service.query(scope, run_id=run.id)
            assert not await approvals.list(scope, run.id)
            if case == 'query':
                assert result.status == 'completed' and '未授权' in result.content_blocks[0]['text']
            else:
                assert result.status == 'failed' and result.error_code == 'folder_not_authorized'
                assert not result.content_blocks and not result.assistant_message_id
            return
        question, = await approvals.list(scope, run.id)
        assert question['kind'] == 'input' and question['status'] == 'pending'
        grants.append({'device': str(device), 'project': folder, 'name': 'Desktop'})
        assert await approvals.resume(scope, run.id, lease) is None
        await approvals.respond(scope, run.id, question['id'], InteractionResponse(
            response_id=uuid4(), request_hash=question['request_hash'], decision='provide_input', text='已授权桌面，请继续。'))
        resumed = await approvals.resume(scope, run.id, lease)
        assert resumed.id == run.id
        await worker.execute(scope, resumed, True)
    if case in ('other_target', 'no_write'):
        assert effects == ['locate', 'locate']
        result = await requests.run_service.query(scope, run_id=run.id)
        assert result.status == 'failed' and not result.content_blocks
        assert result.error_code == ('folder_not_authorized' if case == 'other_target' else 'tool_result_incomplete')
        return
    assert effects == ['locate', 'locate', 'file']
    async with requests.sessions() as db:
        assert (await db.get(AgentRun, run.id)).status == AgentRunStatus.COMPLETED
