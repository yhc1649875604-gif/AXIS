"""AXIS chat UX boundaries: real PostgreSQL fixtures, no external provider or user database."""

import hashlib
from types import SimpleNamespace
from uuid import uuid4

import pytest
from langchain_core.messages import AIMessage, AIMessageChunk, ToolMessage
from test_agent_runs_migration import SQL, execute_device_fixture_sql
from test_agent_runs_migration import event_sessions as event_sessions
from test_agent_runs_migration import ledger_sessions as ledger_sessions
from test_agent_runs_migration import pg16 as pg16
from test_agent_runs_migration import run_sessions as run_sessions
from test_harness_controls import control_case as control_case

from app.conversation.repositories.message_repository import create_message
from app.conversation.schemas.conversation_request import (
    ConversationCreate,
    ConversationUpdate,
    LibraryQuery,
    NameRequest,
)
from app.conversation.services import conversation_titles as naming
from app.conversation.services.conversation_service import (
    add_conversations_s,
    browse_library,
    update_conversations,
)
from app.core.exceptions import ChatRunError
from app.harness.runtime.harness_graph import HarnessGraph
from app.harness.runtime.harness_model_execution import _stream_reply
from app.harness.runtime.reply_channels import progress_sentence


@pytest.mark.asyncio
async def test_tool_drafts_never_become_answer(monkeypatch):
    batches = []
    preview = SimpleNamespace(
        publish=lambda _, text: batches.append(text), clear=lambda _: None
    )
    ledger = SimpleNamespace(limits=SimpleNamespace(model_seconds=3))
    prepared = SimpleNamespace(messages=[], options={"tools": ["fixture"]})

    async def stream(*args, **kwargs):
        for value in parts:
            yield AIMessageChunk(content=value)

    entry = SimpleNamespace(model=SimpleNamespace(astream=stream))
    monkeypatch.setattr("app.harness.runtime.harness_model_execution.PREVIEW_POLL", 0)
    for parts in (
        ["我", "来"],
        ["[[progress]]我先", "检查一下目标文件。"],
        ["[[compose]]"],
    ):
        await _stream_reply(
            entry, prepared, ledger, SimpleNamespace(run_id=1), preview, ()
        )
    assert not batches
    parts = ["<think>秘密</think>[[an", "swer]]已", "读", "取"]
    await _stream_reply(entry, prepared, ledger, SimpleNamespace(run_id=1), preview, ())
    assert batches == ["已", "已读", "已读取"]
    assert (
        progress_sentence("[[progress]]我先检查一下目标文件。")
        == "我先检查一下目标文件。"
    )
    assert (
        progress_sentence("我来") is None
        and progress_sentence("全部写入成功！") is None
    )


def test_reply_hides_abbreviated_route_ids_across_chunks_only_for_known_routes():
    from app.harness.runtime.harness_model_execution import public_preview

    route = 'ab123456-abcd-4321-9abc-123456789abc'
    for shown in (route[:9] + '…', route[:8] + '...', route[:14].upper() + '…', route.upper()):
        for n in range(1, len(shown) + 1):
            partial = public_preview('项目 ' + shown[:n], (), (route,))
            assert partial in ('项目 ', '项目 [内部编号]')
        assert public_preview(f'项目 {shown}。', (), (route,)) == '项目 [内部编号]。'
    other = 'ab123456-bbbb-4321-9abc-123456789abc'
    assert public_preview(f'{other}，文件 ab123456.py。', (), (route,)) == f'{other}，文件 ab123456.py。'
    assert public_preview(f'device{route}。', (), (route,)) == 'device[内部编号]。'


