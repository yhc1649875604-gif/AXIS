"""Independent P1 execution worker. Never runs inside the HTTP lifespan."""

import asyncio
import logging
import signal
from contextlib import AsyncExitStack, suppress
from datetime import timedelta
from pathlib import Path

from psycopg import AsyncConnection, Error as PostgresError
from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import aliased

from app.assets.repositories.artifact_repository import artifact_recheck_due, has_pending_publication
from app.assets.clients.asset_oss_reader import OssAssetReader
from app.core.agent_run_state import AgentRunStatus as Status
from app.core.agent_run_state import RunProtocol
from app.core.exceptions import ChatRunError, ConversationNotFoundError
from app.harness.models.agent_run import AgentRun
from app.harness.runtime.subagent_tool import delegate_tool
from app.harness.services.subagents import Subagents
from app.harness.models.run_execution import RunExecution
from app.harness.models.run_request import RunRequest
from app.harness.repositories.harness_checkpointer import open_harness_checkpointer
from app.harness.runtime.harness_graph import FILE_DELIVERY_PROTOCOL, HarnessGraph
from app.harness.repositories.agent_run_repository import (
    ACTIVE_STATES,
    MAX_PLATFORM_ACTIVE_RUNS,
    RunScope,
    finish_run,
    consumed_model_input,
    get_run,
)
from app.conversation.services.agent_output_mapper import OUTPUT_BYTES_LIMIT, normalize_assistant_content_blocks
from app.conversation.models.message import Message
from app.conversation.repositories.conversation_repository import require_owner
from app.conversation.runtime.memory_tool import memory_tool
from app.rag.services.rag_outbound_citations import verify_run_evidence, validate_final_citations
from app.tools.runtime.agent_tools import ToolExecutor, conversation_tool
from app.assets.services.asset_verification_service import AssetVerificationService
from app.harness.services.harness_chat import HarnessChat, harness_conninfo
from app.harness.services.harness_events import WORKER_LOCK
from app.harness.workers.harness_cleanup import cleanup_terminal_history
from app.harness.services.harness_approvals import HarnessApprovals
from app.harness.services.run_execution_service import RECEIPT_WINDOW, ExecutionRequest, RunExecutionService, safe_retry_allowed, tree_executions
from app.tools.services.tool_registry import READ_CONVERSATION, ToolAccess, ToolRegistry
from app.extensions.runtime.install_tools import install_extension_tool
from app.extensions.runtime.skill_tool import load_skill_tool, read_skill_resource_tool
from app.extensions.services.text_skills import TextSkills
from app.workspace.clients.remote_files import RemoteWorkspaceFiles
from app.workspace.repositories.workspace_state import (
    has_unsettled_workspace_dependencies,
    runs as workspace_runs,
    workspace_tree,
)
from app.workspace.runtime.tools import workspace_tools
from app.workspace.services.files import WorkspaceError
from app.workspace.services.workspace import WorkspaceService

logger = logging.getLogger(__name__)
LEASE = timedelta(seconds=15)
POLL_SECONDS = 1
RECEIPT_DELAYS = (0, 3, 10, 30)
WORKSPACE_SWEEP = workspace_runs.alias("workspace_sweep")


class WorkerUnavailable(RuntimeError):
    pass


