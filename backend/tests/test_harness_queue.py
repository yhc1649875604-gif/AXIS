"""P2.01 Queue behavior with real PostgreSQL transactions and the existing Run service."""

import asyncio
from datetime import timedelta
from uuid import uuid4

import pytest
import pytest_asyncio

from sqlalchemy import func, select
from test_agent_runs_migration import (
    SQL,
    chat_request,
    execute_harness_fixture_sql,
    event_sessions,
    ledger_sessions,
    pg16,
    run_sessions,
)

from app.core.agent_run_state import AgentRunStatus as Status, RunProtocol
from app.core.exceptions import ChatRunError
from app.harness.models.agent_run import AgentRun
from app.conversation.models.conversation import Conversation
from app.conversation.models.message import Message
from app.harness.models.run_request import RunRequest
from app.auth.models.user import User
from app.harness.repositories.agent_run_repository import RunScope
from app.conversation.repositories.message_repository import list_recent_messages
from app.harness.services.agent_run_service import AgentRunService
from app.harness.services.harness_scheduling import HarnessScheduling


@pytest_asyncio.fixture
async def schedule(pg16, event_sessions):
    sessions, refs, _ = event_sessions
    engine = sessions.kw["bind"]
    try:
        yield HarnessScheduling(AgentRunService(sessions), validate=lambda *_: None), refs
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_queue_start_idempotency_concurrency_and_history_order(schedule):
    scheduler, refs = schedule
    scope = RunScope(refs["user_id"], refs["conversation_id"])
    first = await scheduler.submit(scope, chat_request("A"), kind="start")
    first_run = await scheduler.run_service.claim(scope, first.run_id, timedelta(seconds=30), protocol=RunProtocol.HARNESS)
    assert (await scheduler.run_service.active_harness_run(scope)).run_id == first.run_id
    from app.core.exceptions import ConversationNotFoundError
    with pytest.raises(ConversationNotFoundError):
        await scheduler.run_service.active_harness_run(RunScope(refs['other_id'], scope.conversation_id))
    with pytest.raises(ConversationNotFoundError):
        await scheduler.list_queue(RunScope(refs['other_id'], scope.conversation_id))
    queued_request = chat_request("B").model_copy(update={"planning_mode": "required"})
    one, two = await asyncio.gather(*(
        scheduler.submit(scope, queued_request, kind="queue") for _ in range(2)
    ))
    assert one == two and one.run_id is None
    assert await scheduler.submit(scope, queued_request, kind="start") == one
    with pytest.raises(ChatRunError) as conflicting:
        await scheduler.submit(scope, chat_request("changed", key=queued_request.client_request_id), kind="start")
    assert conflicting.value.code == "request_conflict"
    with pytest.raises(ChatRunError) as busy:
        await scheduler.submit(scope, chat_request("new direct request"), kind="start")
    assert busy.value.code == "conversation_busy"
    cancelled_request = chat_request("cancelled queue")
    await scheduler.submit(scope, cancelled_request, kind="queue")
    assert (await scheduler.query_queue(scope, cancelled_request.client_request_id, cancel=True)).status == "cancelled"

    queue = await scheduler.list_queue(scope)
    assert [(row.client_request_id, row.status) for row in queue] == [(queued_request.client_request_id, 'pending'), (cancelled_request.client_request_id, 'cancelled')]
    candidate, = await scheduler.queue_candidates()
    assert await scheduler.promote(candidate) is None
    async with scheduler.sessions.begin() as db:
        assert await db.scalar(select(func.count()).select_from(AgentRun)) == 1
        assert (await db.get(RunRequest, candidate.id)).eligible_since is None
        visible, _ = await list_recent_messages(db, user_id=scope.user_id, conversation_id=scope.conversation_id, harness=True)
        assert candidate.message_id not in {message.id for message in visible}

    final_a = await scheduler.run_service.complete(
        scope, first.run_id, first_run.generation, [{"type": "text", "text": "reply to A"}],
        protocol=RunProtocol.HARNESS, result_completeness="complete",
    )
    assert candidate.message_id < final_a.assistant_message_id
    # A fresh service has no in-memory state from either admission or Run A.
    restarted = HarnessScheduling(AgentRunService(scheduler.sessions), validate=lambda *_: None)
    promoted = await asyncio.gather(restarted.promote(candidate), restarted.promote(candidate))
    second, = [run for run in promoted if run is not None]
    assert second.user_message_id == candidate.message_id
    assert (await restarted.query_queue(scope, queued_request.client_request_id)).run_id == second.id
    assert (await restarted.submit(scope, queued_request, kind="start")).run_id == second.id
    await scheduler.run_service.claim(scope, second.id, timedelta(seconds=30), protocol=RunProtocol.HARNESS)
    async with scheduler.sessions.begin() as db:
        from app.harness.services.chat_request_fingerprint import recover_chat_request

        message = await db.get(Message, second.user_message_id)
        restored = recover_chat_request(model_id=second.model_id, request_id=second.client_request_id,
            content_blocks=message.content_blocks, fingerprint=second.request_fingerprint, rag_scope=second.rag_scope)
        assert restored.planning_mode == "required"
        visible, _ = await list_recent_messages(db, user_id=scope.user_id, conversation_id=scope.conversation_id, harness=True)
        assert [row.id for row in visible][-3:] == [first.user_message_id, final_a.assistant_message_id, candidate.message_id]
        previous, _ = await list_recent_messages(
            db, user_id=scope.user_id, conversation_id=scope.conversation_id, before_id=candidate.message_id, harness=True,
        )
        assert [row.id for row in previous][-2:] == [first.user_message_id, final_a.assistant_message_id]
        assert await db.scalar(select(func.count()).select_from(AgentRun)) == 2
        assert await db.scalar(select(func.count()).select_from(Message).where(Message.id == candidate.message_id)) == 1