def test_locator_failure_requires_exact_delivery_not_just_a_successful_retry():
    import json

    from langchain_core.messages import HumanMessage

    from app.workspace.runtime.project_tool import project_location_issue

    device, project = str(uuid4()), str(uuid4())
    blocks = [{'type': 'text', 'text': '请在桌面新建 hello.py'}]
    payload = 'print(1)\n'
    digest = hashlib.sha256(payload.encode()).hexdigest()

    def check(*, first='desktop', failed_path='', first_error='storage_unavailable',
              create_path='hello.py', target_project=project, read_device=device,
              truncated=False, write_hash=digest, read_value=payload, denied=False, skip_read=False):
        messages = [HumanMessage(id='task', content=blocks)]

        def pair(name, args, result):
            key = str(len(messages))
            messages.append(AIMessage(content='', tool_calls=[dict(id=key, name=name, args=args)]))
            messages.append(ToolMessage(tool_call_id=key, content=json.dumps(result),
                                        status='error' if 'error' in result else 'success'))

        pair('project_locate', dict(device=device, location=first, path=failed_path),
             {'data': {'authorized': False}} if denied else {'error': first_error})
        pair('project_locate', dict(device=device, location='desktop', path='hello.py'),
             {'data': dict(authorized=True, project=project, path='hello.py')})
        file = dict(path=create_path, project=target_project)
        pair('project_file', dict(**file, device=device, operation='create', content=payload),
             {'data': dict(sha256=write_hash)})
        if not skip_read:
            pair('project_file', dict(**file, device=read_device, operation='read'),
                 {'data': dict(content=read_value, sha256=digest, first_line=1, truncated=truncated)})
        if denied:
            return project_location_issue(messages, 'task', blocks)
        messages.append(AIMessage(content='完成', id='end', response_metadata={'finish_reason': 'stop'}))
        return HarnessGraph.check_result({'messages': messages, 'todos': []})['outcome']['status']

    assert check() == 'completed'
    assert check(first='downloads') == check(failed_path='other.py') == 'failed'
    for name in ('not-hello.py', 'other/hello.py', 'other\\hello.py'):
        blocks[0]['text'] = '请在桌面新建 ' + name
        assert check() == 'failed'
    blocks[0]['text'] = '请在桌面新建 hello.py'
    assert check(skip_read=True) == 'failed'
    assert check(first_error='authorization_changed') == check(create_path='other.py') == 'failed'
    assert check(target_project=str(uuid4())) == check(read_device=str(uuid4())) == 'failed'
    assert check(write_hash='0'*64) == check(read_value='other') == check(truncated=True) == 'failed'
    # A different denied lookup + real delivery is neither proof of full success
    # nor safe grounds for telling the user to submit the write again.
    assert check(denied=True, first='absolute', failed_path='/other') == 'tool_result_incomplete'
    assert check(denied=True, first='absolute', failed_path='/other', write_hash='0'*64) == 'folder_not_authorized'


def test_collision_requires_exact_independent_read():
    import json

    target = dict(device=str(uuid4()), project=str(uuid4()), path="hello.py")
    value = "print(1)"

    def call(action, **params):
        return AIMessage(
            id=action,
            content="",
            tool_calls=[
                dict(
                    id=action,
                    name="project_file",
                    args={**target, "operation": action, **params},
                )
            ],
        )

    def result(changed=None, *, later=(), **extra):
        data = dict(
            content=value,
            first_line=1,
            truncated=False,
            sha256=hashlib.sha256(value.encode()).hexdigest(),
        )
        data.update(extra)
        messages = [
            call("create", content=value),
            ToolMessage(
                content='{"error":"file_exists"}', status="error", tool_call_id="create"
            ),
            call("read", **(changed or {})),
            ToolMessage(content=json.dumps({"data": data}), tool_call_id="read"),
            *later,
            AIMessage(
                content="完成", response_metadata={"finish_reason": "stop"}, id="final"
            ),
        ]
        return HarnessGraph.check_result({"messages": messages, "todos": []})[
            "outcome"
        ]["status"]

    assert result() == "completed"
    write = call('write', path='second.py', content='new')
    receipt = ToolMessage(content=json.dumps({'data': {'sha256': hashlib.sha256(b'new').hexdigest()}}), tool_call_id='write')
    assert result(later=[write, receipt]) == 'completed'
    assert result(later=[call('write', content='new'), receipt]) == 'failed'
    failure = ToolMessage(content='{"error":"content_conflict"}', status='error', tool_call_id='write')
    assert result(later=[write, failure]) == 'failed'
    for key in target:
        assert result({key: str(uuid4())}) == "failed"
    assert (
        result(truncated=True)
        == result(content="other")
        == result(sha256="0" * 64)
        == "failed"
    )


