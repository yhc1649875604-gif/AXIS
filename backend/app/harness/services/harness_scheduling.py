"""Reliable Harness requests, using the existing conversation and admission locks."""

from datetime import timedelta
from hashlib import sha256
from typing import Literal
from uuid import UUID

from sqlalchemy import func, select, update

from app.core.agent_run_state import AgentRunStatus as Status, RunProtocol
from app.core.asset_errors import AssetNotFoundError
from app.core.exceptions import ChatRunError, ConversationNotFoundError
from app.harness.models.agent_run import AgentRun
from app.conversation.models.message import Message
from app.harness.models.run_execution import RunExecution
from app.harness.models.run_request import RunRequest
from app.harness.repositories import agent_run_repository as runs
from app.harness.repositories.agent_run_repository import RunScope
from app.conversation.repositories.message_repository import create_message
from app.conversation.repositories.user_memory_repository import reception_generation
from app.conversation.services.user_memory_service import require_memory_generation
from app.harness.schemas.chat_response import QueueRequestResponse, RunControlResponse
from app.conversation.repositories.conversation_repository import require_owner
from app.harness.services.agent_run_service import latest_public_reply, view
from app.harness.services.chat_request_fingerprint import build_chat_request_fingerprint, recover_chat_request, with_default_rag_scope
from app.conversation.services.content_block_service import prepare_user_content_blocks
from app.harness.services.run_execution_service import safe_retry_allowed, tree_executions

MAX_USER_QUEUED = 20
MAX_PLATFORM_QUEUED = 40
QUEUE_WAIT = timedelta(seconds=600)
STOP_KINDS = ("cancel", "pause")
BLOCKING_KINDS = (*STOP_KINDS, "steer")


def request_scope(scope: RunScope):
    return RunRequest.user_id == scope.user_id, RunRequest.conversation_id == scope.conversation_id


def pending_queue():
    return RunRequest.kind == "queue", RunRequest.status == "pending"


def queue_view(row: RunRequest) -> QueueRequestResponse:
    return QueueRequestResponse(
        conversation_id=row.conversation_id,
        client_request_id=row.client_request_id,
        run_id=row.run_id,
        status=row.status,
        error_code=row.error_code,
    )