class HarnessWorker:
    def __init__(self, chat, graph, election, *, publication=None, projects=None):
        self.chat = chat
        self.graph = graph
        self.election = election
        self.publication = publication
        self.projects = projects
        self.sessions = chat.runs.sessions
        self.approvals = getattr(chat.requests, "approvals", None)
        self.subagents = getattr(graph.tools, "subagents", None)

    async def require_election(self):
        # No reconnect on this connection. A new session would not hold the lock.
        if self.election.closed or self.election.broken:
            raise WorkerUnavailable("Harness Worker 已失去调度资格")
        async with asyncio.timeout(3):
            await self.election.execute("SELECT 1")

    async def candidates(self):
        waiting = (AgentRun.status == Status.WAITING) & or_(HarnessApprovals.ready(AgentRun.id), RunExecutionService.background_ready(AgentRun.id)) if self.approvals is not None else False
        settled = ~tree_executions(AgentRun.id).exists()
        async with self.sessions.begin() as db:
            return (
                await db.scalars(
                    select(AgentRun)
                    .where(
                        AgentRun.protocol_version == RunProtocol.HARNESS,
                        AgentRun.parent_run_id.is_(None),
                        or_(
                            AgentRun.rag_scope.is_(None),
                            AgentRun.rag_scope["mode"].astext == "auto",
                        ),
                        or_(
                            AgentRun.status == Status.PENDING,
                            and_(waiting, settled),
                            AgentRun.status.in_((Status.PAUSED, Status.WAITING))
                            & settled
                            & select(RunRequest.id).where(
                                RunRequest.run_id == AgentRun.id, RunRequest.status == "pending",
                                RunRequest.kind.in_(("cancel", "resume", "steer")) if self.approvals is not None
                                else RunRequest.kind.in_(("cancel", "resume")),
                            ).exists(),
                            (AgentRun.status == Status.RUNNING)
                            & (AgentRun.lease_expires_at <= func.clock_timestamp())
                            & or_(AgentRun.error_code.is_distinct_from("execution_reconciliation_required"),
                                  select(RunExecution.execution_id).where(RunExecution.run_id == AgentRun.id,
                                      RunExecution.status == 'running').exists(),
                                  artifact_recheck_due(AgentRun.id) if self.publication is not None else False,
                                  settled),
                        ),
                    )
                    .order_by(AgentRun.created_at, AgentRun.id)
                    .limit(MAX_PLATFORM_ACTIVE_RUNS)
                )
            ).all()

    async def resume_claim(self, scope, candidate):
        if candidate.rag_scope is not None and candidate.rag_scope.get("mode") != "auto":
            return None
        if self.publication is not None:
            recovered = await self.publication.recover_expired(scope, candidate, require_worker=self.require_election)
            if recovered in {"blocked", "unknown"}:
                return None
        async with self.sessions.begin() as db:
            await require_owner(db, scope, lock=True)
            run = await get_run(db, scope, run_id=candidate.id, lock=True)
            now = await db.scalar(select(func.clock_timestamp()))
            if (
                run is None
                or run.protocol_version != RunProtocol.HARNESS
                or run.status != Status.RUNNING
                or run.generation != candidate.generation
                or run.lease_expires_at is None
                or run.lease_expires_at > now
            ):
                return None
            # A remote call with no confirmed result stays charged and occupies its
            # execution slot. Never re-issue it or assume the previous process stopped it.
            await db.execute(
                update(RunExecution)
                .where(
                    RunExecution.run_id == run.id,
                    RunExecution.status == "running",
                )
                .values(status="unknown", error_code="worker_lost", finished_at=now)
            )
            unknown = await db.scalar(tree_executions(run.id).limit(1))
            if unknown is not None:
                run.error_code = "execution_reconciliation_required"
                return None
            run.generation += 1
            run.lease_expires_at = now + LEASE
            run.error_code = None
            await db.flush()
            await self.chat.events.observe(db, scope, run.id, run.generation)
            return run

    async def claim_child(self, candidate, lease=LEASE):
        if candidate.rag_scope is not None and candidate.rag_scope.get("mode") != "auto":
            return None
        if self.publication is not None and candidate.status == Status.RUNNING:
            scope = RunScope(candidate.user_id, candidate.conversation_id)
            recovered = await self.publication.recover_expired(scope, candidate, require_worker=self.require_election)
            if recovered in {"blocked", "unknown"}:
                return None
        return await self.subagents.claim(candidate, lease)

    async def renew(self, run):
        async with self.sessions.begin() as db:
            result = await db.scalar(
                update(AgentRun)
                .where(
                    AgentRun.id == run.id,
                    AgentRun.protocol_version == RunProtocol.HARNESS,
                    AgentRun.status == Status.RUNNING,
                    AgentRun.generation == run.generation,
                    AgentRun.lease_expires_at > func.clock_timestamp(),
                )
                .values(lease_expires_at=func.clock_timestamp() + LEASE)
                .returning(AgentRun.id)
            )
            return result is not None

    async def fail(self, scope, run, code, *, honor_control=False):
        async with self.sessions.begin() as db:
            # The already-claimed execution can record safe failure after revocation.
            # It cannot write a reply or expose an event without current authorization.
            may_publish = True
            try:
                await require_owner(db, scope, lock=True)
            except ConversationNotFoundError:
                may_publish = False
            current = await get_run(db, scope, run_id=run.id, lock=True)
            if (
                current is None
                or current.generation != run.generation
                or current.status != Status.RUNNING
            ):
                return
            uncertain = await db.scalar(tree_executions(run.id).limit(1))
            if uncertain is not None:
                current.error_code = "execution_reconciliation_required"
                return
            if honor_control and may_publish:
                await self.chat.requests.ensure_operation_allowed(db, current)
            await db.execute(update(RunExecution).where(RunExecution.run_id == run.id,
                RunExecution.status == "waiting").values(status="not_started", error_code="run_failed_before_start",
                    finished_at=func.clock_timestamp()))
            await RunExecutionService.close_background_retries(db, run.id, "run_failed_before_retry")
            saved = await finish_run(
                db,
                scope,
                run.id,
                current=Status.RUNNING,
                generation=run.generation,
                target=Status.TIMED_OUT if code == 'model_delivery_timeout' else Status.FAILED,
                memory_eligible=may_publish and current.memory_generation is not None and await consumed_model_input(db, current.id),
                error_code=code,
                require_lease=True,
                protocol=RunProtocol.HARNESS,
            )
            if saved is not None and may_publish:
                await self.chat.events.observe(db, scope, saved.id, saved.generation)

    async def finalize(self, scope, run, state):
        await self.require_election()
        outcome = state["outcome"]
        reply = next((item for item in state["messages"] if item.id == outcome["reply_id"]), None)
        if reply is None:
            await self.fail(scope, run, outcome["error_code"] or "missing_reply", honor_control=True)
            return
        async with self.sessions.begin() as db:
            uncertain = await db.scalar(tree_executions(run.id).limit(1))
        if uncertain is not None:
            await self.fail(scope, run, "execution_reconciliation_required", honor_control=True)
            return
        blocks = normalize_assistant_content_blocks(reply)
        delivery_errors = outcome.get("file_delivery_errors", ())
        if delivery_errors:
            reasons = {
                "not_found": "未找到成品文件",
                "source_not_found": "未找到成品文件",
                "artifact_access_denied": "文件当前无法授权读取",
                "artifact_capacity_exceeded": "正式产物容量已满",
                "active_workspace_limit": "活动工作区名额已满",
                "artifact_result_unknown": "云端结果待核查",
                "artifact_delivery_unconfirmed": "待交付成品尚未确认",
                "artifact_size_limit": "文件超过正式产物大小上限",
                "artifact_invalid_content": "成品内容验证失败",
            }
            summary = "\n\n未完成交付的文件\n" + "\n".join(
                f"- {path}（{reasons.get(code, '未能完成正式交付')}）"
                for path, code in delivery_errors
            )
            if len((blocks[0]["text"] + summary).encode()) <= OUTPUT_BYTES_LIMIT:
                blocks[0]["text"] += summary
        async def completion_guard(db, current):
            await self.chat.requests.ensure_execution_allowed(db, current)
            aliases = await verify_run_evidence(db, current, lock=True)
            blocks[:] = validate_final_citations(blocks, aliases)
            if await db.scalar(select(RunExecution.execution_id).where(
                RunExecution.run_id == current.id, RunExecution.attempt == 1,
                RunExecution.background_request.is_not(None), RunExecution.background_consumed_at.is_(None),
            ).limit(1)) is not None:
                raise ChatRunError("execution_reconciliation_required", "后台结果尚未可靠消费")
        await self.chat.runs.complete(
            scope, run.id, run.generation, blocks,
            protocol=RunProtocol.HARNESS, target=Status(outcome["status"]),
            result_completeness=outcome["completeness"], error_code=outcome["error_code"],
            guard=completion_guard,
        )

    async def execute(self, scope, run, resume):
        try:
            await self.require_election()
            if resume and await self.chat.requests.apply_stop(scope, run.id, run.generation, parked=True):
                return
            state = await self.graph.drive(
                scope, run.id, run.generation, resume=resume, allow_unstarted_recovery=resume,
                finalizer=lambda result: self.finalize(scope, run, result),
            )
            if state.get("control_checkpoint"):
                await self.require_election()
                stopped = await self.chat.requests.apply_stop(scope, run.id, run.generation, parked=True)
                if not stopped and self.approvals is not None:
                    if state.get("background_checkpoint") or state.get("interaction_checkpoint"):
                        await self.approvals.park(scope, run.id, run.generation, background=True)
                    else:
                        # A stop may be safely parked while a tracked background read
                        # finishes, preserving its occupied tool slot until settlement.
                        async with self.sessions.begin() as db:
                            pending = await db.scalar(select(RunExecutionService.background_pending(run.id)))
                        if pending:
                            await self.approvals.park(scope, run.id, run.generation, background=True)
            elif state.get("outcome"):
                # An already-ended compatible checkpoint can only need business
                # finalization. Never call the model or tools again for that thread.
                async with self.sessions.begin() as db:
                    current = await get_run(db, scope, run_id=run.id)
                    needs_finalize = current is not None and current.status == Status.RUNNING and current.generation == run.generation
                if needs_finalize:
                    await self.finalize(scope, run, state)
        except (ChatRunError, ConversationNotFoundError) as exc:
            await self.require_election()
            if isinstance(exc, ChatRunError) and await self.chat.requests.apply_stop(scope, run.id, run.generation, parked=True):
                return
            await self.fail(scope, run, getattr(exc, "code", "run_access_revoked"))

    async def settle_workspace(self, run):
        workspace = getattr(self.graph.tools, "workspace", None)
        if workspace is None:
            return
        try:
            reclaim_user = None
            if run.parent_run_id is None:
                async with self.sessions.begin() as db:
                    current = await db.scalar(select(AgentRun).join(
                        WORKSPACE_SWEEP, WORKSPACE_SWEEP.c.id == AgentRun.id,
                    ).where(
                        AgentRun.id == run.id, AgentRun.finished_at.is_not(None),
                        AgentRun.lease_expires_at.is_(None),
                        WORKSPACE_SWEEP.c.workspace_state.in_(("initializing", "ready", "reclaiming")),
                    ))
                    if current is not None:
                        checkpoint = await self.graph.checkpointer.aget_tuple({
                            "configurable": {"thread_id": str(run.id)},
                        })
                        now = await db.scalar(select(func.clock_timestamp()))
                        complete = current.status == Status.COMPLETED and current.result_completeness == "complete"
                        cutoff = now if complete else now - timedelta(hours=12)
                        if (checkpoint is not None and checkpoint.metadata.get("file_delivery_protocol") == FILE_DELIVERY_PROTOCOL
                                and current.finished_at <= cutoff
                                and not await has_unsettled_workspace_dependencies(db, run.id)):
                            tree_ids = (await db.scalars(workspace_tree(run.id))).all()
                            if not await has_pending_publication(db, tree_ids):
                                reclaim_user = await workspace.begin_reclaim(db, run.id, cutoff)
            if reclaim_user is None:
                await workspace.park_idle_run(run.user_id, run.id)
            else:
                await workspace.finish_reclaim(reclaim_user, run.id)
        except (SQLAlchemyError, PostgresError, WorkspaceError):
            logger.warning("Harness workspace settlement deferred run=%s", run.id)

    async def sweep_workspaces(self, after, ready):
        for run in ready:
            await self.require_election()
            await self.settle_workspace(run)
        if after is None:
            return None
        async with self.sessions() as db:
            batch = (await db.scalars(select(AgentRun).join(
                WORKSPACE_SWEEP, WORKSPACE_SWEEP.c.id == AgentRun.id,
            ).where(
                AgentRun.id > after, AgentRun.protocol_version == RunProtocol.HARNESS,
                or_(and_(AgentRun.lease_expires_at.is_(None), AgentRun.status.in_(
                    (Status.COMPLETED, Status.FAILED, Status.CANCELLED, Status.TIMED_OUT, Status.WAITING, Status.PAUSED),
                )), and_(AgentRun.status == Status.RUNNING, AgentRun.error_code == "execution_reconciliation_required",
                         AgentRun.lease_expires_at <= func.clock_timestamp())),
                WORKSPACE_SWEEP.c.workspace_state.in_(("initializing", "ready", "reclaiming")),
            ).order_by(AgentRun.id).limit(16))).all()
        for run in batch:
            await self.require_election()
            await self.settle_workspace(run)
        return batch[-1].id if len(batch) == 16 else 0

    async def execute_background(self, first, run):
        scope = RunScope(run.user_id, run.conversation_id)
        metadata = first.background_request
        try:
            await self.require_election()
            value = await self.graph.tools.run_harness(
                self.graph.ledger, ToolAccess(scope, frozenset({READ_CONVERSATION}), ""),
                run_id=run.id, generation=run.generation, message_id=metadata["message_id"],
                call_id=metadata["tool_call_id"], name=first.operation,
                arguments=metadata["arguments"], worker_background=True,
            )
            if value.get("error") and value["error"] != "run_control_pending":
                # Invalidated configuration or an unavailable trusted tool must
                # close a still-unstarted attempt, without fabricating success.
                request = ExecutionRequest(scope, run.id, run.generation, "tool",
                    metadata["message_id"], first.operation, metadata["tool_call_id"], background=True)
                async with self.sessions.begin() as db:
                    last = await self.graph.ledger.latest_attempt(db, first.execution_id)
                if last.status == "waiting" or safe_retry_allowed(last):
                    await self.graph.ledger.reserve(request, denial="tool_denied",
                        retry_after=last.attempt if safe_retry_allowed(last) else None)
        except (ChatRunError, ConversationNotFoundError):
            # Current scope or control may have changed; the next authoritative
            # candidate scan or safe stop decides the remaining record.
            return
        except SQLAlchemyError:
            # This callback has unwound; only the built-in, read-only local
            # lookup has no external effect or detached executor. Do not turn a
            # lost reply into a re-run, or change a successfully committed result.
            if first.operation != 'get_conversation_status':
                raise
            await self.require_election()
            async with self.sessions.begin() as db:
                await require_owner(db, scope, lock=True)
                current = await get_run(db, scope, run_id=run.id, lock=True)
                if current is None or current.generation != run.generation or current.status not in ACTIVE_STATES:
                    return
                await db.execute(update(RunExecution).where(
                    RunExecution.execution_id == first.execution_id, RunExecution.run_id == run.id,
                    RunExecution.run_generation == run.generation, RunExecution.status == 'running',
                    RunExecution.operation == 'get_conversation_status',
                ).values(status='failed', error_code='background_result_unavailable', finished_at=func.clock_timestamp()))

    async def execute_child(self, child):
        try:
            await self.require_election()
            state = await self.graph.drive_child(child)
        except (ChatRunError, ConversationNotFoundError) as exc:
            state = {"outcome": {"status": "failed", "error_code": getattr(exc, "code", "run_access_revoked")}}
        await self.require_election()
        await self.subagents.settle(child, state)

    async def check_files(self, since, checks):
        """This elected worker only probes new unknowns. No tool or Graph dispatch."""
        root = aliased(AgentRun)
        async with self.sessions() as db:
            now = await db.scalar(select(func.clock_timestamp()))
            rows = (await db.execute(select(root.user_id, root.id, Message.origin_device_id,
                RunExecution.execution_id, RunExecution.attempt, RunExecution.finished_at)
                .select_from(RunExecution).join(AgentRun, AgentRun.id == RunExecution.run_id)
                .join(root, root.id == func.coalesce(AgentRun.parent_run_id, AgentRun.id))
                .join(Message, Message.id == root.user_message_id).where(
                    RunExecution.status == 'unknown', RunExecution.operation == 'project_file',
                    RunExecution.finished_at >= since, RunExecution.finished_at > now - RECEIPT_WINDOW,
                    root.parent_run_id.is_(None), root.protocol_version == RunProtocol.HARNESS,
                    root.status.in_(ACTIVE_STATES), Message.origin_device_id.is_not(None),
                    root.lease_expires_at.is_(None) | (root.lease_expires_at <= now),
                    AgentRun.lease_expires_at.is_(None) | (AgentRun.lease_expires_at <= now),
                ).order_by(RunExecution.finished_at))).all()
        for identity, (_, _, end) in list(checks.items()):
            if now >= end:
                del checks[identity]
        for user, run, device, execution, attempt, first in rows:
            identity = execution, attempt
            count, due, end = checks.get(identity, (0, first, first + RECEIPT_WINDOW))
            if count >= len(RECEIPT_DELAYS) or now < due:
                continue
            await self.require_election()
            # Reserve the probe before sending. A crash/re-election cannot reset
            # the allowance: the next worker ignores rows older than its start.
            count += 1
            checks[identity] = len(RECEIPT_DELAYS), end, end
            try:
                async with asyncio.timeout(min(10, (end - now).total_seconds())):
                    report = await self.projects.request({'type': 'reconcile', 'user': str(user), 'device': str(device),
                        'run': str(run), 'execution': str(execution), 'attempt': attempt})
                reason = report.get('reason')
            except (TimeoutError, WorkspaceError) as exc:
                reason = getattr(exc, 'code', 'result_unknown')
            if count < len(RECEIPT_DELAYS) and reason in {'result_unknown', 'storage_unavailable', 'device_offline', 'device_busy'}:
                async with self.sessions() as db:
                    finished = await db.scalar(select(func.clock_timestamp()))
                checks[identity] = count, finished + timedelta(seconds=RECEIPT_DELAYS[count]), end
            # Yield after each device trip. Other eligible attempts are considered
            # before the next retry, and the election/renewal loop never awaits I/O.
            return

    async def run(self, stopping):
        jobs = {}
        background_jobs = {}
        child_jobs = {}
        file_job = None
        checks = {}
        if self.projects is not None:
            async with self.sessions() as db:
                since = await db.scalar(select(func.clock_timestamp()))
        maintenance_job = None
        maintenance = getattr(self.chat, "maintenance", None)
        next_cleanup = 0.0
        next_workspace_cleanup = 0.0
        workspace_cleanup = None
        workspace_after = 0
        workspace_pending = {}
        try:
            while jobs or background_jobs or child_jobs or maintenance_job or workspace_cleanup or not stopping.is_set():
                await self.require_election()
                if workspace_cleanup is not None and workspace_cleanup.done():
                    try:
                        marker = workspace_cleanup.result()
                        if marker is not None:
                            workspace_after = marker
                    except SQLAlchemyError:
                        logger.warning("Harness workspace sweep unavailable")
                    workspace_cleanup = None
                if maintenance_job is not None and maintenance_job.done():
                    try:
                        maintenance_job.result()
                    except SQLAlchemyError:
                        logger.warning("Harness memory maintenance persistence unavailable")
                    maintenance_job = None
                for run_id, (run, job) in list(jobs.items()):
                    if job.done():
                        try:
                            job.result()
                        except SQLAlchemyError:
                            # Keep the business run and durable checkpoint. An expired
                            # lease lets the next pass recover without starting over.
                            logger.warning(
                                "Harness Run persistence unavailable run=%s", run_id
                            )
                        del jobs[run_id]
                        workspace_pending[run.id] = run
                    elif not await self.renew(run):
                        job.cancel()
                        with suppress(asyncio.CancelledError):
                            await job
                        del jobs[run_id]
                for child_id, (child, task) in list(child_jobs.items()):
                    if task.done():
                        try:
                            task.result()
                        except (SQLAlchemyError, ChatRunError, ConversationNotFoundError):
                            logger.warning("Harness child persistence unavailable run=%s", child_id)
                        del child_jobs[child_id]
                        workspace_pending[child.id] = child
                    elif not await self.renew(child):
                        task.cancel()
                        await asyncio.gather(task, return_exceptions=True)
                        del child_jobs[child_id]
                for task_id, (_, task) in list(background_jobs.items()):
                    if task.done():
                        try:
                            task.result()
                        except (SQLAlchemyError, ConversationNotFoundError):
                            logger.warning("Harness background persistence unavailable task=%s", task_id)
                        del background_jobs[task_id]
                if not stopping.is_set():
                    now = asyncio.get_running_loop().time()
                    if self.projects is not None and (file_job is None or file_job.done()):
                        if file_job is not None:
                            try:
                                file_job.result()
                            except SQLAlchemyError:
                                logger.warning('Desktop receipt query unavailable')
                        file_job = asyncio.create_task(self.check_files(since, checks))
                    if getattr(self.graph.tools, "workspace", None) is None:
                        workspace_pending.clear()
                    elif workspace_cleanup is None and (workspace_pending or now >= next_workspace_cleanup):
                        scan = workspace_after if now >= next_workspace_cleanup else None
                        workspace_cleanup = asyncio.create_task(self.sweep_workspaces(scan, tuple(workspace_pending.values())))
                        workspace_pending.clear()
                        if scan is not None:
                            next_workspace_cleanup = now + 60
                    if self.approvals is not None and not jobs and not background_jobs and now >= next_cleanup:
                        try:
                            await cleanup_terminal_history(
                                self.sessions, self.graph.checkpointer, self.chat.events.preview,
                                workspace=getattr(self.graph.tools, "workspace", None),
                            )
                        except SQLAlchemyError:
                            logger.warning("Harness terminal cleanup scan unavailable")
                        next_cleanup = now + 60
                    # The exclusive Worker owns the jobs in this map. Any other
                    # running background attempt has no trusted completion evidence.
                    async with self.sessions.begin() as db:
                        first_ids = select(RunExecution.execution_id).where(
                            RunExecution.attempt == 1, RunExecution.background_request.is_not(None))
                        abandoned = (await db.scalars(update(RunExecution).where(
                            RunExecution.execution_id.in_(first_ids), RunExecution.status == "running",
                            RunExecution.execution_id.not_in(tuple(background_jobs)),
                        ).values(status="unknown", error_code="worker_lost", finished_at=func.clock_timestamp())
                            .returning(RunExecution.run_id))).all()
                    if abandoned:
                        # Keep the lease/actual slot protected and make the reason
                        # observable without claiming a safe terminal lifecycle.
                        async with self.sessions.begin() as db:
                            await db.execute(update(AgentRun).where(AgentRun.id.in_(abandoned),
                                AgentRun.status.in_(ACTIVE_STATES)).values(error_code="execution_reconciliation_required"))
                    for first, run in await self.graph.ledger.background_candidates():
                        if first.execution_id not in background_jobs and len(background_jobs) < self.graph.ledger.limits.tool_slots:
                            background_jobs[first.execution_id] = (run.id, asyncio.create_task(self.execute_background(first, run)))
                    if self.subagents is not None:
                        slots = self.graph.ledger.limits.model_slots
                        for candidate in await self.subagents.candidates(slots):
                            if candidate.id in child_jobs or len(child_jobs) >= slots:
                                continue
                            try:
                                child = await self.claim_child(candidate)
                            except ConversationNotFoundError:
                                continue
                            if child is not None:
                                child_jobs[child.id] = (child, asyncio.create_task(self.execute_child(child)))
                    for queued in await self.chat.requests.queue_candidates():
                        await self.require_election()
                        await self.chat.requests.promote(queued)
                    for candidate in await self.candidates():
                        if candidate.id in jobs or any(run_id == candidate.id for run_id, _ in background_jobs.values()):
                            continue
                        await self.require_election()
                        scope = RunScope(candidate.user_id, candidate.conversation_id)
                        resume = candidate.status in (Status.RUNNING, Status.PAUSED, Status.WAITING)
                        try:
                            expired = candidate.status == Status.RUNNING
                            if (not expired or candidate.error_code == 'execution_reconciliation_required') and await self.chat.requests.apply_stop(
                                scope, candidate.id, candidate.generation, expired_worker=self.require_election if expired else None,
                            ):
                                workspace_pending[candidate.id] = candidate
                                continue
                            if candidate.status == Status.RUNNING:
                                run = await self.resume_claim(scope, candidate)
                            elif candidate.status == Status.WAITING and self.approvals is not None:
                                run = await self.approvals.resume(scope, candidate.id, LEASE)
                            elif candidate.status == Status.PAUSED:
                                run = await self.chat.requests.resume_paused(scope, candidate.id, LEASE)
                            elif candidate.status == Status.PENDING:
                                run = await self.chat.runs.claim(scope, candidate.id, LEASE, protocol=RunProtocol.HARNESS)
                            else:
                                continue
                        except ConversationNotFoundError:
                            # This role cannot execute the revoked Run; its admission
                            # and lease cannot be used to acquire new authority.
                            continue
                        if run is not None:
                            jobs[run.id] = (
                                run,
                                asyncio.create_task(self.execute(scope, run, resume)),
                            )
                if not stopping.is_set() and maintenance is not None and maintenance_job is None:
                    maintenance_job = asyncio.create_task(maintenance.run_once())
                await asyncio.sleep(POLL_SECONDS)
        finally:
            tasks = [task for _, task in jobs.values()] + [task for _, task in background_jobs.values()] + [task for _, task in child_jobs.values()]
            if maintenance_job is not None:
                tasks.append(maintenance_job)
            if workspace_cleanup is not None:
                tasks.append(workspace_cleanup)
            if file_job is not None:
                tasks.append(file_job)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