def test_collision_resolution_needs_exact_choice_receipt_and_readback():
    import json
    from langchain_core.messages import HumanMessage
    from app.workspace.runtime.project_tool import existing_file_check

    target = dict(device=str(uuid4()), project=str(uuid4()))
    def digest(text):
        return hashlib.sha256(text.encode()).hexdigest()

    def check(*, choice='另存为：B.py', path='B.py', receipt=None, truncated=False, approved=False):
        messages = []

        def pair(action, path, data, **args):
            call = dict(id=str(len(messages)), name='project_file', args=dict(target, operation=action, path=path, **args))
            messages.append(AIMessage(content='', tool_calls=[call]))
            messages.append(ToolMessage(content=json.dumps(data), tool_call_id=call['id'],
                                        status='error' if 'error' in data else 'success'))

        pair('create', 'A.py', {'error': 'file_exists'}, content='new')
        pair('read', 'A.py', {'data': dict(content='old', sha256=digest('old'), first_line=1, truncated=False)})
        messages[-1].additional_kwargs.update(consumed_approval_id=1, collision_input_id='input-1')
        messages.append(HumanMessage(id='input-1', content=[dict(type='text', text=choice)]))
        overwrite = path == 'A.py'
        pair('write' if overwrite else 'create', path, {'data': {'sha256': receipt or digest('new')}},
             content='new', **({'expected': digest('old')} if overwrite else {}))
        if approved:
            messages[-1].additional_kwargs['consumed_approval_id'] = 2
        pair('read', path, {'data': dict(content='new', sha256=digest('new'), first_line=1, truncated=truncated)})
        return existing_file_check(messages, 1)

    assert check() == check(choice='另存为 B.py') == 'match'
    assert check(path='C.py') == check(receipt=digest('old')) == check(truncated=True) == 'different'
    assert check(choice='申请覆盖', path='A.py') == 'different'
    assert check(choice='申请覆盖', path='A.py', approved=True) == 'match'


@pytest.mark.asyncio
async def test_library_and_manual_title_race(pg16, event_sessions, monkeypatch):
    sessions, refs, _ = event_sessions
    user = refs["user_id"]
    with pg16(sessions.kw["bind"].url.database) as conn:
        execute_device_fixture_sql(
            conn,
            (SQL / "review/AXIS_UX2__conversation_titles_candidate.sql").read_text(),
        )
    async with sessions() as db:
        chat = await add_conversations_s(ConversationCreate(title="新聊天"), user, db)
        for line in ("好的", "生成 hello.py", "已授权"):
            msg = await create_message(
                db,
                user_id=user,
                conversation_id=chat.id,
                role="user",
                content_blocks=[{"type": "text", "text": line}],
            )
        await db.commit()
        page = await browse_library(db, user, LibraryQuery(limit=1))
        assert page.items[0].title == "生成 hello.py" and page.next
        assert not any(
            c.id == chat.id
            for c in (
                await browse_library(db, user, LibraryQuery(after=page.next))
            ).items
        )
        found = await browse_library(db, user, LibraryQuery(query="HELLO.py"))
        assert (
            found.items[0].match_id != msg.id
            and found.items[0].snippet == "生成 hello.py"
        )
        assert not (
            await browse_library(db, user + 1000000, LibraryQuery(query="HELLO.py"))
        ).items
        claim = NameRequest(task_id=found.items[0].task_id, model_id=chat.model_id)
        monkeypatch.setattr(
            naming,
            "title_prompt",
            lambda *a: SimpleNamespace(estimated_input=200, max_output=64),
        )
        models = SimpleNamespace(
            get_entry=lambda key: SimpleNamespace(model=True, provider="fixture")
        )

        async def delayed(*_):
            async with sessions() as sibling:
                await update_conversations(
                    chat.id, user, ConversationUpdate(title="手动标题"), sibling
                )
            return AIMessage(
                content="智能命名", response_metadata={"finish_reason": "stop"}
            )

        monkeypatch.setattr(naming, "invoke_prepared", delayed)
        with pytest.raises(ChatRunError) as error:
            await naming.name_chat(db, user, chat.id, claim, models)
        assert error.value.code == "title_changed"
        assert (await browse_library(db, user, LibraryQuery(only_id=chat.id))).items[
            0
        ].title == "手动标题"
    await sessions.kw["bind"].dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("matches", [True, False])
