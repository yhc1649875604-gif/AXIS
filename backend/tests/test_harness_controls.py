"""P2.01 checkpoint and control integration on PostgreSQL, with a controlled model."""

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest
import pytest_asyncio
from langchain_core.messages import AIMessage, ToolMessage
from sqlalchemy import func, select, update
from test_agent_runs_migration import (
    SQL,
    chat_request,
    event_sessions,
    execute_harness_fixture_sql,
    ledger_sessions,
    pg16,
    run_sessions,
)

from app.core.agent_run_state import AgentRunStatus as Status, RunProtocol
from app.core.chat_context_policy import MemoryPolicy
from app.core.exceptions import ChatRunError
from app.harness.models.agent_run import AgentRun
from app.harness.models.run_request import RunRequest
from app.harness.models.run_execution import RunExecution
from app.harness.runtime import harness_graph
from app.harness.repositories.harness_checkpointer import open_harness_checkpointer
from app.harness.repositories.agent_run_repository import RunScope
from app.harness.schemas.chat_request import RunRetryRequest
from app.harness.services.agent_run_service import AgentRunService
from app.conversation.services.chat_context_service import ChatContextService
from app.harness.services.harness_events import HarnessEvents
from app.harness.services.harness_scheduling import HarnessScheduling
from app.llm.services.model_registry import ModelEntry, ModelRegistry
from app.harness.services.run_execution_service import ExecutionOutcome, ExecutionRequest, RunExecutionService
from app.harness.workers.harness_worker import HarnessWorker


class Election:
    closed = broken = False

    async def execute(self, _):
        return None


class TextMedia:
    async def adapt(self, _, blocks):
        return " ".join(block["text"] for block in blocks)


class AfterSteerCheckpoint(RuntimeError):
    pass


@pytest_asyncio.fixture
async def control_case(pg16, event_sessions, monkeypatch):
    sessions, refs, conninfo = event_sessions
    engine = sessions.kw["bind"]
    assert engine.url.database.startswith("runtime_")
    model_calls = []

    async def response(*args, **kwargs):
        messages = args[6]
        model_calls.append([message.content for message in messages])
        return AIMessage(
            id=f"reply-{len(model_calls)}", content="synthetic response",
            response_metadata={"finish_reason": "stop"},
        )

    monkeypatch.setattr(harness_graph, "invoke_harness_model", response)
    runs = AgentRunService(sessions, HarnessEvents(sessions, conninfo))
    requests = HarnessScheduling(runs, validate=lambda *_: None)
    scope = RunScope(refs["user_id"], refs["conversation_id"])
    models = ModelRegistry([ModelEntry("qwen", "fixture", object(), provider="dashscope")])
    history = ChatContextService(
        runs, summaries=False, get_summary_model=None, get_budget=models.get_budget,
        policy=MemoryPolicy(), scheduled=True,
    )
    ledger = RunExecutionService(sessions, events=runs.events)
    ledger.start_guard = requests.ensure_operation_allowed

    def make_worker(saver, tools=None, *, skills=None):
        graph = harness_graph.HarnessGraph(
            saver, models=models, ledger=ledger, tools=tools or SimpleNamespace(), history=history,
            media=TextMedia(), requests=requests, skills=skills,
        )
        return HarnessWorker(SimpleNamespace(runs=runs, requests=requests, events=runs.events), graph, Election())

    try:
        yield requests, scope, conninfo, model_calls, make_worker, ledger
    finally:
        await engine.dispose()


async def start(requests, scope):
    accepted = await requests.submit(scope, chat_request("A"), kind="start")
    return await requests.run_service.claim(scope, accepted.run_id, timedelta(seconds=30), protocol=RunProtocol.HARNESS)


