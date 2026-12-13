"""Reclaim eligible terminal Harness history using the official thread API."""

import logging
from datetime import timedelta

from psycopg import Error as PostgresError
from sqlalchemy import delete, func, or_, select, text
from sqlalchemy.exc import SQLAlchemyError

from app.conversation.models.conversation import Conversation
from app.core.agent_run_state import AgentRunStatus as Status
from app.core.agent_run_state import RunProtocol
from app.harness.models.agent_run import AgentRun
from app.harness.models.approval import Approval
from app.assets.models.artifact import Artifact, PUBLISH_ARTIFACT
from app.assets.repositories.artifact_repository import has_pending_publication
from app.harness.models.run_execution import RECLAIMABLE_TOOL_OPERATIONS, RunExecution
from app.harness.services.harness_events import HISTORY_AGE
from app.sandbox.runtime.command_tool import EXECUTE_COMMAND
from app.sandbox.runtime.package_tool import INSTALL_PACKAGES
from app.workspace.runtime.tools import WORKSPACE_OPERATIONS
from app.workspace.runtime.project_tool import PROJECT_FILE, PROJECT_LOCATE, project_records_released
from app.extensions.runtime.install_tools import MANAGED_INSTALLS
from app.tools.services.tool_registry import REMOTE_MCP, PYTHON_TOOL
from app.workspace.services.files import WorkspaceError

logger = logging.getLogger(__name__)
AUDIT_AGE = timedelta(days=30)
TERMINAL = (Status.COMPLETED, Status.FAILED, Status.CANCELLED, Status.TIMED_OUT)


