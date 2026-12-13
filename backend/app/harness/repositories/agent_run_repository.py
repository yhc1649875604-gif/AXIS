from dataclasses import dataclass
from datetime import timedelta
from uuid import UUID

from sqlalchemy import case, func, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.agent_run_state import AgentRunStatus, RunProtocol
from app.harness.models.agent_run import AgentRun
from app.harness.models.run_execution import RunExecution

ACTIVE_STATES = (
    AgentRunStatus.PENDING,
    AgentRunStatus.RUNNING,
    AgentRunStatus.WAITING,
    AgentRunStatus.PAUSED,
)
REQUEST_CONFLICT = "uq_agent_runs_request"
ACTIVE_CONFLICT = "ux_agent_runs_active_conversation"
MAX_USER_ACTIVE_RUNS = 10
MAX_PLATFORM_ACTIVE_RUNS = 20
MAX_USER_RUNNING_RUNS = 2
MAX_USER_MEMORY_JOBS = 10
MAX_PLATFORM_MEMORY_JOBS = 40


async def lock_run_admission(db: AsyncSession) -> None:
    # 短事务锁只覆盖数据库准入及写入，不跨模型、工具或等待持有。
    await db.execute(text("LOCK TABLE agent.agent_runs IN SHARE ROW EXCLUSIVE MODE"))


async def active_run_capacity(db: AsyncSession, user_id: int) -> bool:
    platform, user = (
        await db.execute(
            select(func.count(), func.count().filter(AgentRun.user_id == user_id))
            .select_from(AgentRun)
            .where(AgentRun.parent_run_id.is_(None), AgentRun.status.in_(ACTIVE_STATES))
        )
    ).one()
    return platform < MAX_PLATFORM_ACTIVE_RUNS and user < MAX_USER_ACTIVE_RUNS


@dataclass(frozen=True)
class RunScope:
    user_id: int
    conversation_id: int

    def predicates(self):
        return (
            AgentRun.user_id == self.user_id,
            AgentRun.conversation_id == self.conversation_id,
        )


def run_conflict(exc: IntegrityError) -> str | None:
    # asyncpg 包装异常，约束名称由底层 PostgreSQL 驱动提供。
    driver_error = exc.orig.__cause__
    constraint = getattr(driver_error, "constraint_name", None)
    if getattr(driver_error, "sqlstate", None) == "23505" and constraint in (
        REQUEST_CONFLICT,
        ACTIVE_CONFLICT,
    ):
        return constraint
    return None


async def create_run(
    db: AsyncSession,
    scope: RunScope,
    *,
    user_message_id: int,
    request_id: UUID,
    fingerprint: str,
    model_id: str,
    protocol: RunProtocol = RunProtocol.LEGACY,
    memory_generation: int | None = None,
    rag_scope: dict | None = None,
) -> AgentRun:
    run = AgentRun(
        user_id=scope.user_id,
        conversation_id=scope.conversation_id,
        user_message_id=user_message_id,
        client_request_id=request_id,
        request_fingerprint=fingerprint,
        model_id=model_id,
        protocol_version=protocol,
        memory_generation=memory_generation,
        rag_scope=rag_scope,
        fingerprint_version=2 if rag_scope is not None else 1,
        created_at=func.clock_timestamp() if protocol == RunProtocol.HARNESS else None,
        source_conversation_id=(
            scope.conversation_id if protocol == RunProtocol.HARNESS else None
        ),
    )
    db.add(run)
    await db.flush()
    return run


async def get_run(
    db: AsyncSession,
    scope: RunScope,
    *,
    run_id: int | None = None,
    request_id: UUID | None = None,
    lock: bool = False,
    include_children: bool = False,
) -> AgentRun | None:
    if (run_id is None) == (request_id is None):
        raise ValueError("必须且只能按一种 Run 标识查询")
    key = (
        AgentRun.id == run_id
        if run_id is not None
        else AgentRun.client_request_id == request_id
    )
    query = select(AgentRun).where(*scope.predicates(), key)
    if not include_children:
        query = query.where(AgentRun.parent_run_id.is_(None))
    if lock:
        query = query.with_for_update()
    return await db.scalar(query)