async def main():
    from app.core.config import settings
    from app.db.session import Async_session, async_engine
    from app.llm.services.model_factory import build_model_registry

    conninfo = harness_conninfo(settings)
    async with await AsyncConnection.connect(conninfo, autocommit=True) as election:
        cursor = await election.execute(
            "SELECT pg_try_advisory_lock(%s)", (WORKER_LOCK,)
        )
        if not (await cursor.fetchone())[0]:
            return 2
        cursor = await election.execute(
            """
            SELECT EXISTS (SELECT 1 FROM agent.agent_runs
                WHERE protocol_version = 1 AND status = ANY(%s))
        """,
            ([state.value for state in ACTIVE_STATES],),
        )
        if (await cursor.fetchone())[0]:
            raise WorkerUnavailable("旧执行协议仍有活动 Run，须先安全处置")
        models = build_model_registry()
        assets = AssetVerificationService(
            session_factory=Async_session,
            lock_engine=async_engine,
            reader=OssAssetReader(settings.oss_bucket),
        )
        chat = HarnessChat(Async_session, models, assets, settings)
        try:
            chat.events.preview.clear_previous_worker()
        except OSError:
            logger.warning("Harness temporary output unavailable")
        sandbox = None
        stopping = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, stopping.set)
        try:
            async with AsyncExitStack() as stack, open_harness_checkpointer(conninfo) as saver:
                ledger = RunExecutionService(Async_session, events=chat.events)
                chat.history.memory.ledger = ledger
                chat.maintenance.ledger = ledger
                entries = [conversation_tool(Async_session, background_enabled=True), memory_tool(Async_session), delegate_tool()]
                from app.rag.runtime.deployment import development_target
                from app.rag.runtime.environment import open_rag_runtime
                from app.rag.runtime.identity import RagUnavailable
                from app.rag.runtime.rag_tools import rag_tools
                from app.rag.services.retrieval_binding import build_search_binding
                if development_target(settings):
                    root = Path(__file__).resolve().parents[3]
                    try:
                        rag_runtime = await stack.enter_async_context(open_rag_runtime(settings.rag, root))
                        binding = await build_search_binding(Async_session, settings, rag_runtime, root)
                    except (RagUnavailable, ValueError, OSError, ImportError):
                        binding = None
                    if binding is not None:
                        entries.extend(rag_tools(Async_session, binding, models))
                skills = None
                if settings.text_skills_enabled:
                    skills = TextSkills(Async_session, settings.skill_storage_root)
                    await skills.check_catalog()
                    entries.append(load_skill_tool(skills))
                workspace = None
                if settings.workspace is not None:
                    async with Async_session() as db:
                        # Compile against the actual P3 catalog even on an empty database.
                        await db.execute(select(workspace_runs.c.workspace_state).limit(0))
                    profile = settings.workspace
                    remote = RemoteWorkspaceFiles(profile.ssh_host, profile.storage_root, profile.files_image)
                    workspace = WorkspaceService(Async_session, remote)
                    entries.extend(workspace_tools(workspace))
                remote_mcp = None
                if settings.remote_mcp_key is not None:
                    from app.extensions.runtime.mcp_tool import RemoteMCPTools
                    from app.extensions.services.credentials import configured_mcp_cipher

                    from app.extensions.runtime.install_tools import connect_mcp_tool
                    from app.extensions.services.remote_mcp import RemoteMCPAdmission

                    cipher = configured_mcp_cipher(settings.remote_mcp_key)
                    remote_mcp = RemoteMCPTools(Async_session, cipher)
                    entries.extend((remote_mcp.tool(), connect_mcp_tool(RemoteMCPAdmission(Async_session, cipher))))
                python_tools = None
                if settings.sandbox is not None:
                    from app.extensions.runtime.python_tool import python_tool
                    from app.extensions.services.python_tools import PythonTools
                    from app.sandbox.services.configured import open_managed_sandbox
                    from app.sandbox.services.downloads import configured_wheels

                    sandbox = await asyncio.to_thread(open_managed_sandbox, settings.sandbox)
                    python_tools = PythonTools(Async_session, sandbox, await asyncio.to_thread(configured_wheels, sandbox, settings.sandbox))
                    entries.append(python_tool(python_tools))
                    if settings.sandbox.run_commands_enabled:
                        from app.sandbox.runtime.command_tool import command_tool
                        from app.sandbox.services.run_environment import RunEnvironment

                        if workspace is None:
                            raise WorkerUnavailable("Run Sandbox 需要配置权威 Workspace 文件入口")
                        workspace.sandbox = RunEnvironment(sandbox, workspace.remote)
                        entries.append(command_tool(workspace, skills))
                        if settings.sandbox.download_enabled or settings.sandbox.wheelhouse_manifest is not None:
                            from app.sandbox.runtime.package_tool import package_tool

                            entries.append(package_tool(workspace, python_tools.wheels))
                from app.extensions.services.install_sources import InstallSources

                sources = InstallSources(workspace, python_tools.wheels.downloads if python_tools is not None else None, sandbox)
                if skills is not None:
                    skills.sandbox = sandbox
                    entries.extend((read_skill_resource_tool(skills, workspace), install_extension_tool(skills, skill=True, sources=sources)))
                if python_tools is not None:
                    entries.append(install_extension_tool(python_tools, sources=sources))
                projects = None
                if settings.device_bridge_enabled:
                    from app.workspace.clients.device_dispatch import DeviceDispatch
                    from app.workspace.runtime.project_tool import project_locate_tool, project_tool

                    projects = DeviceDispatch(chat.events.preview)
                    entries.extend((project_tool(projects, workspace), project_locate_tool(projects)))
                publication = None
                if settings.internal_artifact_capacity_bytes is not None:
                    from app.assets.models.artifact import Artifact
                    from app.assets.runtime.artifact_tool import artifact_source_tool, artifact_tool
                    from app.assets.services.artifact_publication import ArtifactPublication

                    if workspace is None or settings.sandbox is None:
                        raise WorkerUnavailable("内部产物发布需要权威 Workspace 及 H17 磁盘配置")
                    async with Async_session() as db:
                        await db.execute(select(Artifact).limit(0))
                    publication = ArtifactPublication(
                        Async_session, async_engine, workspace, OssAssetReader(settings.oss_bucket),
                        platform_bytes=settings.internal_artifact_capacity_bytes,
                        host_disk_reserve_bytes=settings.sandbox.host_disk_reserve_bytes,
                    )
                    entries.extend((artifact_tool(publication), artifact_source_tool(workspace, assets, settings.oss_bucket)))
                tools = ToolExecutor(
                    ToolRegistry(entries), Async_session, approvals=chat.approvals, workspace=workspace, remote_mcp=remote_mcp, python_tools=python_tools, projects=projects,
                )
                tools.subagents = Subagents(Async_session, models, chat.events, workspace=workspace, skills=skills, projects=projects)
                graph = HarnessGraph(
                    saver,
                    models=models,
                    ledger=ledger,
                    tools=tools,
                    history=chat.history,
                    media=chat.media,
                    requests=chat.requests,
                    skills=skills,
                )
                worker = HarnessWorker(chat, graph, election, publication=publication, projects=projects)
                ledger.require_worker = worker.require_election
                ledger.start_guard = chat.requests.ensure_execution_allowed
                print("Harness Worker ready", flush=True)
                await worker.run(stopping)
        finally:
            if sandbox is not None:
                await asyncio.to_thread(sandbox.engine.client.close)
            await async_engine.dispose()
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