@pytest.mark.asyncio
async def test_cancel_before_claim_needs_no_worker_and_preserves_queue(control_case):
    requests, scope, _, model_calls, _, _ = control_case
    first = await requests.submit(scope, chat_request('A'), kind='start')
    queued = await requests.submit(scope, chat_request('B'), kind='queue')
    key = uuid4()
    result = await requests.register_control(scope, first.run_id, key, 'cancel')
    assert result.status == 'applied'
    assert await requests.register_control(scope, first.run_id, key, 'cancel') == result
    assert await requests.query_control(scope, first.run_id, key) == result
    current = await requests.run_service.query(scope, run_id=first.run_id)
    assert current.status == 'cancelled' and not current.cancellation_pending
    assert await requests.run_service.claim(scope, first.run_id, timedelta(seconds=30), protocol=RunProtocol.HARNESS) is None
    assert (await requests.query_queue(scope, queued.client_request_id)).status == 'pending'
    assert not model_calls
    # The opposite ordering must still wait for the owner even before its first tool call.
    candidate, = await requests.queue_candidates()
    next_run = await requests.promote(candidate)
    claimed = await requests.run_service.claim(scope, next_run.id, timedelta(seconds=30), protocol=RunProtocol.HARNESS)
    stop = await requests.register_control(scope, claimed.id, uuid4(), 'cancel')
    assert stop.status == 'pending'
    assert (await requests.run_service.query(scope, run_id=claimed.id)).cancellation_pending
    assert await requests.apply_stop(scope, claimed.id, claimed.generation, parked=True)


@pytest.mark.asyncio
async def test_steer_checkpoint_replay_and_finalize_race(control_case, monkeypatch):
    requests, scope, conninfo, model_calls, make_worker, _ = control_case
    run = await start(requests, scope)
    first_steer = chat_request("first steer")
    second_steer = chat_request("second steer")
    for request in (first_steer, second_steer):
        assert (await requests.steer(scope, run.id, request)).status == "pending"
    original = requests.safe_inputs

    async def fail_before_ack(scope, run_id, generation, cursor):
        if cursor:
            raise AfterSteerCheckpoint
        return await original(scope, run_id, generation, cursor)

    monkeypatch.setattr(requests, "safe_inputs", fail_before_ack)
    async with open_harness_checkpointer(conninfo) as saver:
        worker = make_worker(saver)
        with pytest.raises(AfterSteerCheckpoint):
            await worker.execute(scope, run, False)
        stored = await worker.graph.graph.aget_state({"configurable": {"thread_id": str(run.id)}})
        assert stored.values["steer_cursor"] > 0
        assert len(stored.values["task_message_ids"]) == 3
        assert len({m.id for m in stored.values["messages"]}) == 3
    async with requests.sessions.begin() as db:
        states = (await db.scalars(select(RunRequest.status).where(RunRequest.run_id == run.id))).all()
        assert states == ["pending", "pending"]
        await db.execute(update(AgentRun).where(AgentRun.id == run.id).values(lease_expires_at=func.clock_timestamp()))
    assert not model_calls
    monkeypatch.setattr(requests, "safe_inputs", original)
    async with open_harness_checkpointer(conninfo) as saver:
        worker = make_worker(saver)
        recovered = await worker.resume_claim(scope, run)
        assert recovered is not None and recovered.generation == run.generation + 1
        finalizer = worker.finalize
        late = chat_request("late steer")
        first_finalization = True

        async def race_finalize(scope, run, state):
            nonlocal first_finalization
            if first_finalization:
                first_finalization = False
                assert (await requests.steer(scope, run.id, late)).status == "pending"
            await finalizer(scope, run, state)

        monkeypatch.setattr(worker, "finalize", race_finalize)
        await worker.execute(scope, recovered, True)
        stored = await worker.graph.graph.aget_state({"configurable": {"thread_id": str(run.id)}})
        assert len(stored.values["task_message_ids"]) == 4
    assert len(model_calls) == 2
    assert model_calls[0][-3:] == ["A", "first steer", "second steer"]
    assert model_calls[1].count("first steer") == model_calls[1].count("second steer") == 1
    assert model_calls[1][-1] == "late steer"
    assert (await requests.run_service.query(scope, run_id=run.id)).status == Status.COMPLETED
    assert (await requests.steer(scope, run.id, late)).status == "applied"
    with pytest.raises(ChatRunError) as exc:
        await requests.steer(scope, run.id, chat_request("too late"))
    assert exc.value.code == "run_already_finished"


