"""H18 reliable observation. Writers join the caller's short transaction."""

import asyncio
import hashlib
import json
import logging
from contextlib import aclosing
from datetime import UTC, datetime, timedelta
from uuid import UUID

import anyio
from psycopg import AsyncConnection
from psycopg import Error as PostgresError
from sqlalchemy import bindparam, func, or_, select, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.exc import SQLAlchemyError

from app.core.agent_run_state import AgentRunStatus as Status
from app.core.agent_run_state import RunProtocol, is_terminal
from app.core.exceptions import ChatRunError, ConversationNotFoundError
from app.harness.models.agent_run import AgentRun
from app.harness.models.run_execution import RunExecution
from app.harness.models.approval import Approval
from app.conversation.repositories.conversation_repository import require_owner
from app.harness.services.harness_preview import PREVIEW_POLL, HarnessPreview

CHANNEL = "harness_run_events"
WORKER_LOCK = 1212240462
PAGE_SIZE = 64
LOG_PAGE_SIZE = 20
POLL_SECONDS = 2
HISTORY_AGE = timedelta(days=7)
MAX_LISTENERS = 8
RUN_EVENT = {
    Status.PENDING: "run.accepted",
    Status.RUNNING: "run.started",
    Status.PAUSED: "run.paused",
    Status.WAITING: "run.waiting",
    Status.COMPLETED: "run.completed",
    Status.FAILED: "run.failed",
    Status.TIMED_OUT: "run.timed_out",
    Status.CANCELLED: "run.cancelled",
}
EXECUTION_EVENT = {
    "running": "started",
    "succeeded": "completed",
    "failed": "failed",
    "unknown": "unknown",
    "denied": "denied",
    "not_started": "not_started",
}
logger = logging.getLogger(__name__)


def note_observation_failure():
    # A broken optional log handler must not interrupt the business transaction.
    try:
        logger.warning("Harness event unavailable; use authoritative Run query")
    except Exception:
        pass


def event_cursor(value: str | None) -> int | None:
    if value and len(value) <= 19 and value.isascii() and value.isdecimal():
        number = int(value)
        if number <= 2**63 - 1:
            return number
    return None


def history_is_available(finished_at, now):
    return finished_at is None or finished_at > now - HISTORY_AGE


def public_run_status(run):
    return {
        "status": run.status,
        "assistant_message_id": run.assistant_message_id,
        "result_completeness": run.result_completeness,
    }


