"""Harness 执行身份及配额。所有准入和结算事务在实际操作之外结束。"""

import asyncio
import hashlib
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import timedelta
from typing import Literal
from uuid import NAMESPACE_URL, uuid5

from sqlalchemy import and_, func, or_, select, text
from sqlalchemy.orm import aliased

from app.core.agent_run_state import AgentRunStatus, RunProtocol
from app.core.exceptions import ChatRunError, ConversationNotFoundError
from app.harness.models.agent_run import AgentRun
from app.harness.models.run_execution import RunExecution
from app.harness.models.run_request import RunRequest
from app.harness.repositories.agent_run_repository import RunScope, get_run
from app.conversation.repositories.conversation_repository import require_owner

Kind = Literal["model", "tool"]
OCCUPIED = ("running", "unknown")
CHARGED = ("running", "unknown", "succeeded", "failed")
MAX_ATTEMPTS = {"model": 3, "tool": 2}
RECEIPT_WINDOW = timedelta(seconds=120)


def tree_executions(root_id, states=OCCUPIED):
    """Use the same ownership boundary for admission, recovery, stop and finalization."""
    child = aliased(AgentRun)
    children = select(child.id).where(child.parent_run_id == root_id).correlate_except(child)
    return select(RunExecution.execution_id).where(
        (RunExecution.run_id == root_id) | RunExecution.run_id.in_(children),
        RunExecution.status.in_(states),
    ).correlate_except(RunExecution)


def safe_retry_allowed(row) -> bool:
    return (
        row.attempt < MAX_ATTEMPTS[row.kind]
        and row.error_code == "safe_retry"
        and row.status in ("failed", "not_started")
    )


@dataclass(frozen=True)
class ExecutionLimits:
    tokens: int = 2_000_000
    model_calls: int = 100
    tool_calls: int = 200
    model_slots: int = 6
    maintenance_tokens: int = 300_000
    maintenance_model_calls: int = 3
    tool_slots: int = 10
    model_seconds: float = 300
    tool_seconds: float = 60
    wait_seconds: float = 600


@dataclass(frozen=True)
class ExecutionRequest:
    scope: RunScope
    run_id: int
    generation: int
    kind: Kind
    message_id: str
    operation: str
    tool_call_id: str | None = None
    reserved_tokens: int = 0
    background: bool = False
    auxiliary_model: bool = False
    maintenance_attempt: int | None = None
    project_action: str | None = None
    local_model_delivery: bool = False

    def identity(self):
        return uuid5(NAMESPACE_URL, f"harness:run:{self.run_id}:{self.kind}:{self.key()}")

    def key(self) -> str:
        if (
            not self.message_id
            or len(self.message_id) > 256
            or not 0 < len(self.operation) <= 64
            or self.kind not in ("model", "tool")
            or (self.auxiliary_model and self.kind != "model")
            or (self.maintenance_attempt is not None and (not self.auxiliary_model or not 1 <= self.maintenance_attempt <= 3))
            or (
                self.kind == "tool"
                and (
                    not self.tool_call_id
                    or len(self.tool_call_id) > 256
                    or self.reserved_tokens != 0
                )
            )
            or (
                self.kind == "model"
                and (
                    self.tool_call_id is not None
                    or not 0 < self.reserved_tokens <= 2**31 - 1
                )
            )
        ):
            raise ValueError("执行身份或预算预留无效")
        identity = json.dumps(
            [self.message_id, self.tool_call_id], separators=(",", ":")
        )
        return hashlib.sha256(identity.encode()).hexdigest()


@dataclass(frozen=True)
class ExecutionOutcome:
    status: Literal["succeeded", "failed", "unknown", "not_started"]
    result: dict | None = None
    code: str | None = None
    usage: tuple[int, int] | None = None


@dataclass(frozen=True)
class ExecutionDecision:
    row: RunExecution
    granted: bool = False