@pytest.mark.asyncio
async def test_pause_long_wait_resume_and_unknown_cancel(control_case):
    requests, scope, conninfo, model_calls, make_worker, ledger = control_case
    run = await start(requests, scope)
    pause_id = uuid4()
    assert (await requests.register_control(scope, run.id, pause_id, "pause")).status == "pending"
    assert (await requests.query_control(scope, run.id, pause_id)).status == "pending"
    async with open_harness_checkpointer(conninfo) as saver:
        worker = make_worker(saver)
        await worker.execute(scope, run, False)
    assert (await requests.run_service.query(scope, run_id=run.id)).status == Status.PAUSED
    assert (await requests.register_control(scope, run.id, pause_id, "pause")).status == "applied"
    assert (await requests.query_control(scope, run.id, pause_id)).status == "applied"
    assert not model_calls
    queued = chat_request("waits for predecessor")
    await requests.submit(scope, queued, kind="queue")
    candidate, = await requests.queue_candidates()
    async with requests.sessions.begin() as db:
        await db.execute(update(RunRequest).where(RunRequest.id == candidate.id).values(
            received_at=func.clock_timestamp() - timedelta(hours=2),
        ))
    assert await requests.promote(candidate) is None
    assert (await requests.query_queue(scope, queued.client_request_id)).status == "pending"
    resume_id = uuid4()
    assert (await requests.register_control(scope, run.id, resume_id, "resume")).status == "pending"
    async with requests.sessions.begin() as db:
        await db.execute(update(AgentRun).where(AgentRun.id == run.id).values(
            created_at=func.clock_timestamp() - timedelta(hours=2),
        ))
    resumed = await requests.resume_paused(scope, run.id, timedelta(seconds=30))
    assert resumed.generation == run.generation + 1
    async with open_harness_checkpointer(conninfo) as saver:
        worker = make_worker(saver)
        await worker.execute(scope, resumed, True)
    assert len(model_calls) == 1
    assert (await requests.run_service.query(scope, run_id=run.id)).status == Status.COMPLETED
    candidate, = await requests.queue_candidates()
    promoted = await requests.promote(candidate)
    active = await requests.run_service.claim(scope, promoted.id, timedelta(seconds=30), protocol=RunProtocol.HARNESS)
    model = ExecutionRequest(scope, active.id, active.generation, "model", "synthetic", "qwen", reserved_tokens=300)
    occupied = await ledger.reserve(model)
    assert occupied.granted
    await ledger.settle(model, occupied.row, ExecutionOutcome("unknown", code="operation_timeout"))
    cancel_id = uuid4()
    assert (await requests.register_control(scope, active.id, cancel_id, "cancel")).status == "pending"
    assert not await requests.apply_stop(scope, active.id, active.generation, parked=True)
    retained = await requests.run_service.query(scope, run_id=active.id)
    assert retained.status == Status.RUNNING and retained.error_code == "execution_reconciliation_required"
    assert (await requests.register_control(scope, active.id, cancel_id, "cancel")).status == "pending"