async def running_capacity(db: AsyncSession, user_id: int) -> bool:
    running = await db.scalar(
        select(func.count()).select_from(AgentRun).where(
            AgentRun.user_id == user_id, AgentRun.parent_run_id.is_(None),
            AgentRun.status == AgentRunStatus.RUNNING,
        )
    )
    return running < MAX_USER_RUNNING_RUNS


async def claim_run(
    db: AsyncSession,
    scope: RunScope,
    run_id: int,
    lease: timedelta,
    *,
    protocol: RunProtocol = RunProtocol.LEGACY,
) -> AgentRun | None:
    if protocol == RunProtocol.HARNESS:
        await lock_run_admission(db)
        if not await running_capacity(db, scope.user_id):
            return None
    return await db.scalar(
        update(AgentRun)
        .where(
            *scope.predicates(),
            AgentRun.id == run_id,
            AgentRun.protocol_version == protocol,
            AgentRun.parent_run_id.is_(None),
            AgentRun.status == AgentRunStatus.PENDING,
            AgentRun.generation == 0,
        )
        .values(
            status=AgentRunStatus.RUNNING,
            generation=AgentRun.generation + 1,
            lease_expires_at=func.clock_timestamp() + lease,
            updated_at=func.clock_timestamp(),
        )
        .returning(AgentRun)
    )


async def consumed_model_input(db: AsyncSession, run_id: int) -> bool:
    """Require durable evidence that a model actually consumed user input."""
    return bool(await db.scalar(select(select(RunExecution.execution_id).where(
        RunExecution.run_id == run_id,
        RunExecution.kind == "model",
        RunExecution.operation == select(AgentRun.model_id).where(AgentRun.id == run_id).scalar_subquery(),
        (RunExecution.status == "succeeded") | (
            (RunExecution.status == "failed") & (RunExecution.actual_input_tokens > 0)
        ),
    ).exists())))


async def memory_queue_status(db: AsyncSession, user_id: int) -> str:
    # All terminal submissions take this short lock in the same order, after the Run.
    await db.execute(select(func.pg_advisory_xact_lock(1212240462, 43)))
    total, user = (await db.execute(select(func.count(), func.count().filter(AgentRun.user_id == user_id))
        .where(AgentRun.memory_maintenance_status.in_(("pending", "running"))))).one()
    return "pending" if total < MAX_PLATFORM_MEMORY_JOBS and user < MAX_USER_MEMORY_JOBS else "skipped"


async def finish_run(
    db: AsyncSession,
    scope: RunScope,
    run_id: int,
    *,
    current: AgentRunStatus,
    generation: int,
    target: AgentRunStatus,
    assistant_message_id: int | None = None,
    error_code: str | None = None,
    require_lease: bool = False,
    protocol: RunProtocol = RunProtocol.LEGACY,
    result_completeness: str | None = None,
    memory_eligible: bool = False,
) -> AgentRun | None:
    query = update(AgentRun).where(
        *scope.predicates(),
        AgentRun.id == run_id,
        AgentRun.protocol_version == protocol,
        AgentRun.parent_run_id.is_(None),
        AgentRun.status == current,
        AgentRun.generation == generation,
    )
    if require_lease:
        query = query.where(AgentRun.lease_expires_at > func.clock_timestamp())
    maintenance = {}
    if protocol == RunProtocol.HARNESS and (assistant_message_id is not None or memory_eligible):
        maintenance = {
            "memory_maintenance_status": case((AgentRun.memory_generation.is_not(None), await memory_queue_status(db, scope.user_id)), else_=None),
            "memory_maintenance_attempt": case((AgentRun.memory_generation.is_not(None), 0), else_=None),
        }
    return await db.scalar(
        query.values(
            status=target,
            assistant_message_id=assistant_message_id,
            result_completeness=result_completeness,
            error_code=error_code,
            finished_at=func.clock_timestamp(),
            updated_at=func.clock_timestamp(),
            lease_expires_at=None,
            **maintenance,
        ).returning(AgentRun)
    )