class RunExecutionService:
    def __init__(
        self, sessions, limits: ExecutionLimits = ExecutionLimits(), *, events=None
    ):
        self.sessions = sessions
        self.limits = limits
        self.events = events
        self.require_worker = None
        self.start_guard = None

    async def _require_lease(self, db, request):
        await require_owner(db, request.scope, lock=True)
        run = await get_run(db, request.scope, run_id=request.run_id, lock=True, include_children=True)
        now = await db.scalar(select(func.clock_timestamp()))
        if (
            run is None
            or run.protocol_version != RunProtocol.HARNESS
            or run.generation != request.generation
            or not (
                (run.status == AgentRunStatus.RUNNING and run.lease_expires_at is not None
                 and run.lease_expires_at > now)
                or (request.background and run.status == AgentRunStatus.WAITING)
                or (request.maintenance_attempt is not None and run.finished_at is not None
                    and run.memory_maintenance_status == "running"
                    and run.memory_maintenance_attempt == request.maintenance_attempt
                    and run.memory_maintenance_lease_until is not None and run.memory_maintenance_lease_until > now)
            )
            or (request.kind == "model" and not request.auxiliary_model and run.model_id != request.operation)
        ):
            raise ChatRunError("execution_not_authorized", "当前 Run 无有效执行资格")
        return run

    async def remaining_summary_tokens(self, request):
        """Snapshot for request sizing. reserve() still performs atomic admission."""
        async with self.sessions.begin() as db:
            run = await self._require_lease(db, request)
            latest = await self.latest_attempt(db, request.identity())
            if latest is not None:
                # Resume the same waiting or completed operation with its original
                # reservation. The ledger still checks live limits before dispatch.
                return latest.reserved_tokens, True
            root_id = run.parent_run_id or run.id
            charged = await db.scalar(select(func.coalesce(func.sum(func.coalesce(
                RunExecution.actual_input_tokens + RunExecution.actual_output_tokens,
                RunExecution.reserved_tokens,
            )), 0)).join(AgentRun, AgentRun.id == RunExecution.run_id).where(
                or_(AgentRun.id == root_id, AgentRun.parent_run_id == root_id),
                RunExecution.kind == "model", RunExecution.status.in_(CHARGED),
                or_(AgentRun.finished_at.is_(None), RunExecution.created_at < AgentRun.finished_at),
            ))
            return max(0, self.limits.tokens - charged), False

    async def _capacity(self, db, root_run_id, kind, tokens, *, maintenance=False):
        limits = self.limits
        entry = RunExecution
        charge = func.coalesce(
            entry.actual_input_tokens + entry.actual_output_tokens,
            entry.reserved_tokens,
        )
        actual = entry.status != "running"
        model = entry.kind == "model"
        tool = entry.kind == "tool"
        (
            spent_tokens,
            held_tokens,
            spent_models,
            held_models,
            spent_tools,
            held_tools,
        ) = (
            await db.execute(
                select(
                    func.coalesce(func.sum(charge).filter(and_(model, actual)), 0),
                    func.coalesce(func.sum(charge).filter(and_(model, ~actual)), 0),
                    func.count().filter(and_(model, actual)),
                    func.count().filter(and_(model, ~actual)),
                    func.count().filter(and_(tool, actual)),
                    func.count().filter(and_(tool, ~actual)),
                )
                .select_from(entry)
                .join(AgentRun, AgentRun.id == entry.run_id)
                .where(
                    or_(
                        AgentRun.id == root_run_id,
                        AgentRun.parent_run_id == root_run_id,
                    ),
                    entry.status.in_(CHARGED),
                    entry.created_at >= AgentRun.finished_at if maintenance else or_(
                        AgentRun.finished_at.is_(None), entry.created_at < AgentRun.finished_at
                    ),
                )
            )
        ).one()
        token_limit = limits.maintenance_tokens if maintenance else limits.tokens
        model_limit = limits.maintenance_model_calls if maintenance else limits.model_calls
        if (
            spent_tokens >= token_limit
            or spent_tokens + tokens > token_limit
            or spent_models >= model_limit
            or spent_tools >= limits.tool_calls
        ):
            return "denied"
        if (
            spent_tokens + held_tokens + tokens > token_limit
            or spent_models + held_models >= model_limit
            or spent_tools + held_tools >= limits.tool_calls
        ):
            return "waiting"
        occupied = await db.scalar(
            select(func.count())
            .select_from(entry)
            .where(entry.kind == kind, entry.status.in_(OCCUPIED))
        )
        slots = limits.model_slots if kind == "model" else limits.tool_slots
        return "waiting" if occupied >= slots else "running"

    async def _wait_deadline(self, db, request, created_at):
        deadline = created_at + timedelta(seconds=self.limits.wait_seconds)
        if self.start_guard is None:
            return deadline
        history = await db.execute(
            select(RunRequest.kind, RunRequest.resolved_at).distinct().where(
                RunRequest.run_id == request.run_id, RunRequest.status == "applied",
                RunRequest.kind.in_(("pause", "resume")),
            ).order_by(RunRequest.resolved_at, RunRequest.kind)
        )
        paused_at = None
        for kind, at in history:
            if kind == "pause":
                paused_at = at
            elif paused_at is not None:
                if at > created_at:
                    deadline += at - max(created_at, paused_at)
                paused_at = None
        return deadline

    async def _validate_start(self, request, row):
        if self.start_guard is None and request.maintenance_attempt is None:
            return True
        async with self.sessions.begin() as db:
            run = await self._require_lease(db, request)
            reserved = await db.get(
                RunExecution, (row.execution_id, row.attempt), with_for_update=True
            )
            if (
                reserved is None
                or reserved.status != "running"
                or reserved.run_generation != request.generation
            ):
                raise ChatRunError("execution_not_authorized", "该执行没有有效的占用记录")
            try:
                if self.start_guard is not None and request.maintenance_attempt is None:
                    await self.start_guard(db, run)
            except ChatRunError as exc:
                if exc.code not in {'run_control_pending', 'execution_reconciliation_required'}:
                    raise
                # Reservation succeeded, but the operation callback has not started.
                reserved.status, reserved.started_at = "waiting", None
                return False
            if self.events is not None and run.parent_run_id is None and request.maintenance_attempt is None:
                await self.events.observe(
                    db, request.scope, run.id, run.generation, execution_id=row.execution_id, attempt=row.attempt,
                    project_action=request.project_action,
                )
            return True

    async def accept_background(self, request: ExecutionRequest, metadata: dict, *, on_accept=None):
        """Register a trusted background invocation before acknowledging its tool call."""
        from app.harness.runtime.harness_model_request import known_model_secrets, sanitize_reference

        if request.kind != "tool" or request.background:
            raise ValueError("后台受理必须来自原工具调用")
        key = request.key()
        if (metadata.get("message_id") != request.message_id
                or metadata.get("tool_call_id") != request.tool_call_id
                or not isinstance(metadata.get("arguments"), dict)
                or sanitize_reference(metadata, known_model_secrets()) != metadata):
            raise ChatRunError("invalid_input", "后台恢复参数不符合原调用契约")
        async with self.sessions.begin() as db:
            run = await self._require_lease(db, request)
            if self.start_guard is not None:
                await self.start_guard(db, run)
            await db.execute(text("LOCK TABLE agent.run_executions IN SHARE ROW EXCLUSIVE MODE"))
            first = await db.scalar(select(RunExecution).where(
                RunExecution.run_id == run.id, RunExecution.kind == request.kind,
                RunExecution.invocation_key == key, RunExecution.attempt == 1,
            ))
            if first is not None:
                if first.operation != request.operation or first.background_request != metadata:
                    raise ChatRunError("execution_identity_conflict", "后台受理参数与原逻辑调用不一致")
                return first.execution_id
            row = RunExecution(
                execution_id=request.identity(), attempt=1, run_id=run.id,
                kind=request.kind, invocation_key=key, operation=request.operation,
                run_generation=request.generation, status="waiting", reserved_tokens=0,
                background_request=metadata,
            )
            db.add(row)
            if on_accept is not None:
                await on_accept(db, run, row.execution_id)
            await db.flush()
            return row.execution_id

    @staticmethod
    async def latest_attempt(db, execution_id):
        return await db.scalar(select(RunExecution).where(
            RunExecution.execution_id == execution_id,
        ).order_by(RunExecution.attempt.desc()).limit(1))

    @staticmethod
    def background_pending(run_id):
        first, last, newer = (aliased(RunExecution) for _ in range(3))
        return select(first.execution_id).join(last, last.execution_id == first.execution_id).where(
            first.run_id == run_id, first.attempt == 1, first.background_request.is_not(None),
            first.background_consumed_at.is_(None),
            ~select(newer.execution_id).where(newer.execution_id == last.execution_id,
                newer.attempt > last.attempt).exists(),
            or_(last.status.in_(("waiting", "running", "unknown")),
                and_(last.status.in_(("failed", "not_started")), last.error_code == "safe_retry",
                     last.attempt < MAX_ATTEMPTS["tool"])),
        ).exists()

    @classmethod
    def background_ready(cls, run_id):
        accepted = select(RunExecution.execution_id).where(
            RunExecution.run_id == run_id, RunExecution.attempt == 1,
            RunExecution.background_request.is_not(None), RunExecution.background_consumed_at.is_(None),
        ).exists()
        return accepted & ~cls.background_pending(run_id)

    @staticmethod
    async def close_background_retries(db, run_id, code):
        from sqlalchemy import update
        first, newer = aliased(RunExecution), aliased(RunExecution)
        await db.execute(update(RunExecution).where(
            RunExecution.run_id == run_id, RunExecution.status.in_(("failed", "not_started")),
            RunExecution.error_code == "safe_retry", RunExecution.attempt < MAX_ATTEMPTS["tool"],
            select(first.execution_id).where(first.execution_id == RunExecution.execution_id,
                first.attempt == 1, first.background_request.is_not(None)).exists(),
            ~select(newer.execution_id).where(newer.execution_id == RunExecution.execution_id,
                newer.attempt > RunExecution.attempt).exists(),
        ).values(error_code=code))

    async def background_candidates(self):
        first, last, newer = (aliased(RunExecution) for _ in range(3))
        async with self.sessions.begin() as db:
            return (await db.execute(select(first, AgentRun).join(AgentRun, AgentRun.id == first.run_id)
                .join(last, last.execution_id == first.execution_id).where(
                    first.attempt == 1, first.background_request.is_not(None), first.background_consumed_at.is_(None),
                    first.operation != "delegate_task",
                    AgentRun.protocol_version == RunProtocol.HARNESS,
                    AgentRun.parent_run_id.is_(None),
                    ~tree_executions(AgentRun.id, ('unknown',)).exists(),
                    or_(AgentRun.status == AgentRunStatus.WAITING,
                        and_(AgentRun.status == AgentRunStatus.RUNNING, AgentRun.lease_expires_at > func.clock_timestamp())),
                    ~select(newer.execution_id).where(newer.execution_id == last.execution_id,
                        newer.attempt > last.attempt).exists(),
                    or_(last.status == "waiting", and_(last.status.in_(("failed", "not_started")),
                        last.error_code == "safe_retry", last.attempt < MAX_ATTEMPTS["tool"])),
                    ~select(RunRequest.id).where(RunRequest.run_id == AgentRun.id,
                        RunRequest.status == "pending", RunRequest.kind.in_(("cancel", "pause", "steer"))).exists(),
                ).order_by(first.created_at, first.execution_id).limit(self.limits.tool_slots))).all()

    async def background_results(self, scope, run_id, generation, consumed):
        """Acknowledge IDs already persisted by the safe Graph node; read new terminal results."""
        request = ExecutionRequest(scope, run_id, generation, "tool", "background-results", "background_results", "read")
        async with self.sessions.begin() as db:
            run = await self._require_lease(db, request)
            await db.execute(text("LOCK TABLE agent.run_executions IN SHARE ROW EXCLUSIVE MODE"))
            rows = (await db.scalars(select(RunExecution).where(
                RunExecution.run_id == run.id, RunExecution.attempt == 1,
                RunExecution.background_request.is_not(None),
            ).order_by(RunExecution.created_at, RunExecution.execution_id))).all()
            known = {str(row.execution_id) for row in rows}
            if not set(consumed) <= known:
                raise ChatRunError("execution_identity_conflict", "Checkpoint 后台结果归属无效")
            results = {}
            pending = []
            for first in rows:
                task_id = str(first.execution_id)
                last = await self.latest_attempt(db, first.execution_id)
                durable = last.status in ("succeeded", "failed", "denied", "not_started") and not safe_retry_allowed(last)
                if task_id in consumed:
                    if not durable:
                        raise ChatRunError("execution_identity_conflict", "后台任务尚无可确认结果")
                    if first.background_consumed_at is None:
                        first.background_consumed_at = await db.scalar(select(func.clock_timestamp()))
                elif first.background_consumed_at is not None:
                    raise ChatRunError("checkpoint_unavailable", "已确认后台结果未出现在原 Checkpoint")
                elif durable:
                    from app.harness.runtime.harness_model_request import known_model_secrets, sanitize_reference
                    result = last.result
                    available = (result is None or (len(json.dumps(result, ensure_ascii=False).encode()) <= 4096
                        and sanitize_reference(result, known_model_secrets()) == result))
                    results[task_id] = {"status": last.status if available else "failed", "attempt": last.attempt,
                                        "result": result if available else None,
                                        "error": last.error_code if available else "background_result_unavailable"}
                else:
                    pending.append(task_id)
            return results, pending

    async def reserve(
        self,
        request: ExecutionRequest,
        *,
        retry_after: int | None = None,
        denial: Literal["tool_denied", "invalid_input", "tool_input_too_large"] | None = None,
    ) -> ExecutionDecision:
        key = request.key()
        async with self.sessions.begin() as db:
            run = await self._require_lease(db, request)
            # 锁顺序固定为会话、Run、台账。事务提交后，才允许触发模型或工具。
            await db.execute(
                text("LOCK TABLE agent.run_executions IN SHARE ROW EXCLUSIVE MODE")
            )
            row = await db.scalar(
                select(RunExecution)
                .where(
                    RunExecution.run_id == request.run_id,
                    RunExecution.kind == request.kind,
                    RunExecution.invocation_key == key,
                )
                .order_by(RunExecution.attempt.desc())
                .limit(1)
            )
            if row is not None and row.operation != request.operation:
                raise ChatRunError(
                    "execution_identity_conflict", "同一执行身份已绑定其他操作"
                )
            first = await db.get(RunExecution, (row.execution_id, 1)) if row is not None else None
            accepted = first is not None and first.background_request is not None
            if accepted != request.background:
                raise ChatRunError("execution_identity_conflict", "后台执行须使用原受理记录及 Worker 入口")
            if accepted and (first.background_consumed_at is not None):
                return ExecutionDecision(row)
            now = await db.scalar(select(func.clock_timestamp()))
            if row is not None and row.status != "waiting":
                can_retry = retry_after == row.attempt and safe_retry_allowed(row)
                if not can_retry:
                    return ExecutionDecision(row)
            if self.start_guard is not None and request.maintenance_attempt is None:
                await self.start_guard(db, run)
            if row is None or row.status != "waiting":
                # 服务端派生首个 UUID，并总是复用已登记 UUID。调用方只能提交原消息引用。
                execution_id = (
                    row.execution_id
                    if row is not None
                    else request.identity()
                )
                row = RunExecution(
                    execution_id=execution_id,
                    attempt=1 if row is None else row.attempt + 1,
                    run_id=request.run_id,
                    kind=request.kind,
                    invocation_key=key,
                    operation=request.operation,
                    run_generation=request.generation,
                    status="waiting",
                    reserved_tokens=request.reserved_tokens,
                    created_at=now,
                )
                db.add(row)
            elif row.reserved_tokens != request.reserved_tokens:
                raise ChatRunError(
                    "execution_identity_conflict", "等待中的请求计量发生变化"
                )
            if denial is not None:
                row.status, row.error_code, row.finished_at = "denied", denial, now
            elif (request.maintenance_attempt is not None and row.created_at + timedelta(seconds=10) <= now
                  or await self._wait_deadline(db, request, row.created_at) <= now):
                row.status, row.error_code, row.finished_at = (
                    "not_started",
                    "resource_wait_timeout",
                    now,
                )
            else:
                row.status = await self._capacity(
                    db, run.parent_run_id or run.id, request.kind, request.reserved_tokens,
                    maintenance=request.maintenance_attempt is not None
                )
                row.run_generation = request.generation
                if row.status == "running":
                    row.started_at = now
                elif row.status == "denied":
                    row.error_code, row.finished_at = "execution_budget_exhausted", now
            await db.flush()
            should_observe = row.status not in ("waiting", "running") or (row.status == "running" and self.start_guard is None)
            if self.events and should_observe and run.parent_run_id is None and request.maintenance_attempt is None:
                await self.events.observe(
                    db,
                    request.scope,
                    run.id,
                    request.generation,
                    execution_id=row.execution_id,
                    attempt=row.attempt,
                    project_action=request.project_action,
                )
            return ExecutionDecision(row, row.status == "running")

    async def settle(
        self, request: ExecutionRequest, row: RunExecution, outcome: ExecutionOutcome
    ):
        if (request.run_id, request.kind, request.key(), request.generation) != (
            row.run_id,
            row.kind,
            row.invocation_key,
            row.run_generation,
        ):
            raise ValueError("结算请求与原执行身份不一致")
        if outcome.usage is not None and (
            request.kind != "model"
            or outcome.status not in ("succeeded", "failed")
            or len(outcome.usage) != 2
            or any(type(n) is not int or not 0 <= n <= 2**31 - 1 for n in outcome.usage)
        ):
            raise ValueError("仅记录已确认结束的模型实际用量")
        async with self.sessions.begin() as db:
            can_observe = self.events is not None
            if can_observe:
                try:
                    await require_owner(db, request.scope, lock=True)
                except ConversationNotFoundError:
                    can_observe = False
            run = await get_run(db, request.scope, run_id=request.run_id, lock=True, include_children=True)
            if (
                run is None
                or run.generation != request.generation
                or (run.status != AgentRunStatus.RUNNING
                    and not (request.background and run.status == AgentRunStatus.WAITING)
                    and not (request.maintenance_attempt is not None and run.finished_at is not None
                             and run.memory_maintenance_status == "running"
                             and run.memory_maintenance_attempt == request.maintenance_attempt))
            ):
                raise ChatRunError(
                    "execution_not_authorized", "原执行代次已失效，须核查台账"
                )
            current = await db.get(
                RunExecution, (row.execution_id, row.attempt), with_for_update=True
            )
            if current is None or current.run_generation != request.generation:
                raise ChatRunError("execution_identity_conflict", "无法确认原执行记录")
            if current.status != "running":
                return current
            if outcome.status == "not_started" and outcome.code == "run_control_pending":
                # Authorization detected a control after reservation; the trusted
                # callback confirmed that the actual operation did not start.
                current.status, current.started_at = "waiting", None
                await db.flush()
                return current
            finished_at = await db.scalar(select(func.clock_timestamp()))
            current.status = outcome.status
            current.result = outcome.result
            current.error_code = outcome.code
            if outcome.usage is not None:
                current.actual_input_tokens, current.actual_output_tokens = (
                    outcome.usage
                )
            current.finished_at = finished_at
            await db.flush()
            if can_observe and run.parent_run_id is None and request.maintenance_attempt is None:
                await self.events.observe(
                    db,
                    request.scope,
                    run.id,
                    request.generation,
                    execution_id=current.execution_id,
                    attempt=current.attempt,
                    project_action=request.project_action,
                )
            return current

    async def abandon_wait(self, row: RunExecution):
        async with self.sessions.begin() as db:
            await db.execute(
                text("LOCK TABLE agent.run_executions IN SHARE ROW EXCLUSIVE MODE")
            )
            current = await db.get(
                RunExecution, (row.execution_id, row.attempt), with_for_update=True
            )
            if (
                current is not None
                and current.status == "waiting"
                and current.run_generation == row.run_generation
            ):
                current.finished_at = await db.scalar(select(func.clock_timestamp()))
                current.status, current.error_code = (
                    "not_started",
                    "cancelled_before_start",
                )

    async def execute(
        self,
        request: ExecutionRequest,
        operation: Callable[[RunExecution], Awaitable[ExecutionOutcome]],
        *,
        timeout_seconds: float | None = None,
        tool_effect_uncertain: bool = False,
    ) -> RunExecution:
        retry_after = None
        waiting = None
        remote = request.kind == "model"
        unknown_if_interrupted = remote or tool_effect_uncertain
        while True:
            try:
                if self.require_worker is not None:
                    await self.require_worker()
                decision = await self.reserve(request, retry_after=retry_after)
                row = decision.row
                if not decision.granted:
                    if row.status == "waiting":
                        waiting = row
                        await asyncio.sleep(min(0.25, self.limits.wait_seconds))
                        continue
                    if safe_retry_allowed(row):
                        retry_after = row.attempt
                        continue
                    return row
            except asyncio.CancelledError:
                if waiting is not None:
                    await self.abandon_wait(waiting)
                raise
            if self.require_worker is not None:
                try:
                    await self.require_worker()
                except Exception:
                    await self.settle(
                        request,
                        row,
                        ExecutionOutcome("not_started", code="worker_unavailable"),
                    )
                    raise
            if not await self._validate_start(request, row):
                raise ChatRunError("run_control_pending", "原 Run 有尚待处理的控制或引导")
            try:
                timeout = (
                    timeout_seconds if timeout_seconds is not None else
                    (self.limits.model_seconds if remote else self.limits.tool_seconds)
                )
                async with asyncio.timeout(timeout):
                    outcome = await operation(row)
            except TimeoutError:
                # Only the directly awaited provider adapter opts in.
                # Its callback has unwound and cannot submit a reply or dispatch
                # tools. Charge the reservation; never infer remote usage or retry.
                if remote and request.local_model_delivery:
                    outcome = ExecutionOutcome('failed', code='model_delivery_timeout')
                else:
                    outcome = ExecutionOutcome(
                        "unknown" if unknown_if_interrupted else "failed", code="operation_timeout"
                    )
            except asyncio.CancelledError:
                await self.settle(
                    request,
                    row,
                    ExecutionOutcome(
                        "unknown" if unknown_if_interrupted else "failed", code="operation_cancelled"
                    ),
                )
                raise
            except Exception:
                outcome = ExecutionOutcome(
                    "unknown" if unknown_if_interrupted else "failed", code="operation_error"
                )
            done = await self.settle(request, row, outcome)
            if done.status == "waiting":
                raise ChatRunError("run_control_pending", "原 Run 有尚待处理的控制或引导")
            if done.error_code != "safe_retry":
                return done
            retry_after = done.attempt