async def test_file_collision_through_worker(control_case, monkeypatch, matches):
    from datetime import timedelta

    from test_agent_runs_migration import chat_request

    from app.core.agent_run_state import RunProtocol
    from app.harness.models.agent_run import AgentRun
    from app.harness.repositories.harness_checkpointer import open_harness_checkpointer
    from app.harness.runtime import harness_graph
    from app.harness.schemas.interaction import InteractionResponse
    from app.harness.services.harness_approvals import HarnessApprovals
    from app.llm.services.model_registry import ModelEntry, ModelRegistry
    from app.tools.runtime.agent_tools import ToolExecutor
    from app.tools.services.tool_registry import ToolRegistry
    from app.workspace.repositories.client_devices import bind_device
    from app.workspace.runtime.project_tool import project_tool
    from app.workspace.services.files import WorkspaceError

    scheduling, scope, conninfo, _, worker_for, _ = control_case
    approvals = scheduling.approvals = HarnessApprovals(scheduling)
    device = uuid4()
    target = dict(device=str(device), project=str(uuid4()), path="hello.py")
    async with scheduling.sessions.begin() as db:
        await bind_device(db, scope.user_id, device, bytes(range(32)), "Test Mac")
    run = await scheduling.submit(
        scope,
        chat_request("检查桌面的 hello.py"),
        kind="start",
        origin_device_id=device,
    )
    lease = timedelta(seconds=45)
    run = await scheduling.run_service.claim(
        scope, run.run_id, lease, protocol=RunProtocol.HARNESS
    )
    operations, turns = [], []

    async def request(packet):
        if packet["type"] == "projects":
            return [dict(device=str(device), project=target["project"], name="Desktop")]
        operations.append(packet["operation"])
        if packet["operation"] == "create":
            raise WorkspaceError("file_exists")
        content = "print(1)" if matches else "print(2)"
        return dict(
            content=content,
            first_line=1,
            truncated=False,
            sha256=hashlib.sha256(content.encode()).hexdigest(),
        )

    async def provider(*args, tools, **kwargs):
        n = len(turns)
        turns.append(args[4])
        if n < 2:
            params = (
                dict(operation="read")
                if n
                else dict(operation="create", content="print(1)")
            )
            return AIMessage(
                id=f"s{n}",
                content="",
                tool_calls=[
                    dict(name="project_file", args={**target, **params}, id=f"c{n}")
                ],
            )
        if n == 2:
            if not matches:
                assert '保留原件' in args[6][0].content
                assert not any(isinstance(tool, dict) and tool.get('name') == 'request_user_input' for tool in tools)
            return AIMessage(
                id="compose",
                content="",
                response_metadata={"compose": True, "finish_reason": "stop"},
            )
        assert not tools and kwargs["compose_source"] == "compose"
        return AIMessage(
            id="answer",
            content="未修改文件。",
            response_metadata={"finish_reason": "stop"},
        )

    monkeypatch.setattr(harness_graph, "invoke_harness_model", provider)
    desktop = SimpleNamespace(request=request)
    executor = ToolExecutor(
        ToolRegistry([project_tool(desktop)]),
        scheduling.sessions,
        approvals=approvals,
        projects=desktop,
    )
    async with open_harness_checkpointer(conninfo) as saver:
        worker = worker_for(saver, executor)
        worker.graph.models = ModelRegistry(
            [
                ModelEntry(
                    "qwen", "test", object(), provider="dashscope", supports_tools=True
                )
            ]
        )
        await worker.execute(scope, run, False)
        if not matches:
            (question,) = await approvals.list(scope, run.id)
            assert (
                question["kind"] == "input"
                and "另存" in question["payload"]["question"]
                and len(turns) == 2
            )
            await approvals.respond(
                scope,
                run.id,
                question["id"],
                InteractionResponse(
                    response_id=uuid4(),
                    request_hash=question["request_hash"],
                    decision="provide_input",
                    text="保留原件。",
                ),
            )
            resumed = await approvals.resume(scope, run.id, lease)
            await worker.execute(scope, resumed, True)
            assert (await approvals.list(scope, run.id))[0]["consumed"]
    assert operations == ["create", "read"] and turns.count("axis-final-answer") == 1
    async with scheduling.sessions() as db:
        saved = await db.get(AgentRun, run.id)
        assert saved.status == "completed"


