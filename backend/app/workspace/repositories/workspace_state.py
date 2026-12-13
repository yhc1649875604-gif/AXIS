"""P3 Workspace metadata on the P2 Run. Loaded only by the P3 service."""

from datetime import timedelta

from sqlalchemy import and_, column, func, or_, select, table, update
from sqlalchemy.dialects.postgresql import JSONB

from app.auth.models.user import User
from app.harness.models.run_execution import RunExecution

OUTPUT_RETENTION = timedelta(days=7)
TERMINAL = ("completed", "failed", "cancelled", "timed_out")

runs = table(
    "agent_runs",
    column("id"),
    column("user_id"),
    column("protocol_version"),
    column("parent_run_id"),
    column("conversation_id"),
    column("finished_at"),
    column("workspace_state"),
    column("generation"),
    column("status"),
    column("error_code"),
    column("subagent_spec", JSONB),
    column("lease_expires_at"),
    schema="agent",
)


async def lock_workspace_run(db, user_id: int, run_id: int, conversation_id: int, *, waiting_result=False, child=False):
    lease = runs.c.lease_expires_at > func.clock_timestamp()
    if waiting_result:
        lease = or_(lease, runs.c.status == "waiting")
    return (
        await db.execute(
            select(
                runs.c.workspace_state,
                runs.c.finished_at,
                runs.c.generation,
                runs.c.status,
                runs.c.parent_run_id,
            )
            .where(
                runs.c.id == run_id,
                runs.c.user_id == user_id,
                runs.c.conversation_id == conversation_id,
                runs.c.protocol_version == 2,
                runs.c.parent_run_id.is_not(None) if child else runs.c.parent_run_id.is_(None),
                lease,
                select(User.id)
                .where(User.id == user_id, User.is_active.is_(True))
                .exists(),
            )
            .with_for_update()
        )
    ).one_or_none()


async def set_workspace_state(db, run_id: int, state: str) -> None:
    await db.execute(
        update(runs).where(runs.c.id == run_id).values(workspace_state=state)
    )


async def lock_terminal_workspace(db, run_id: int):
    return (
        await db.execute(
            select(runs.c.user_id, runs.c.workspace_state, runs.c.finished_at)
            .where(
                runs.c.id == run_id,
                runs.c.protocol_version == 2,
                runs.c.parent_run_id.is_(None),
                runs.c.finished_at.is_not(None),
                runs.c.lease_expires_at.is_(None),
            )
            .with_for_update()
        )
    ).one_or_none()


def retained_workspaces(user_id: int):
    root = runs.alias("root")
    return (
        select(runs.c.id, root.c.id.label("root_id"), root.c.finished_at)
        .select_from(runs.join(root, root.c.id == func.coalesce(runs.c.parent_run_id, runs.c.id)))
        .where(
            root.c.protocol_version == 2,
            root.c.parent_run_id.is_(None),
            root.c.user_id == user_id,
            root.c.status.in_(TERMINAL),
            root.c.lease_expires_at.is_(None),
            root.c.finished_at > func.clock_timestamp() - OUTPUT_RETENTION,
            ~select(RunExecution.execution_id).where(
                RunExecution.run_id == root.c.id,
                RunExecution.operation == "declare_file_delivery",
                RunExecution.status == "succeeded",
            ).exists(),
            runs.c.user_id == user_id,
            runs.c.protocol_version == 2,
            runs.c.status.in_(TERMINAL),
            runs.c.lease_expires_at.is_(None),
            or_(
                and_(runs.c.parent_run_id.is_(None), runs.c.workspace_state == "ready"),
                and_(runs.c.parent_run_id.is_not(None),
                     runs.c.subagent_spec["isolated_workspace"].as_boolean().is_(True),
                     runs.c.subagent_spec["workspace_reclaimed"].as_boolean().is_not(True)),
            ),
            select(User.id).where(User.id == user_id, User.is_active.is_(True)).exists(),
        )
    )


def workspace_tree(root_id):
    return select(runs.c.id).where(or_(runs.c.id == root_id, runs.c.parent_run_id == root_id))


async def has_unsettled_workspace_dependencies(db, root_id):
    tree = workspace_tree(root_id)
    children = runs.alias("child")
    return await db.scalar(select(or_(
        select(children.c.id).where(children.c.parent_run_id == root_id,
            or_(children.c.status.not_in(TERMINAL), children.c.lease_expires_at.is_not(None))).exists(),
        select(RunExecution.execution_id).where(
            RunExecution.run_id.in_(tree),
            or_(RunExecution.status.in_(("running", "unknown", "waiting")),
                RunExecution.background_request.is_not(None) & RunExecution.background_consumed_at.is_(None)),
        ).exists(),
    )))