@pytest.mark.asyncio
async def test_queue_default_limits_and_independent_fifo(schedule):
    scheduler, refs = schedule
    first_scope = RunScope(refs["user_id"], refs["conversation_id"])
    second_scope = RunScope(refs["other_id"], refs["other_conversation_id"])
    await scheduler.submit(first_scope, chat_request("waiting predecessor"), kind="start")
    async with scheduler.sessions.begin() as db:
        third_user = User(username=f"p2_{uuid4().hex[:15]}", password_hash="synthetic")
        db.add(third_user)
        await db.flush()
        third = Conversation(user_id=third_user.id, title="synthetic")
        db.add(third)
        await db.flush()
        third_scope = RunScope(third_user.id, third.id)
    for i in range(20):
        await scheduler.submit(first_scope, chat_request(f"first {i}"), kind="queue")
    with pytest.raises(ChatRunError) as per_user:
        await scheduler.submit(first_scope, chat_request("21st request"), kind="queue")
    assert per_user.value.code == "queue_capacity_exhausted"
    for i in range(20):
        await scheduler.submit(second_scope, chat_request(f"second {i}"), kind="queue")
    with pytest.raises(ChatRunError) as platform:
        await scheduler.submit(third_scope, chat_request("41st request"), kind="queue")
    assert platform.value.code == "queue_capacity_exhausted"
    candidates = await scheduler.queue_candidates()
    assert len(candidates) == 40
    assert all(candidate.conversation_id == first_scope.conversation_id for candidate in candidates[:20])
    assert await scheduler.promote(candidates[0]) is None
    assert await scheduler.promote(candidates[21]) is None
    eligible = await scheduler.promote(candidates[20])
    assert eligible is not None and eligible.conversation_id == second_scope.conversation_id
    assert len(await scheduler.queue_candidates()) == 39
    assert (await scheduler.submit(third_scope, chat_request("now admissible"), kind="queue")).status == "pending"


@pytest.mark.asyncio
async def test_queue_resource_wait_is_bounded_without_consuming_the_request(schedule):
    scheduler, refs = schedule
    scope = RunScope(refs["user_id"], refs["conversation_id"])
    async with scheduler.sessions.begin() as db:
        conversations = [Conversation(user_id=scope.user_id, title="fixture") for _ in range(3)]
        db.add_all(conversations)
        await db.flush()
        running_scopes = [RunScope(scope.user_id, row.id) for row in conversations]

    async def claim(other_scope):
        admitted = await scheduler.submit(other_scope, chat_request("independent"), kind="start")
        return await scheduler.run_service.claim(
            other_scope, admitted.run_id, timedelta(seconds=30), protocol=RunProtocol.HARNESS,
        )

    claims = await asyncio.gather(*(claim(other_scope) for other_scope in running_scopes))
    assert len([run for run in claims if run is not None]) == 2
    queued = chat_request("waiting for a real slot")
    assert (await scheduler.submit(scope, queued, kind="queue")).run_id is None
    candidate, = await scheduler.queue_candidates()
    assert await scheduler.promote(candidate) is None
    async with scheduler.sessions.begin() as db:
        row = await db.get(RunRequest, candidate.id)
        assert row.status == "pending" and row.eligible_since is not None
        earlier = await db.scalar(select(func.clock_timestamp() - timedelta(minutes=11)))
        row.received_at = row.eligible_since = earlier
    assert await scheduler.promote(candidate) is None
    timed_out = await scheduler.query_queue(scope, queued.client_request_id)
    assert (timed_out.status, timed_out.run_id, timed_out.error_code) == (
        "timed_out", None, "resource_wait_timeout",
    )
    async with scheduler.sessions.begin() as db:
        rows, _ = await list_recent_messages(db, user_id=scope.user_id, conversation_id=scope.conversation_id, harness=True)
        assert candidate.message_id not in {row.id for row in rows}