class HarnessScheduling:
    def __init__(self, run_service, *, validate):
        self.run_service = run_service
        self.sessions = run_service.sessions
        self.events = run_service.events
        self.validate = validate
        self.approvals = None

    async def checked_blocks(self, db, scope, request, model_id):
        self.validate(model_id, request)
        try:
            return await prepare_user_content_blocks(db, user_id=scope.user_id, request=request)
        except AssetNotFoundError:
            raise ChatRunError("asset_unavailable", "附件不存在或不可访问", 404) from None

    async def create_run(self, db, scope, *, request_id, message_id, fingerprint, model_id, memory_generation=None, rag_scope=None):
        run = await runs.create_run(
            db,
            scope,
            user_message_id=message_id,
            request_id=request_id,
            fingerprint=fingerprint,
            model_id=model_id,
            protocol=RunProtocol.HARNESS,
            memory_generation=memory_generation,
            rag_scope=rag_scope,
        )
        if self.events is not None:
            await self.events.observe(db, scope, run.id, run.generation)
        return run

    async def submit(self, scope, request, *, kind: Literal["start", "queue"], origin_device_id=None):
        if request.answer_only and (kind != 'start' or request.planning_mode != 'auto'):
            raise ChatRunError('invalid_answer_mode', '只读回答不能用于排队或规划', 422)
        async with self.sessions.begin() as db:
            memory_generation = await reception_generation(db, scope.user_id)
            conversation = await require_owner(db, scope, lock=True)
            recorded = await runs.get_run(db, scope, request_id=request.client_request_id)
            if recorded is not None:
                if recorded.protocol_version != RunProtocol.HARNESS:
                    raise ChatRunError("request_protocol_conflict", "请求已由其他运行协议登记")
                response, _ = await self.run_service._replay(db, recorded, request)
                return response
            request_row = await db.scalar(
                select(RunRequest).where(*request_scope(scope), RunRequest.client_request_id == request.client_request_id)
            )
            if request_row is not None:
                if request_row.rag_scope is not None:
                    if request_row.rag_scope.get("mode") != "auto":
                        raise ChatRunError(
                            "legacy_rag_scope_not_resumable",
                            "旧版知识库范围排队任务不能继续，请重新发送任务。",
                            409,
                        )
                    request = with_default_rag_scope(request)
                if (
                    request_row.kind != "queue"
                    or (request.model_id is not None and request.model_id != request_row.queue_model_id)
                    or request_row.request_fingerprint != build_chat_request_fingerprint(
                        request, model_id=request_row.queue_model_id
                    )
                ):
                    raise ChatRunError("request_conflict", "同一请求 ID 已用于其他内容或操作")
                return queue_view(request_row)
            model_id = conversation.model_id
            if request.model_id is not None and request.model_id != model_id:
                raise ChatRunError("model_changed", "会话模型已切换，请刷新后发送")
            request = with_default_rag_scope(request)
            rag_scope = request.rag_scope.model_dump(mode="json")
            blocks = await self.checked_blocks(db, scope, request, model_id)
            fingerprint = build_chat_request_fingerprint(request, model_id=model_id)
            await runs.lock_run_admission(db)
            if kind == "queue":
                platform, user = (await db.execute(
                    select(func.count(), func.count().filter(RunRequest.user_id == scope.user_id))
                    .select_from(RunRequest).where(*pending_queue())
                )).one()
                if platform >= MAX_PLATFORM_QUEUED or user >= MAX_USER_QUEUED:
                    raise ChatRunError("queue_capacity_exhausted", "排队请求已达到上限", 429)
            else:
                if await self.active(db, scope) or await self.queue_head(db, scope) is not None:
                    raise ChatRunError("conversation_busy", "该会话有活动任务或已有排队请求")
                if not await runs.active_run_capacity(db, scope.user_id):
                    raise ChatRunError("run_capacity_exhausted", "未终态任务已达到上限", 429)
            message = await create_message(
                db, user_id=scope.user_id, conversation_id=scope.conversation_id, role="user", content_blocks=blocks,
                origin_device_id=origin_device_id,
            )
            if kind == "start":
                run = await self.create_run(
                    db, scope, request_id=request.client_request_id, message_id=message.id,
                    fingerprint=fingerprint, model_id=model_id, memory_generation=memory_generation, rag_scope=rag_scope,
                )
                return await view(db, run)
            row = RunRequest(
                user_id=scope.user_id, conversation_id=scope.conversation_id,
                client_request_id=request.client_request_id, kind="queue", status="pending",
                message_id=message.id, request_fingerprint=fingerprint, queue_model_id=model_id,
                memory_generation=memory_generation, rag_scope=rag_scope,
            )
            db.add(row)
            await db.flush()
            return queue_view(row)

    async def list_queue(self, scope):
        async with self.sessions.begin() as db:
            await require_owner(db, scope, lock=True)
            rows = (await db.scalars(select(RunRequest).where(
                *request_scope(scope), RunRequest.kind == "queue",
            ).order_by((RunRequest.status == "pending").desc(), RunRequest.id.desc()).limit(MAX_USER_QUEUED))).all()
            messages = dict((await db.execute(select(Message.id, Message.content_blocks).where(
                Message.id.in_([row.message_id for row in rows if row.status == 'pending']),
                Message.conversation_id == scope.conversation_id, Message.role == 'user',
            ))).all())
            result = []
            for row in sorted(rows, key=lambda item: item.id):
                item = queue_view(row)
                blocks = messages.get(row.message_id)
                if blocks:
                    text = ' '.join(b['text'] for b in blocks if b.get('type') == 'text')
                    item.summary = ' '.join(text.split())[:64] or f'{len(blocks)} 个附件'
                result.append(item)
            return result

    async def query_control(self, scope, run_id, request_id):
        async with self.sessions.begin() as db:
            await require_owner(db, scope, lock=True)
            row = await db.scalar(select(RunRequest).where(
                *request_scope(scope), RunRequest.run_id == run_id,
                RunRequest.client_request_id == request_id, RunRequest.kind != "queue",
            ))
            if row is None:
                raise ChatRunError("control_not_found", "控制请求不存在", 404)
            return self.control_view(row)

    async def query_queue(self, scope, request_id: UUID, *, cancel=False):
        async with self.sessions.begin() as db:
            await require_owner(db, scope, lock=cancel)
            query = select(RunRequest).where(
                *request_scope(scope), RunRequest.kind == "queue", RunRequest.client_request_id == request_id
            )
            row = await db.scalar(query.with_for_update() if cancel else query)
            if row is None:
                raise ChatRunError("queue_not_found", "排队请求不存在", 404)
            if cancel:
                if row.status == "applied":
                    raise ChatRunError("queue_already_started", "请求已转入 Run，请控制对应 Run")
                if row.status == "pending":
                    row.resolved_at = await db.scalar(select(func.clock_timestamp()))
                    row.status = "cancelled"
            return queue_view(row)

    async def queue_candidates(self):
        async with self.sessions.begin() as db:
            return (await db.scalars(select(RunRequest).where(*pending_queue()).order_by(RunRequest.id).limit(MAX_PLATFORM_QUEUED))).all()

    @staticmethod
    async def queue_head(db, scope):
        return await db.scalar(
            select(RunRequest).where(*request_scope(scope), *pending_queue()).order_by(RunRequest.id).limit(1)
        )

    @staticmethod
    async def active(db, scope):
        return await db.scalar(select(select(AgentRun.id).where(
            *scope.predicates(), AgentRun.parent_run_id.is_(None), AgentRun.status.in_(runs.ACTIVE_STATES)
        ).exists()))

    async def promote(self, candidate):
        scope = RunScope(candidate.user_id, candidate.conversation_id)
        async with self.sessions.begin() as db:
            try:
                conversation = await require_owner(db, scope, lock=True)
            except ConversationNotFoundError:
                # This is disposal of an already accepted request. There is no Run creation or I/O.
                row = await db.get(RunRequest, candidate.id, with_for_update=True)
                if row is not None and row.status == "pending":
                    row.resolved_at = await db.scalar(select(func.clock_timestamp()))
                    row.status, row.error_code = "rejected", "run_access_revoked"
                return None
            row = await self.queue_head(db, scope)
            if row is None or row.id != candidate.id or await self.active(db, scope):
                return None
            now = await db.scalar(select(func.clock_timestamp()))
            if row.eligible_since is not None and row.eligible_since + QUEUE_WAIT <= now:
                row.status, row.error_code, row.resolved_at = "timed_out", "resource_wait_timeout", now
                return None
            try:
                if conversation.model_id != row.queue_model_id:
                    raise ChatRunError("model_changed", "会话模型已切换")
                message = await db.get(Message, row.message_id)
                if message is None or message.conversation_id != scope.conversation_id or message.role != "user":
                    raise ChatRunError("run_input_missing", "未找到可靠排队消息")
                if not row.rag_scope or row.rag_scope.get("mode") != "auto":
                    raise ChatRunError(
                        "legacy_rag_scope_not_resumable",
                        "旧版知识库范围排队任务不能继续，请重新发送任务。",
                        409,
                    )
                request = recover_chat_request(model_id=row.queue_model_id, request_id=row.client_request_id,
                    content_blocks=message.content_blocks, fingerprint=row.request_fingerprint, rag_scope=row.rag_scope)
                await self.checked_blocks(db, scope, request, row.queue_model_id)
            except ChatRunError as exc:
                row.status, row.error_code, row.resolved_at = "rejected", exc.code, now
                return None
            await runs.lock_run_admission(db)
            if not await runs.running_capacity(db, scope.user_id) or not await runs.active_run_capacity(db, scope.user_id):
                if row.eligible_since is None:
                    row.eligible_since = now
                return None
            run = await self.create_run(
                db, scope, request_id=row.client_request_id, message_id=row.message_id,
                fingerprint=row.request_fingerprint, model_id=row.queue_model_id,
                memory_generation=row.memory_generation, rag_scope=row.rag_scope,
            )
            row.status, row.run_id, row.resolved_at = "applied", run.id, now
            return run


    async def steer(self, scope, run_id, request):
        if request.answer_only or request.planning_mode != "auto":
            raise ChatRunError("planning_unavailable", "当前阶段未启用强制规划", 422)
        return await self.register_control(scope, run_id, request.client_request_id, "steer", request)

    async def retry(self, scope, run_id, data):
        return await self.register_control(
            scope, run_id, data.client_request_id, "resume", retry=(data.execution_id, data.attempt),
        )

    async def register_control(self, scope, run_id, request_id, kind, request=None, *, retry=None):
        async with self.sessions.begin() as db:
            memory_generation = await reception_generation(db, scope.user_id) if request is not None else None
            await require_owner(db, scope, lock=True)
            run = await runs.get_run(db, scope, run_id=run_id, lock=True)
            if run is None or run.protocol_version != RunProtocol.HARNESS:
                raise ChatRunError("run_not_found", "执行记录不存在", 404)
            if request is not None and request.model_id is not None and request.model_id != run.model_id:
                raise ChatRunError("model_changed", "控制请求的模型与原 Run 不一致")
            if (kind == "resume" or retry is not None) and run.rag_scope is not None and run.rag_scope.get("mode") != "auto":
                raise ChatRunError(
                    "legacy_rag_scope_not_resumable",
                    "旧版知识库范围 Run 不能续跑，请发起新任务。",
                    409,
                )
            if request is not None:
                fingerprint = build_chat_request_fingerprint(request, model_id=run.model_id)
            elif retry is not None:
                fingerprint = sha256(f"harness:retry:{run_id}:{retry[0]}:{retry[1]}".encode()).hexdigest()
            else:
                fingerprint = sha256(f"harness:{kind}:{run_id}".encode()).hexdigest()
            existing = await db.scalar(select(RunRequest).where(
                *request_scope(scope), RunRequest.client_request_id == request_id,
            ))
            if existing is not None:
                if existing.kind != kind or existing.run_id != run.id or existing.request_fingerprint != fingerprint:
                    raise ChatRunError("request_conflict", "同一请求 ID 已用于其他内容或操作")
                return self.control_view(existing)
            if await runs.get_run(db, scope, request_id=request_id) is not None:
                raise ChatRunError("request_conflict", "同一请求 ID 已用于启动 Run")
            if run.status not in runs.ACTIVE_STATES:
                raise ChatRunError("run_already_finished", "原 Run 已经结束")
            if kind != 'cancel' and (run.error_code == 'execution_reconciliation_required'
                    or await db.scalar(tree_executions(run.id, ('unknown',)).limit(1)) is not None):
                raise ChatRunError('execution_reconciliation_required', '上次操作结果尚未确认，暂时不能继续执行。')
            if kind == "resume" and run.status != Status.PAUSED:
                raise ChatRunError("run_not_paused", "原 Run 尚未安全暂停")
            if kind == "pause" and run.status != Status.RUNNING:
                raise ChatRunError("run_not_running", "原 Run 当前未在执行")
            if kind == "steer" and await self.pending_control(db, run.id, ("cancel",)):
                raise ChatRunError("run_cancelling", "原 Run 正在取消")
            if retry is not None:
                # Active operations retry in the executor. From a safe pause,
                # only the latest eligible attempt may ask to resume the original Graph.
                latest = await db.scalar(select(RunExecution).where(
                    RunExecution.run_id == run.id, RunExecution.execution_id == retry[0],
                ).order_by(RunExecution.attempt.desc()).limit(1))
                if (latest is None or latest.attempt != retry[1] or not safe_retry_allowed(latest)
                        or await self.pending_control(db, run.id, ("cancel", "steer"))):
                    raise ChatRunError("execution_not_retryable", "该执行无法安全重试")
            message_id = None
            if request is not None:
                blocks = await self.checked_blocks(db, scope, request, run.model_id)
                message = await create_message(
                    db, user_id=scope.user_id, conversation_id=scope.conversation_id,
                    role="user", content_blocks=blocks,
                )
                message_id = message.id
            row = RunRequest(
                user_id=scope.user_id, conversation_id=scope.conversation_id,
                client_request_id=request_id, kind=kind, status="pending",
                message_id=message_id, run_id=run.id, request_fingerprint=fingerprint,
                memory_generation=memory_generation,
            )
            db.add(row)
            await db.flush()
            # Claim takes the same conversation lock and requires Pending/0. No
            # executor, Graph or checkpoint exists to stop before the first claim.
            if (kind == 'cancel' and run.status == Status.PENDING and run.generation == 0
                    and run.lease_expires_at is None and run.error_code is None
                    and not await db.scalar(select(
                        select(RunExecution.execution_id).where(RunExecution.run_id == run.id).exists()
                        | select(AgentRun.id).where(AgentRun.parent_run_id == run.id).exists()
                    ))):
                await self._commit_stop(db, scope, run, kind, await db.scalar(select(func.clock_timestamp())))
            return self.control_view(row)

    @staticmethod
    def control_view(row):
        return RunControlResponse(
            conversation_id=row.conversation_id, run_id=row.run_id,
            client_request_id=row.client_request_id, kind=row.kind, status=row.status,
        )

    @staticmethod
    async def pending_control(db, run_id, kinds):
        return await db.scalar(select(select(RunRequest.id).where(
            RunRequest.run_id == run_id, RunRequest.status == "pending", RunRequest.kind.in_(kinds),
        ).exists()))

    @staticmethod
    async def ensure_operation_allowed(db, run, *, checking_receipt=False):
        if run.parent_run_id is not None:
            from app.harness.services.subagents import require_child_config

            await require_child_config(db, run)
            parent = await runs.get_run(db, RunScope(run.user_id, run.conversation_id), run_id=run.parent_run_id)
            if parent is None or parent.status not in (Status.RUNNING, Status.WAITING):
                raise ChatRunError("run_control_pending", "父 Run 已暂停或失效")
            await HarnessScheduling.ensure_operation_allowed(db, parent, checking_receipt=checking_receipt)
        if checking_receipt:
            # Read-only evidence collection is allowed during a stop; never use
            # this path to admit a new action or a publication attempt.
            return
        if await HarnessScheduling.pending_control(db, run.id, BLOCKING_KINDS):
            raise ChatRunError("run_control_pending", "原 Run 有尚待处理的控制或引导")
        if run.parent_run_id is None and await db.scalar(tree_executions(run.id, ('unknown',)).limit(1)) is not None:
            raise ChatRunError('execution_reconciliation_required', '有操作结果尚未确认，不能继续派发。')

    @staticmethod
    async def ensure_execution_allowed(db, run):
        await HarnessScheduling.ensure_operation_allowed(db, run)
        await require_memory_generation(db, run.user_id, run.memory_generation)

    async def stop_kind(self, db, run_id):
        for kind in STOP_KINDS:
            if await self.pending_control(db, run_id, (kind,)):
                return kind
        return None

    async def safe_inputs(self, scope, run_id, generation, cursor):
        """Acknowledge only Steer already present in the durable Graph checkpoint."""
        async with self.sessions.begin() as db:
            await require_owner(db, scope, lock=True)
            run = await runs.get_run(db, scope, run_id=run_id, lock=True)
            now = await db.scalar(select(func.clock_timestamp()))
            if (run is None or run.protocol_version != RunProtocol.HARNESS
                    or run.status != Status.RUNNING or run.generation != generation
                    or run.lease_expires_at is None or run.lease_expires_at <= now):
                raise ChatRunError("execution_not_authorized", "无法推进此 Run")
            scope_filter = (*request_scope(scope), RunRequest.run_id == run.id, RunRequest.status == "pending")
            if cursor:
                await db.execute(update(RunRequest).where(
                    *scope_filter, RunRequest.kind == "steer", RunRequest.id <= cursor,
                ).values(status="applied", resolved_at=now))
            stop = await self.stop_kind(db, run.id)
            if stop:
                return stop, []
            steer = (await db.execute(
                select(RunRequest.id, Message).join(Message, Message.id == RunRequest.message_id)
                .where(*scope_filter, RunRequest.kind == "steer", Message.conversation_id == scope.conversation_id,
                       Message.role == "user", RunRequest.id > cursor)
                .order_by(RunRequest.id).limit(32)
            )).all()
            if steer:
                # The child owns completion of its delegation ticket. Keep Steer
                # pending until the child has stopped at its checkpoint or settled.
                active_child = select(AgentRun.id).where(
                    AgentRun.parent_run_id == run.id, AgentRun.finished_at.is_(None)
                ).exists()
                if await db.scalar(select(active_child)):
                    return "background", []
                if self.approvals is not None:
                    await self.approvals.invalidate(db, run)
                # The new input replaces the old decision. Close only operations
                # that never started, leaving all real outcomes intact.
                await db.execute(update(RunExecution).where(
                    RunExecution.run_id == run.id,
                    RunExecution.status == "waiting",
                ).values(status="not_started", error_code="superseded_by_steer", finished_at=now))
                from app.harness.services.run_execution_service import RunExecutionService
                await RunExecutionService.close_background_retries(db, run.id, "superseded_by_steer")
            return None, steer

    async def apply_stop(self, scope, run_id, generation, *, parked=False, expired_worker=None):
        """Apply a stop only after the Worker proves a safe checkpoint or idle state."""
        async with self.sessions.begin() as db:
            await require_owner(db, scope, lock=True)
            run = await runs.get_run(db, scope, run_id=run_id, lock=True)
            if (run is None or run.protocol_version != RunProtocol.HARNESS or run.generation != generation
                    or run.status not in runs.ACTIVE_STATES or (run.status == Status.RUNNING and not parked and expired_worker is None)):
                return False
            now = await db.scalar(select(func.clock_timestamp()))
            kind = await self.stop_kind(db, run.id)
            if kind is None:
                return False
            if expired_worker is not None:
                # Only the elected scheduler can close a parked, expired cancel.
                # Do not claim a new generation or resume the Graph just to stop it.
                if (kind != 'cancel' or run.status != Status.RUNNING or run.lease_expires_at is None
                        or run.lease_expires_at > now or run.error_code != 'execution_reconciliation_required'):
                    return False
                await expired_worker()
            elif run.status == Status.RUNNING and (run.lease_expires_at is None or run.lease_expires_at <= now):
                return False
            uncertain = await db.scalar(select(tree_executions(run.id).exists()))
            if uncertain:
                run.error_code = "execution_reconciliation_required"
                return False
            if kind == "cancel":
                active_child = select(AgentRun.id).where(AgentRun.parent_run_id == run.id, AgentRun.finished_at.is_(None)).exists()
                if await db.scalar(select(active_child)):
                    return False
                if self.approvals is not None:
                    await self.approvals.invalidate(db, run)
                await db.execute(update(RunExecution).where(
                    RunExecution.run_id == run.id, RunExecution.status == "waiting",
                ).values(status="not_started", error_code="cancelled_before_start", finished_at=now))
                from app.harness.services.run_execution_service import RunExecutionService
                await RunExecutionService.close_background_retries(db, run.id, "cancelled_before_retry")
                saved = await latest_public_reply(db, run)
                if saved is not None:
                    message = await create_message(db, user_id=scope.user_id, conversation_id=scope.conversation_id,
                                                   role="assistant", content_blocks=[{"type": "text", "text": saved[1]}])
                if run.memory_generation is not None and await runs.consumed_model_input(db, run.id):
                    run.memory_maintenance_status = await runs.memory_queue_status(db, run.user_id)
                    run.memory_maintenance_attempt = 0
                if saved is not None:
                    run.assistant_message_id = message.id
                    run.result_completeness = "partial"
            await self._commit_stop(db, scope, run, kind, now)
            return True

    async def _commit_stop(self, db, scope, run, kind, now):
        if kind == 'cancel':
            run.status, run.finished_at = Status.CANCELLED, now
        else:
            run.status = Status.PAUSED
        run.error_code = None
        run.updated_at, run.lease_expires_at = now, None
        await db.execute(update(RunRequest).where(
            *request_scope(scope), RunRequest.run_id == run.id, RunRequest.status == "pending",
            RunRequest.kind == kind,
        ).values(status="applied", resolved_at=now))
        if kind == "cancel":
            await db.execute(update(RunRequest).where(
                *request_scope(scope), RunRequest.run_id == run.id, RunRequest.status == "pending",
            ).values(status="cancelled", resolved_at=now))
        await db.flush()
        if self.events is not None:
            await self.events.observe(db, scope, run.id, run.generation)

    async def resume_paused(self, scope, run_id, lease):
        async with self.sessions.begin() as db:
            await require_owner(db, scope, lock=True)
            await runs.lock_run_admission(db)
            run = await runs.get_run(db, scope, run_id=run_id, lock=True)
            if (run is None or run.protocol_version != RunProtocol.HARNESS or run.status != Status.PAUSED
                    or not await self.pending_control(db, run.id, ("resume",))
                    or await self.pending_control(db, run.id, ("cancel",))
                    or await db.scalar(tree_executions(run.id).limit(1)) is not None):
                return None
            if not await runs.running_capacity(db, scope.user_id):
                return None
            now = await db.scalar(select(func.clock_timestamp()))
            run.status, run.generation = Status.RUNNING, run.generation + 1
            run.error_code = None
            run.updated_at, run.lease_expires_at = now, now + lease
            await db.execute(update(RunRequest).where(
                *request_scope(scope), RunRequest.run_id == run.id, RunRequest.status == "pending",
                RunRequest.kind == "resume",
            ).values(status="applied", resolved_at=now))
            await db.flush()
            if self.events is not None:
                await self.events.observe(db, scope, run.id, run.generation)
            return run