async def cleanup_terminal_history(sessions, saver, preview, *, workspace=None):
    """One transaction per root; failures leave a retryable root identity.

    A surviving conversation is locked before its Run tree, consistently with
    scheduling and inspection. Detached trees cannot acquire execution again.
    Unknown operations or effective interactions protect the entire tree.
    """
    async with sessions.begin() as db:
        candidates = (
            await db.execute(
                select(AgentRun.id, AgentRun.conversation_id)
                .where(
                    AgentRun.protocol_version == RunProtocol.HARNESS,
                    AgentRun.parent_run_id.is_(None),
                    AgentRun.status.in_(TERMINAL),
                    or_(
                        AgentRun.conversation_id.is_(None),
                        AgentRun.finished_at <= func.clock_timestamp() - HISTORY_AGE,
                    ),
                )
                .order_by(AgentRun.id)
            )
        ).all()
    for root_id, conversation_id in candidates:
        try:
            reclaim_user = None
            delegated_storage = []
            async with sessions.begin() as db:
                if conversation_id is not None:
                    await db.scalar(
                        select(Conversation.id)
                        .where(Conversation.id == conversation_id)
                        .with_for_update()
                    )
                runs = (
                    await db.scalars(
                        select(AgentRun)
                        .where(
                            or_(
                                AgentRun.id == root_id,
                                AgentRun.parent_run_id == root_id,
                            ),
                        )
                        .order_by(AgentRun.id)
                        .with_for_update()
                    )
                ).all()
                if not runs or runs[0].id != root_id:
                    continue
                now = await db.scalar(select(func.clock_timestamp()))
                root = runs[0]
                if root.conversation_id is not None and (
                    root.memory_maintenance_status in ("pending", "running")
                    or (root.memory_maintenance_status == "skipped" and root.memory_maintenance_attempt == 0)
                ):
                    continue
                if any(
                    run.status not in TERMINAL
                    or run.finished_at is None
                    or run.lease_expires_at is not None
                    for run in runs
                ):
                    continue
                if (
                    root.conversation_id is not None
                    and root.finished_at > now - HISTORY_AGE
                ):
                    continue
                ids = [run.id for run in runs]
                executions = (
                    await db.scalars(
                        select(RunExecution).where(RunExecution.run_id.in_(ids))
                    )
                ).all()
                reclaimable = (*RECLAIMABLE_TOOL_OPERATIONS, *MANAGED_INSTALLS, REMOTE_MCP, PYTHON_TOOL,
                               PROJECT_FILE, PROJECT_LOCATE, PUBLISH_ARTIFACT)
                if workspace is not None:
                    reclaimable += WORKSPACE_OPERATIONS
                    if workspace.sandbox is not None:
                        reclaimable += (EXECUTE_COMMAND, INSTALL_PACKAGES)
                if any(
                    row.status not in ("succeeded", "failed", "denied", "not_started")
                    or row.finished_at is None
                    or (
                        row.background_request is not None
                        and row.background_consumed_at is None
                    )
                    or (row.kind == "tool" and row.operation not in reclaimable)
                    for row in executions
                ):
                    continue
                approvals = (
                    await db.scalars(select(Approval).where(Approval.run_id.in_(ids)))
                ).all()
                # An applied operation approval may stay approved for audit.
                # The exact execution must also have a known final outcome.
                settled_operations = {
                    (row.run_id, row.execution_id, row.operation)
                    for row in executions
                    if row.kind == "tool" and row.status in ("succeeded", "failed")
                }
                if any(
                    row.status == "pending"
                    or (
                        row.status in ("approved", "provided")
                        and row.consumed_at is None
                    )
                    or (
                        row.request_kind == "operation"
                        and row.status == "approved"
                        and (int(row.request_payload.get("delegated_run_id", row.run_id)), row.target_id, row.request_payload.get("operation"))
                        not in settled_operations
                    )
                    for row in approvals
                ):
                    continue
                if workspace is not None:
                    if await has_pending_publication(db, ids):
                        continue
                    for child in runs[1:]:
                        await db.refresh(child, attribute_names=("subagent_spec",))
                        spec = child.subagent_spec or {}
                        if spec.get("isolated_workspace") and not spec.get("workspace_reclaimed"):
                            delegated_storage.append((child.id, child.user_id))
                    if delegated_storage and root.finished_at > now - HISTORY_AGE:
                        continue
                    try:
                        reclaim_user = await workspace.begin_reclaim(
                            db, root_id, now - HISTORY_AGE
                        )
                    except WorkspaceError as exc:
                        if exc.code == "workspace_retained":
                            continue
                        raise
                if reclaim_user is None and not delegated_storage:
                    # The checkpointer uses a separate connection. On failure the
                    # SQL transaction rolls back; a later scan retries whole threads.
                    for run in reversed(runs):
                        thread_id = str(run.id)
                        has_checkpoint = await db.scalar(
                            text("""
                            SELECT EXISTS (SELECT 1 FROM agent_checkpoint.checkpoints WHERE thread_id = :thread)
                                OR EXISTS (SELECT 1 FROM agent_checkpoint.checkpoint_blobs WHERE thread_id = :thread)
                                OR EXISTS (SELECT 1 FROM agent_checkpoint.checkpoint_writes WHERE thread_id = :thread)
                        """),
                            {"thread": thread_id},
                        )
                        if has_checkpoint:
                            await saver.adelete_thread(thread_id)
                        preview.clear(run.id)
                    await db.execute(
                        text("DELETE FROM agent.run_events WHERE root_run_id = :root"),
                        {"root": root_id},
                    )
                    if root.conversation_id is not None:
                        continue
                    # Detached plan/operation decisions and execution records are
                    # retained for the audit window. Resolved ordinary chat input
                    # with a message FK was disposed of by conversation deletion.
                    cutoff = now - AUDIT_AGE
                    audit_timestamps = [run.finished_at for run in runs]
                    audit_timestamps.extend(row.finished_at for row in executions)
                    audit_timestamps.extend(
                        row.background_consumed_at
                        for row in executions
                        if row.background_consumed_at is not None
                    )
                    audit_timestamps.extend(
                        max(
                            stamp
                            for stamp in (
                                row.created_at,
                                row.decided_at,
                                row.consumed_at,
                            )
                            if stamp is not None
                        )
                        for row in approvals
                    )
                    # Desktop originals live outside Workspace. Keep the
                    # minimum Run and execution identities until the actual
                    # local records can be confirmed released.
                    if any(row.operation == PROJECT_FILE and not project_records_released(row) for row in executions):
                        continue
                    if all(stamp <= cutoff for stamp in audit_timestamps):
                        await db.execute(
                            delete(RunExecution).where(RunExecution.run_id.in_(ids))
                        )
                        await db.execute(
                            delete(Approval).where(Approval.run_id.in_(ids))
                        )
                        executions, approvals = [], []
                    if executions or approvals:
                        continue
                    # Keep the actual parent chain until all dependent children
                    # have been safely reclaimed. The database guard rechecks all
                    # references, including official Checkpoint tables.
                    artifact_runs = set()
                    if await db.scalar(text("SELECT to_regclass('agent.artifacts') IS NOT NULL")):
                        artifact_runs.update(await db.scalars(
                            select(Artifact.run_id).where(Artifact.run_id.in_(ids)).distinct()
                        ))
                    if artifact_runs:
                        artifact_runs.add(root_id)
                    for run in reversed(runs):
                        if run.id not in artifact_runs:
                            await db.execute(delete(AgentRun).where(AgentRun.id == run.id))
            for child_id, user_id in delegated_storage:
                await workspace.reclaim_storage(user_id, child_id)
                async with sessions.begin() as db:
                    child = await db.get(AgentRun, child_id, with_for_update=True)
                    if child is not None:
                        await db.refresh(child, attribute_names=("subagent_spec",))
                        child.subagent_spec = {**child.subagent_spec, "workspace_reclaimed": True}
            if reclaim_user is not None:
                # Next ordinary sweep retires Checkpoint/history after physical reclamation.
                await workspace.finish_reclaim(reclaim_user, root_id)
        except (SQLAlchemyError, PostgresError, OSError, ValueError, WorkspaceError):
            logger.warning("Harness terminal cleanup deferred root=%s", root_id)