@pytest.mark.asyncio
async def test_naming_permission_and_metering(pg16, event_sessions):
    import json

    import httpx
    from langchain_openai import ChatOpenAI

    from app.conversation.models.conversation_title import ConversationTitle
    from app.llm.services.model_registry import ModelEntry, ModelRegistry

    sessions, refs, _ = event_sessions
    user = refs["user_id"]
    seen = []

    def provider(request):
        seen.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "id": "local",
                "object": "chat.completion",
                "created": 1,
                "model": "fixture",
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "stop",
                        "message": {
                            "role": "assistant",
                            "content": "编写 Python 示例文件",
                        },
                    }
                ],
                "usage": {
                    "prompt_tokens": 82,
                    "completion_tokens": 15,
                    "total_tokens": 97,
                },
            },
        )

    async with (
        sessions() as db,
        httpx.AsyncClient(transport=httpx.MockTransport(provider)) as client,
    ):
        chat = await add_conversations_s(
            ConversationCreate(title="新的 AI 会话"), user, db
        )
        for text in ("写个 Python 示例文件", "第二条不应外发"):
            await create_message(
                db,
                user_id=user,
                conversation_id=chat.id,
                role="user",
                content_blocks=[{"type": "text", "text": text}],
            )
        await db.commit()
        page = await browse_library(db, user, LibraryQuery(only_id=chat.id))
        assert not page.naming_enabled and page.items[0].title == "写个 Python 示例文件"
        await db.commit()
        with pg16(sessions.kw["bind"].url.database) as conn:
            execute_device_fixture_sql(
                conn,
                (
                    SQL / "review/AXIS_UX2__conversation_titles_candidate.sql"
                ).read_text(),
            )
        model = ChatOpenAI(
            model="fixture",
            api_key="fixture",
            base_url="https://title.test/v1",
            max_retries=0,
            http_async_client=client,
            use_responses_api=False,
        )
        models = ModelRegistry(
            [ModelEntry(chat.model_id, "fixture", model, provider="dashscope")]
        )
        data = NameRequest(model_id=chat.model_id, task_id=page.items[0].task_id)
        with pytest.raises(ChatRunError) as error:
            await naming.name_chat(db, user, chat.id, data, models)
        assert error.value.code == "title_consent" and seen == []
        await db.rollback()
        data = data.model_copy(update={"confirmed": True})
        named = await naming.name_chat(db, user, chat.id, data, models)
        assert named["title"] == "编写 Python 示例文件"
        meta = await db.get(ConversationTitle, chat.id)
        assert meta.tokens == 97 and meta.attempts == 1 and meta.source == "ai"
        assert len(seen) == 1 and "tools" not in seen[0] and "第二条" not in str(seen)
        with pytest.raises(ChatRunError):
            await naming.name_chat(db, user, chat.id, data, models)
        assert len(seen) == 1
    await sessions.kw["bind"].dispose()


@pytest.mark.asyncio
async def test_worker_presence_is_scoped_to_election(event_sessions):
    from sqlalchemy import text
    from test_agent_runs_migration import chat_request

    from app.harness.repositories.agent_run_repository import RunScope
    from app.harness.services.agent_run_service import AgentRunService
    from app.harness.services.harness_events import WORKER_LOCK, HarnessEvents
    from app.harness.services.harness_scheduling import HarnessScheduling

    sessions, refs, dsn = event_sessions
    scope = RunScope(refs["user_id"], refs["conversation_id"])
    events = HarnessEvents(sessions, dsn, include_interactions=True)
    scheduling = HarnessScheduling(
        AgentRunService(sessions, events), validate=lambda *_: None
    )
    run = await scheduling.submit(scope, chat_request("test"), kind="start")
    assert (await events.inspection(scope, run.run_id))["observation"][
        "worker_missing"
    ] is True
    async with sessions.begin() as db:
        await db.execute(
            text("select pg_advisory_xact_lock(:key)"), {"key": WORKER_LOCK}
        )
        assert (await events.inspection(scope, run.run_id))["observation"][
            "worker_missing"
        ] is False
    await sessions.kw["bind"].dispose()