@pytest.mark.asyncio
@pytest.mark.parametrize("retry_first", [False, True])
async def test_pause_in_tool_batch_preserves_pairing_and_success(control_case, monkeypatch, retry_first):
    requests, scope, conninfo, _, make_worker, ledger = control_case
    run = await start(requests, scope)
    pause_id = uuid4()
    model_inputs = []
    dispatched = []

    async def model(*args, **kwargs):
        messages = args[6]
        model_inputs.append(messages)
        if len(model_inputs) == 1:
            return AIMessage(id="synthetic-call-group", content="", tool_calls=[
                {"id": name, "name": name, "args": {}} for name in ("first", "second")
            ])
        return AIMessage(id="paired-reply", content="reply", response_metadata={"finish_reason": "stop"})

    async def run_tool(ledger, _access, *, run_id, generation, message_id, call_id, name, arguments):
        spec = ExecutionRequest(scope, run_id, generation, "tool", message_id, name, call_id)
        if name == "second" and not first_completed.is_set():
            await first_completed.wait()

        async def operation(row):
            dispatched.append(name)
            if retry_first and name == "first" and row.attempt == 1:
                assert (await requests.register_control(scope, run.id, pause_id, "pause")).status == "pending"
                first_completed.set()
                return ExecutionOutcome("failed", code="safe_retry")
            return ExecutionOutcome("succeeded", result={"value": name})

        row = await ledger.execute(spec, operation)
        if name == "first" and not first_completed.is_set():
            assert (await requests.register_control(scope, run.id, pause_id, "pause")).status == "pending"
            first_completed.set()
        return row.result

    first_completed = asyncio.Event()
    monkeypatch.setattr(harness_graph, "invoke_harness_model", model)
    tools = SimpleNamespace(run_harness=run_tool)
    async with open_harness_checkpointer(conninfo) as saver:
        worker = make_worker(saver, tools)
        await worker.execute(scope, run, False)
        snapshot = await worker.graph.graph.aget_state({"configurable": {"thread_id": str(run.id)}})
        assert snapshot.next == ("tools",)
        assert not any(isinstance(message, ToolMessage) for message in snapshot.values["messages"])
    assert dispatched == ["first"]
    assert (await requests.run_service.query(scope, run_id=run.id)).status == Status.PAUSED
    if retry_first:
        async with ledger.sessions() as db:
            original = await db.scalar(select(RunExecution).where(RunExecution.run_id == run.id))
        assert original.status == "failed" and original.error_code == "safe_retry"
        control = RunRetryRequest(client_request_id=uuid4(), execution_id=original.execution_id, attempt=1)
        with pytest.raises(ChatRunError) as wrong:
            await requests.retry(scope, run.id, control.model_copy(update={"execution_id": uuid4()}))
        assert wrong.value.code == "execution_not_retryable"
        assert (await requests.retry(scope, run.id, control)).status == "pending"
        assert (await requests.retry(scope, run.id, control)).status == "pending"
    else:
        assert (await requests.register_control(scope, run.id, uuid4(), "resume")).status == "pending"
    resumed = await requests.resume_paused(scope, run.id, timedelta(seconds=30))
    async with open_harness_checkpointer(conninfo) as saver:
        await make_worker(saver, tools).execute(scope, resumed, True)
    assert dispatched[:1] == ["first"]
    assert dispatched.count("first") == (2 if retry_first else 1)
    assert dispatched.count("second") == 1
    assert [message.tool_call_id for message in model_inputs[-1] if isinstance(message, ToolMessage)] == ["first", "second"]
    async with ledger.sessions() as db:
        rows = (await db.scalars(select(RunExecution).where(RunExecution.run_id == run.id))).all()
        assert len(rows) == (3 if retry_first else 2)
        assert sorted(row.operation for row in rows if row.status == "succeeded") == ["first", "second"]
        if retry_first:
            retried, = [row for row in rows if row.attempt == 2]
            assert retried.execution_id == original.execution_id and retried.status == "succeeded"
            assert (await requests.retry(scope, run.id, control)).status == "applied"
    assert (await requests.run_service.query(scope, run_id=run.id)).status == Status.COMPLETED


@pytest.mark.asyncio
async def test_legacy_rag_scope_run_cannot_be_resumed_or_auto_recovered(control_case):
    requests, scope, _conninfo, _model_calls, _make_worker, _ledger = control_case
    run = await start(requests, scope)
    async with requests.sessions.begin() as db:
        row = await db.get(AgentRun, run.id)
        row.rag_scope = {"mode": "off", "knowledge_base_ids": []}
        row.status = Status.PAUSED
        row.lease_expires_at = None

    with pytest.raises(ChatRunError) as error:
        await requests.register_control(scope, run.id, uuid4(), "resume")
    assert error.value.code == "legacy_rag_scope_not_resumable"

    async with requests.sessions.begin() as db:
        row = await db.get(AgentRun, run.id)
        row.status = Status.RUNNING
        row.lease_expires_at = datetime.now(timezone.utc) - timedelta(seconds=60)

    worker = object.__new__(HarnessWorker)
    worker.sessions = requests.sessions
    worker.approvals = None
    worker.publication = None
    candidates = await worker.candidates()
    assert run.id not in {candidate.id for candidate in candidates}