class HarnessEvents:
    def __init__(self, sessions, conninfo: str, *, include_interactions=False):
        self.sessions = sessions
        self.conninfo = conninfo
        self.include_interactions = include_interactions
        self.preview = HarnessPreview(conninfo)
        self._listeners = asyncio.Semaphore(MAX_LISTENERS)

    async def _run(self, db, scope, run_id):
        run = await db.scalar(
            select(AgentRun)
            .where(
                *scope.predicates(),
                AgentRun.id == run_id,
                AgentRun.protocol_version == RunProtocol.HARNESS,
            )
            .execution_options(populate_existing=True)
        )
        if run is None:
            raise ChatRunError("run_not_found", "执行记录不存在", 404)
        return run

    async def append(
        self,
        db,
        scope,
        run_id: int,
        generation: int,
        *,
        execution_id: UUID | None = None,
        attempt: int | None = None,
        approval_id: int | None = None,
        project_action: str | None = None,
        todos: list[dict] | None = None,
    ) -> int | None:
        """Publish an authorized observation from a durable business record or Graph checkpoint."""
        await require_owner(db, scope, lock=True)
        run = await self._run(db, scope, run_id)
        root_id = run.parent_run_id or run.id
        root = run if root_id == run.id else await self._run(db, scope, root_id)
        if (
            root.parent_run_id is not None
            or root.source_conversation_id != run.source_conversation_id
        ):
            raise ChatRunError("execution_not_authorized", "事件不属于该主 Run", 403)
        if root.id != run.id and (
            root.status != Status.RUNNING
            or not await db.scalar(
                text("""
                SELECT lease_expires_at > clock_timestamp()
                FROM agent.agent_runs WHERE id = :root
                """),
                {"root": root.id},
            )
        ):
            raise ChatRunError("execution_not_authorized", "主 Run 执行资格已失效", 403)
        status = Status(run.status)
        active = status == Status.RUNNING and await db.scalar(
            text("""
            SELECT lease_expires_at > clock_timestamp() FROM agent.agent_runs WHERE id = :run
        """),
            {"run": run_id},
        )
        background = False
        if status == Status.WAITING and execution_id is not None and root.id == run.id:
            first = await db.get(RunExecution, (execution_id, 1))
            background = first is not None and first.run_id == run.id and first.background_request is not None
        if run.generation != generation or not (
            active or background
            or (
                execution_id is None
                and (
                    (status == Status.PENDING and generation == 0)
                    or status in (Status.PAUSED, Status.WAITING)
                    or (is_terminal(status) and status in RUN_EVENT)
                )
            )
        ):
            raise ChatRunError("execution_not_authorized", "事件发布资格已失效", 403)
        if todos is not None:
            if not active or execution_id is not None or approval_id is not None:
                raise ChatRunError("execution_not_authorized", "正式计划事件发布资格已失效")
            digest = hashlib.sha256(json.dumps(todos, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
            last = await db.scalar(text("""
                SELECT data->>'fingerprint' FROM agent.run_events
                WHERE root_run_id=:root AND run_id=:run AND event_type='todo.updated'
                ORDER BY seq DESC LIMIT 1
            """), {"root": root_id, "run": run_id})
            if last == digest:
                return None
            event_type = "todo.updated"
            data = {"fingerprint": digest, "total": len(todos),
                    "completed": sum(item["status"] == "completed" for item in todos)}
        elif approval_id is not None:
            if execution_id is not None:
                raise ChatRunError("execution_not_authorized", "事件身份冲突")
            row = await db.scalar(select(Approval).where(Approval.id == approval_id,
                Approval.run_id == run.id, Approval.user_id == scope.user_id,
                Approval.source_conversation_id == scope.conversation_id))
            if row is None:
                raise ChatRunError("execution_not_authorized", "事件缺少原审批记录", 403)
            event_type = ("approval.invalidated" if row.status == "invalidated" else
                          "approval.consumed" if row.consumed_at is not None else
                          "approval.required" if row.status == "pending" else f"approval.{row.status}")
            data = {"approval_id": row.id, "kind": row.request_kind, "status": row.status,
                    "consumed": row.consumed_at is not None}
        elif execution_id is None:
            event_type, data = RUN_EVENT[status], public_run_status(run)
        else:
            row = await db.scalar(
                select(RunExecution).where(
                    RunExecution.execution_id == execution_id,
                    RunExecution.attempt == attempt,
                    RunExecution.run_id == run_id,
                    RunExecution.run_generation == generation,
                )
            )
            if row is None or row.status not in EXECUTION_EVENT:
                raise ChatRunError(
                    "execution_not_authorized", "事件缺少当前执行记录", 403
                )
            event_type = f"{row.kind}.{EXECUTION_EVENT[row.status]}"
            data = {
                "execution_id": str(row.execution_id),
                "attempt": row.attempt,
                "status": row.status,
                "operation": row.operation if row.kind == "tool" else None,
                "error_code": row.error_code if row.kind == "tool" else None,
                "input_tokens": row.actual_input_tokens,
                "output_tokens": row.actual_output_tokens,
            }
            if (row.operation == 'project_locate' and row.status == 'succeeded' and row.result
                    and row.result.get('data', {}).get('authorized') is False):
                data['outcome'] = 'folder_not_authorized'
            if row.operation == 'execute_command' and row.result and row.result.get('exit_code') not in (None, 0):
                data['outcome'] = 'command_nonzero'
            if row.operation == 'project_locate' and project_action in ('desktop', 'documents', 'downloads'):
                data['action'] = project_action
            if row.operation == 'project_file' and isinstance(project_action, str):
                from app.workspace.runtime.project_tool import PROJECT_OPERATIONS
                if project_action in PROJECT_OPERATIONS:
                    data['action'] = project_action
            if row.kind == 'model' and row.status == 'succeeded' and row.result:
                from app.harness.runtime.reply_channels import progress_sentence
                note = row.result.get('progress')
                if isinstance(note, str) and progress_sentence(note):
                    data['progress'] = note
                if row.result.get('phase') == 'answer':
                    data['phase'] = 'answer'
        # All P1 writers acquire conversation then Run/ledger locks. This update
        # serializes the same root across connections through actual commit.
        seq = await db.scalar(
            text("""
            UPDATE agent.agent_runs SET last_event_seq = last_event_seq + 1
            WHERE id = :root AND generation = :root_generation
            RETURNING last_event_seq
        """),
            {"root": root_id, "root_generation": root.generation},
        )
        if seq is None:
            raise ChatRunError(
                "execution_not_authorized", "主 Run 事件发布资格已失效", 403
            )
        await db.execute(
            text("""
            INSERT INTO agent.run_events (root_run_id, seq, run_id, event_type, data)
            VALUES (:root, :seq, :run, :kind, :data)
        """).bindparams(bindparam("data", type_=JSONB)),
            {
                "root": root_id,
                "seq": seq,
                "run": run_id,
                "kind": event_type,
                "data": data,
            },
        )
        return seq

    async def observe(self, db, scope, run_id: int, generation: int, **execution):
        # Keep business writes intact when observations fail. A savepoint rolls
        # back both the increment and event as a unit.
        try:
            async with db.begin_nested():
                await db.execute(text("SET LOCAL lock_timeout = '500ms'"))
                await self.append(db, scope, run_id, generation, **execution)
                await db.execute(text("SET LOCAL lock_timeout = DEFAULT"))
        except (SQLAlchemyError, ChatRunError, ConversationNotFoundError):
            note_observation_failure()
            return
        try:
            async with db.begin_nested():
                await db.execute(
                    text("SELECT pg_notify(:channel, '')"), {"channel": CHANNEL}
                )
        except SQLAlchemyError:
            note_observation_failure()

    async def authorize(self, scope, run_id: int):
        async with self.sessions.begin() as db:
            await require_owner(db, scope)
            run = await self._run(db, scope, run_id)
            if run.parent_run_id is not None:
                await self._run(db, scope, run.parent_run_id)

    async def inspection(self, scope, run_id: int, *, before: int | None = None):
        snapshot, _ = await self._inspection(scope, run_id, detail=True, before=before)
        return snapshot

    async def _inspection(self, scope, run_id: int, *, detail=False, before=None):
        async with self.sessions.begin() as db:
            await require_owner(db, scope)
            run = await self._run(db, scope, run_id)
            root_id = run.parent_run_id or run.id
            cursor = await db.scalar(
                text("""
                SELECT last_event_seq FROM agent.agent_runs WHERE id = :root
            """),
                {"root": root_id},
            )
            # Re-read authority after reading the reliable high-water mark.
            run = await self._run(db, scope, run_id)
            # Exclude terminal cleanup and conversation deletion during the
            # authoritative projection, including the separate Saver read.
            if detail and self.include_interactions:
                await require_owner(db, scope, lock=True)
                run = await self._run(db, scope, run_id)
            root = run if root_id == run.id else await self._run(db, scope, root_id)
            batch = None
            if run.status == Status.RUNNING:
                try:
                    batch = self.preview.read(run_id)
                except (OSError, ValueError):
                    note_observation_failure()
                if batch and not (
                    batch["run_id"] == run_id
                    and batch["generation"] == run.generation
                    and run.lease_expires_at is not None
                    and run.lease_expires_at > datetime.now(UTC)
                ):
                    batch = None
            interactions = {}
            state = None
            history_available = history_is_available(root.finished_at, datetime.now(UTC))
            if detail and self.include_interactions:
                interactions.update(approvals=[], planning_available=False, planning_completed=False, todos=[])
            if detail and self.include_interactions and history_available:
                from app.harness.services.harness_approvals import approval_view
                from app.harness.repositories.harness_checkpointer import open_harness_checkpointer
                from app.harness.runtime.harness_model_request import sanitize_reference, known_model_secrets

                rows = (await db.scalars(select(Approval).where(Approval.run_id == run_id,
                    Approval.user_id == scope.user_id, Approval.source_conversation_id == scope.conversation_id
                ).order_by(Approval.id))).all()
                try:
                    async with open_harness_checkpointer(self.conninfo) as saver:
                        checkpoint = await saver.aget_tuple({"configurable": {"thread_id": str(run_id)}})
                        if checkpoint is not None:
                            state = checkpoint.checkpoint.get("channel_values", {})
                except (ChatRunError, OSError, ValueError, PostgresError):
                    note_observation_failure()
                interactions = {"approvals": [approval_view(row) for row in rows],
                                "planning_available": state is not None,
                                "planning_completed": bool(state and state.get("planning_completed")),
                                "todos": sanitize_reference(state.get("todos", []) if state else [], known_model_secrets())}
            if detail and history_available and run.parent_run_id is None and self.include_interactions:
                from sqlalchemy.orm import undefer
                from app.harness.services.subagents import MAX_CHILDREN_PER_RUN

                children = (await db.scalars(select(AgentRun).where(
                    AgentRun.parent_run_id == run.id, *scope.predicates(),
                ).options(undefer(AgentRun.subagent_spec)).order_by(AgentRun.id).limit(MAX_CHILDREN_PER_RUN))).all()
                interactions["subagents"] = [
                    {"run_id": str(child.id), "name": sanitize_reference(child.subagent_spec["name"], known_model_secrets()),
                     "status": child.status, "error_code": child.error_code} for child in children
                ]
            if detail and self.include_interactions:
                from app.harness.services.run_execution_service import ExecutionLimits

                limits = ExecutionLimits()
                artifacts = await self._artifact_projection(db, scope, run)
                statistics = await self._statistics(db, scope, run) if history_available else None
                if statistics is not None:
                    statistics["published_artifacts"] = (
                        sum(row["available"] for row in artifacts) if artifacts is not None else None
                    )
                # Presence of the elected process is not a liveness guarantee. Only
                # report the verified absence of an owner, never infer from wait time.
                worker_missing = None
                if run.status == Status.PENDING:
                    worker_missing = await db.scalar(text("""
                        SELECT NOT EXISTS (SELECT 1 FROM pg_catalog.pg_locks
                          WHERE locktype='advisory' AND granted AND mode='ExclusiveLock'
                            AND database=(SELECT oid FROM pg_database WHERE datname=current_database())
                            AND classid=0 AND objid=:key AND objsubid=1)
                    """), {'key': WORKER_LOCK})
                interactions["observation"] = {
                    "worker_missing": worker_missing,
                    "created_at": run.created_at,
                    "finished_at": run.finished_at,
                    "model_id": run.model_id,
                    "planning_mode": state.get("planning_mode") if state else None,
                    "statistics": statistics,
                    "artifacts": artifacts,
                    "checks": self._check_evidence(run, state, artifacts) if history_available else None,
                    "limits": {"tokens": limits.tokens, "tools": limits.tool_calls},
                    "result_completeness": run.result_completeness,
                    "error_code": run.error_code,
                    "execution_reconciliation_required": run.error_code == "execution_reconciliation_required",
                    "logs": await self._logs(db, scope, run, root_id, cursor, before) if history_available else None,
                }
            return {
                **interactions,
                "run_id": run_id,
                "root_run_id": root_id,
                "cursor": cursor,
                "data": public_run_status(run),
                "history_available": history_available,
                "temporary_output": "available" if batch else "unavailable",
            }, batch

    @staticmethod
    async def _statistics(db, scope, run):
        from app.harness.services.run_execution_service import CHARGED

        task_tree = AgentRun.id == run.id
        if run.parent_run_id is None:
            task_tree = or_(task_tree, AgentRun.parent_run_id == run.id)
        run_scope = (*scope.predicates(), AgentRun.protocol_version == RunProtocol.HARNESS, task_tree)
        attempt = RunExecution
        model = attempt.kind == "model"
        executed = attempt.status.in_(CHARGED)
        measured = attempt.actual_input_tokens.is_not(None) & attempt.actual_output_tokens.is_not(None)
        rows = await db.execute(
            select(
                func.count().filter(attempt.kind == "tool", executed),
                func.count().filter(model, executed),
                func.count(func.distinct(attempt.execution_id)).filter(attempt.status == "failed"),
                func.count().filter(attempt.attempt > 1, executed),
                func.sum(attempt.actual_input_tokens).filter(model, measured),
                func.sum(attempt.actual_output_tokens).filter(model, measured),
                func.sum(attempt.reserved_tokens).filter(model, executed, ~measured, attempt.status != "running"),
                func.sum(attempt.reserved_tokens).filter(model, attempt.status == "running"),
            ).join(AgentRun, AgentRun.id == attempt.run_id).where(
                *run_scope,
                or_(AgentRun.finished_at.is_(None), attempt.created_at < AgentRun.finished_at),
            )
        )
        tools, models, errors, retries, input_tokens, output_tokens, estimated_tokens, reserved_tokens = rows.one()
        active = (await db.execute(
            select(attempt.run_id, attempt.execution_id, attempt.kind, attempt.operation, attempt.started_at)
            .join(AgentRun, AgentRun.id == attempt.run_id)
            .where(*run_scope, AgentRun.finished_at.is_(None), attempt.status == "running",
                   attempt.run_generation == AgentRun.generation,
                   or_(AgentRun.lease_expires_at > func.clock_timestamp(),
                       (AgentRun.status == Status.WAITING) & attempt.background_request.is_not(None)))
            .order_by(attempt.started_at, attempt.execution_id).limit(64)
        )).mappings().all()
        return {
            "tool_attempts": tools, "model_attempts": models, "errors": errors, "retries": retries,
            "input_tokens": input_tokens, "output_tokens": output_tokens,
            "estimated_tokens": estimated_tokens, "reserved_tokens": reserved_tokens,
            "active": [dict(row) for row in active],
            "effective_execution_seconds": await HarnessEvents._execution_seconds(db, run_scope),
        }

    @staticmethod
    async def _execution_seconds(db, run_scope):
        entry = RunExecution
        scope = (*run_scope, entry.started_at.is_not(None),
                 or_(AgentRun.finished_at.is_(None), entry.created_at < AgentRun.finished_at))
        if await db.scalar(select(
            select(entry.execution_id).join(AgentRun, AgentRun.id == entry.run_id)
            .where(*scope, entry.status == "unknown").exists()
        )):
            return None
        ranges = (
            select(func.range_agg(func.tstzrange(entry.started_at, entry.finished_at, "[)")))
            .join(AgentRun, AgentRun.id == entry.run_id)
            .where(*scope, entry.status.in_(("succeeded", "failed")), entry.finished_at >= entry.started_at)
            .scalar_subquery()
        )
        spans = select(func.unnest(ranges).label("span")).subquery()
        total = await db.scalar(select(func.sum(func.extract("epoch", func.upper(spans.c.span) - func.lower(spans.c.span)))))
        return float(total) if total is not None else None

    @staticmethod
    def _check_evidence(run, state, artifacts):
        checks = []
        outcome = state.get("outcome") if state else None
        known_failures = {
            "invalid_model_result": "最终回复格式无效",
            "plan_progress_incomplete": "正式待办未完成",
            "model_output_truncated": "模型输出被截断",
            "model_completion_unconfirmed": "模型结束原因未确认",
            "tool_result_incomplete": "存在未完成的工具结果",
            "folder_not_authorized": "目标文件夹未授权，无法确认交付",
            "artifact_delivery_incomplete": "仍有必需文件未完成正式交付",
        }
        if outcome and is_terminal(Status(run.status)):
            if outcome.get("completeness") == "complete" and run.result_completeness == "complete":
                checks.append({"name": "运行完成条件", "required": True, "result": "passed", "source": "run_checkpoint"})
            code = run.error_code if run.error_code == "artifact_delivery_incomplete" else outcome.get("error_code")
            if code in known_failures and run.error_code == code:
                checks.append({"name": "运行完成条件", "required": True, "result": "failed", "source": "run_checkpoint",
                               "reason": known_failures[code]})
        for row in artifacts or []:
            available = row["available"]
            ref = {"artifact_id": row["artifact_id"], "filename": row["filename"], "sha256": row["sha256"]}
            checks.append({**ref, "name": "发布内容 SHA-256", "required": True, "source": "verified_asset",
                           "result": "passed" if available else "incomplete",
                           "reason": None if available else "产物当前不可用，校验仅保留发布时证据"})
            if row.get("format_check") is not None:
                checks.append({**ref, "name": "发布格式检查", "required": True, "source": "tool_execution",
                               "result": "passed" if available and row["format_check"] else "incomplete",
                               "reason": None if available and row["format_check"] else "产物已停用或登记摘要已变化"})
        return checks

    @staticmethod
    async def _artifact_projection(db, scope, run):
        from app.assets.models.artifact import Artifact
        from app.assets.repositories.artifact_repository import artifact_metadata, published_artifacts
        from app.assets.services.artifact_publication import ARTIFACT_COUNT
        from app.core.config import settings

        if not await db.scalar(text("SELECT to_regclass('agent.artifacts') IS NOT NULL")):
            return None
        task_tree = AgentRun.id == run.id
        if run.parent_run_id is None:
            task_tree = or_(task_tree, AgentRun.parent_run_id == run.id)
        query = published_artifacts(scope.user_id, settings.oss_bucket, include_deleted=True)
        rows = await db.execute(query.where(*scope.predicates(), task_tree)
                                .order_by(Artifact.published_at.desc(), Artifact.asset_id).limit(ARTIFACT_COUNT))
        artifacts = rows.all()
        if not artifacts:
            return []
        from app.assets.models.artifact import PUBLISH_ARTIFACT

        result_rows = (await db.execute(select(RunExecution.execution_id, RunExecution.result).where(
            RunExecution.execution_id.in_([artifact.execution_id for artifact, _ in artifacts]),
            RunExecution.kind == "tool", RunExecution.operation == PUBLISH_ARTIFACT,
            RunExecution.status == "succeeded",
        ))).all()
        recorded = {identity: result for identity, result in result_rows if isinstance(result, dict)}
        projection = []
        for artifact, asset in artifacts:
            data = artifact_metadata(artifact, asset)
            digest = asset.verified_sha256.hex()
            result = recorded.get(artifact.execution_id, {})
            checked = result.get("format_checked") is True and result.get("artifact_id") == str(asset.id)
            data["sha256"] = digest
            data["format_check"] = (result.get("sha256") == digest) if checked else None
            projection.append(data)
        return projection

    @staticmethod
    async def _logs(db, scope, run, root_id, cursor, before):
        result = await db.execute(text("""
            SELECT e.seq, e.run_id, e.event_type, e.recorded_at AS timestamp,
                   CASE WHEN e.event_type LIKE 'tool.%' THEN e.data->>'operation' END AS operation,
                   e.data->>'execution_id' AS execution_id, e.data->'attempt' AS attempt,
                   e.data->>'action' AS action, e.data->>'error_code' AS error_code,
                   e.data->>'progress' AS progress, e.data->>'phase' AS phase, e.data->>'outcome' AS outcome,
                   x.status AS reconciled_status
            FROM agent.run_events AS e JOIN agent.agent_runs AS r ON r.id = e.run_id
            LEFT JOIN agent.run_executions AS x ON e.event_type='tool.unknown' AND x.run_id=e.run_id
              AND x.execution_id::text=e.data->>'execution_id' AND x.attempt::text=e.data->>'attempt'
              AND x.kind='tool' AND x.status IN ('succeeded', 'not_started', 'failed')
            WHERE e.root_run_id = :root AND e.seq <= :cursor
              AND (CAST(:before AS bigint) IS NULL OR e.seq < :before)
              AND r.protocol_version = 2 AND r.user_id = :owner AND r.conversation_id = :conversation
              AND (r.id = :root OR r.parent_run_id = :root)
              AND (CAST(:child AS bigint) IS NULL OR e.run_id = :child)
            ORDER BY e.seq DESC LIMIT :limit
        """), {"root": root_id, "cursor": cursor, "before": before, "owner": scope.user_id,
                "conversation": scope.conversation_id, "child": None if run.id == root_id else run.id,
                "limit": LOG_PAGE_SIZE + 1})
        rows = result.mappings().all()
        return {"items": [dict(row) for row in rows[:LOG_PAGE_SIZE]],
                "next_cursor": rows[LOG_PAGE_SIZE - 1]["seq"] if len(rows) > LOG_PAGE_SIZE else None}

    async def _page(self, scope, run_id, after):
        async with self.sessions.begin() as db:
            await require_owner(db, scope, lock=True)
            run = await self._run(db, scope, run_id)
            root = (
                run
                if run.parent_run_id is None
                else await self._run(db, scope, run.parent_run_id)
            )
            if not history_is_available(root.finished_at, datetime.now(UTC)):
                return []
            events = await db.execute(
                text("""
                SELECT e.version, e.run_id, e.root_run_id, e.seq, e.event_type,
                       e.recorded_at AS timestamp, e.data
                FROM agent.run_events AS e JOIN agent.agent_runs AS r ON r.id = e.run_id
                WHERE e.root_run_id = :root AND e.seq > :after
                  AND r.protocol_version = 2 AND r.user_id = :owner AND r.conversation_id = :conversation
                  AND (r.id = :root OR r.parent_run_id = :root)
                  AND (CAST(:child AS bigint) IS NULL OR e.run_id = :child)
                ORDER BY e.seq LIMIT :limit
            """),
                {
                    "root": root.id,
                    "after": after,
                    "owner": scope.user_id,
                    "conversation": scope.conversation_id,
                    "child": None if run.id == root.id else run.id,
                    "limit": PAGE_SIZE,
                },
            )
            return [dict(event) for event in events.mappings()]

    async def stream(self, scope, run_id: int, after: int | None):
        conn = None
        acquired = not self._listeners.locked()
        if acquired:
            await self._listeners.acquire()
        try:
            if acquired:
                try:
                    conn = await AsyncConnection.connect(
                        self.conninfo, autocommit=True, connect_timeout=3
                    )
                    await conn.execute(f"LISTEN {CHANNEL}")
                except PostgresError:
                    if conn is not None:
                        await conn.close()
                    conn = None
                    note_observation_failure()
            previous = None
            last_batch = None
            while True:
                snapshot, batch = await self._inspection(scope, run_id)
                if (
                    after is None
                    or after > snapshot["cursor"]
                    or not snapshot["history_available"]
                ):
                    after = snapshot["cursor"]
                # Always send/recheck authority, including silent commits with no event.
                if previous != (snapshot["data"], snapshot["history_available"]):
                    yield "run.snapshot", None, snapshot
                    previous = snapshot["data"], snapshot["history_available"]
                page = await self._page(scope, run_id, after)
                for event in page:
                    after = event["seq"]
                    yield event["event_type"], after, event
                if batch is not None and batch != last_batch:
                    yield (
                        "model.delta",
                        None,
                        {
                            key: batch[key]
                            for key in ("run_id", "execution_id", "attempt", "text", "phase") if key in batch
                        },
                    )
                    last_batch = batch
                if len(page) == PAGE_SIZE:
                    continue
                if is_terminal(Status(snapshot["data"]["status"])):
                    return
                if conn is None:
                    await asyncio.sleep(POLL_SECONDS)
                else:
                    try:
                        delay = (
                            min(PREVIEW_POLL, POLL_SECONDS)
                            if snapshot["data"]["status"] == Status.RUNNING
                            else POLL_SECONDS
                        )
                        async with aclosing(
                            conn.notifies(timeout=delay, stop_after=1)
                        ) as notifications:
                            async for _ in notifications:
                                break
                    except PostgresError:
                        await conn.close()
                        conn = None
                        note_observation_failure()
                yield None, None, None  # Heartbeats carry no SSE id.
        finally:
            if acquired:
                self._listeners.release()
            if conn is not None:
                with anyio.CancelScope(shield=True):
                    await conn.close()