@pytest.mark.asyncio
async def test_actual_ledger_channel_and_answer_only_contract(
    event_sessions, monkeypatch
):
    from langchain_core.messages import HumanMessage
    from test_agent_runs_migration import chat_request, start_ledger_run

    from app.harness.runtime import harness_model_execution as execution
    from app.harness.services.chat_request_fingerprint import (
        build_chat_request_fingerprint,
        recover_chat_request,
    )
    from app.harness.services.harness_events import HarnessEvents
    from app.harness.services.run_execution_service import RunExecutionService
    from app.llm.services.model_registry import ModelEntry

    sessions, refs, dsn = event_sessions
    scope, run = await start_ledger_run(sessions, refs)
    events = HarnessEvents(sessions, dsn)
    ledger = RunExecutionService(sessions, events=events)
    route_id = str(uuid4())
    choice = {
        "id": "authorized",
        "name": "project_file",
        "args": {"operation": "read", "path": "not-in-events", "project": route_id},
    }
    replies = [
        AIMessage(content="[[progress]]我先检查一下目标文件。", tool_calls=[choice]),
        AIMessage(content="[[answer]]不应再执行", tool_calls=[choice]),
        AIMessage(content="[[answer]]已写入", response_metadata={"finish_reason": "stop"}),
        AIMessage(
            content=f"[[answer]]正式答复 {route_id}（{route_id[:9]}…）", response_metadata={"finish_reason": "stop"}
        ),
    ]

    async def provider(*_):
        return replies.pop(0)

    monkeypatch.setattr(execution, "invoke_prepared", provider)
    monkeypatch.setattr(
        execution,
        "prepare_model_request",
        lambda *a, **kw: SimpleNamespace(estimated_input=16, max_output=128),
    )
    entry = ModelEntry(
        run.model_id,
        "fixture",
        SimpleNamespace(max_retries=0),
        provider="deepseek",
        supports_tools=True,
    )

    async def invoke(anchor, **kwargs):
        return await execution.invoke_harness_model(
            ledger,
            scope,
            run.id,
            run.generation,
            anchor,
            entry,
            [HumanMessage("fixture")],
            private_refs=(route_id,),
            **kwargs,
        )

    first = await invoke("first", tools=["fixture"])
    assert first.content == "" and len(first.tool_calls) == 1
    assert first.tool_calls[0]['args']['project'] == route_id
    assert execution.public_preview('答复 ' + route_id[:18], (), (route_id,)) == '答复 '
    assert execution.public_preview('答复 ' + route_id, (), (route_id,)) == '答复 [内部编号]'
    with pytest.raises(ChatRunError) as failure:
        await invoke("mixed", tools=["fixture"])
    assert failure.value.code == "mixed_answer_and_tools"
    assert not (await invoke('unverified', tools=['fixture'], withhold_answer=True)).content
    for _ in range(2):
        assert (await invoke("final", compose_source=first.id)).content == "正式答复 [内部编号]（[内部编号]）"
    with pytest.raises(ChatRunError):
        await invoke("final", compose_source="different-anchor")
    page = await events._page(scope, run.id, 0)
    assert [e["data"].get("progress") for e in page if e["data"].get("progress")] == [
        "我先检查一下目标文件。"
    ]
    assert "not-in-events" not in str(page) and "正式答复" not in str(page)
    data = chat_request("test").model_copy(update={"answer_only": True})
    digest = build_chat_request_fingerprint(data, model_id=run.model_id)
    assert digest != build_chat_request_fingerprint(
        data.model_copy(update={"answer_only": False}), model_id=run.model_id
    )
    assert recover_chat_request(
        model_id=run.model_id,
        request_id=data.client_request_id,
        content_blocks=data.model_dump(mode="json")["content_blocks"],
        fingerprint=digest,
    ).answer_only
    await sessions.kw["bind"].dispose()


@pytest.mark.asyncio
async def test_empty_rollback_and_no_title_calls_without_schema(pg16, event_sessions):
    from app.conversation.repositories.chat_library import naming_available

    sessions, refs, _ = event_sessions
    with pg16(sessions.kw["bind"].url.database) as conn:
        for suffix in ("candidate", "empty_rollback"):
            execute_device_fixture_sql(
                conn,
                (
                    SQL / f"review/AXIS_UX2__conversation_titles_{suffix}.sql"
                ).read_text(),
            )
            if suffix == "candidate":
                rows = conn.execute("""SELECT col_description(attrelid,attnum) FROM pg_attribute
                   WHERE attrelid='agent.conversation_titles'::regclass AND attnum>0 AND NOT attisdropped""").fetchall()
                assert len(rows) == 6 and all(row[0] for row in rows)
    async with sessions() as db:
        assert not await naming_available(db)
        with pytest.raises(ChatRunError) as exc:
            await naming.name_chat(
                db,
                refs["user_id"],
                refs["conversation_id"],
                NameRequest(task_id=1, model_id="qwen"),
                None,
            )
        assert exc.value.code == "naming_unavailable"
    await sessions.kw["bind"].dispose()
