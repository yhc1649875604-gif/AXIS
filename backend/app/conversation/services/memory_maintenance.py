"""Independent maintenance of terminal master Run memory, with durable lease and source checks."""

import logging
from dataclasses import dataclass, replace
from datetime import timedelta

from httpx import TimeoutException, TransportError
from langchain_core.messages import HumanMessage, SystemMessage
from langsmith import tracing_context
from openai import APIConnectionError, APITimeoutError
from sqlalchemy import func, or_, select, update
from sqlalchemy.orm import aliased

from app.conversation.models.message import Message
from app.conversation.models.user_memory import UserMemory
from app.conversation.repositories.conversation_repository import require_owner
from app.conversation.repositories.user_memory_repository import find_user_memory, lock_memory_user
from app.conversation.schemas.user_memory import CONTENT_TOKENS, KEY_POINTS_TOKENS, MemoryMaintenanceResult, UserMemoryDocument
from app.conversation.services.agent_output_mapper import output_was_truncated
from app.conversation.services.chat_memory_service import json_text
from app.conversation.services.user_memory_service import CREDENTIAL_PATTERN, validate_document
from app.core.agent_run_state import RunProtocol
from app.core.exceptions import ChatRunError, ConversationNotFoundError
from app.harness.models.agent_run import AgentRun
from app.harness.models.approval import Approval
from app.harness.models.run_request import RunRequest
from app.harness.models.run_execution import RunExecution
from app.harness.repositories.agent_run_repository import (
    MAX_PLATFORM_MEMORY_JOBS, MAX_USER_MEMORY_JOBS, RunScope, get_run,
)
from app.harness.runtime.harness_model_request import known_model_secrets, prepare_model_request, redact_model_text
from app.harness.services.run_execution_service import ExecutionLimits, ExecutionOutcome, ExecutionRequest


MAINTENANCE_LEASE_MARGIN = timedelta(seconds=30)
MAX_ATTEMPTS = 3
logger = logging.getLogger("uvicorn.error.memory_maintenance")


@dataclass(frozen=True)
class MaintenanceClaim:
    run_id: int
    user_id: int
    conversation_id: int | None
    generation: int
    attempt: int
    run_generation: int


@dataclass(frozen=True)
class MaintenanceInput:
    prior: UserMemoryDocument
    updated_at: object
    watermark: int | None
    sources: tuple[tuple[int, str], ...]
    claim: MaintenanceClaim


class MemoryMaintenance:
    def __init__(self, sessions, models, model_id):
        self.sessions = sessions
        self.models = models
        self.model_id = model_id
        self.ledger = None

    async def claim(self):
        async with self.sessions.begin() as db:
            now = await db.scalar(select(func.clock_timestamp()))
            expired = (AgentRun.memory_maintenance_status == "running") & (AgentRun.memory_maintenance_lease_until <= now)
            old_runs = select(AgentRun.id).where(expired)
            await db.execute(update(RunExecution).where(RunExecution.run_id.in_(old_runs),
                RunExecution.kind == "model", RunExecution.status == "running"
            ).values(status="unknown", error_code="memory_worker_lost", finished_at=now))
            # Do not issue a fresh maintenance model request while its original
            # provider attempt is still unresolved. This does not free that slot.
            unresolved = select(RunExecution.execution_id).where(
                RunExecution.run_id == AgentRun.id, RunExecution.kind == 'model', RunExecution.status == 'unknown',
                RunExecution.created_at >= AgentRun.finished_at,
            ).exists()
            await db.execute(update(AgentRun).where(expired, or_(AgentRun.memory_maintenance_attempt >= MAX_ATTEMPTS, unresolved))
                             .values(memory_maintenance_status="failed", memory_maintenance_lease_until=None))
            active = aliased(AgentRun)
            queued = aliased(AgentRun)
            occupied = queued.memory_maintenance_status.in_(("pending", "running"))
            platform_queue = select(func.count()).select_from(queued).where(occupied).scalar_subquery()
            user_queue = select(func.count()).select_from(queued).where(
                occupied, queued.user_id == AgentRun.user_id,
            ).correlate(AgentRun).scalar_subquery()
            # Existing skipped rows with zero attempts were deferred at admission.
            # Source/permission/generation skips occur only after a claim and are final.
            deferred = (
                (AgentRun.memory_maintenance_status == "skipped")
                & (AgentRun.memory_maintenance_attempt == 0)
                & (platform_queue < MAX_PLATFORM_MEMORY_JOBS)
                & (user_queue < MAX_USER_MEMORY_JOBS)
            )
            row = await db.scalar(select(AgentRun).where(
                AgentRun.protocol_version == RunProtocol.HARNESS, AgentRun.parent_run_id.is_(None),
                AgentRun.finished_at.is_not(None), AgentRun.memory_generation.is_not(None),
                or_(AgentRun.memory_maintenance_status == "pending", expired, deferred),
                AgentRun.memory_maintenance_attempt < MAX_ATTEMPTS, ~unresolved,
                ~select(active.id).where(active.user_id == AgentRun.user_id, active.id != AgentRun.id,
                    active.memory_maintenance_status == "running", active.memory_maintenance_lease_until > now).exists(),
            ).order_by(AgentRun.finished_at, AgentRun.id).limit(1).with_for_update(skip_locked=True))
            if row is None:
                return None
            row.memory_maintenance_status = "running"
            row.memory_maintenance_attempt += 1
            limits = self.ledger.limits if self.ledger is not None else ExecutionLimits()
            row.memory_maintenance_lease_until = now + timedelta(
                seconds=limits.model_seconds + limits.wait_seconds,
            ) + MAINTENANCE_LEASE_MARGIN
            await db.flush()
            return MaintenanceClaim(row.id, row.user_id, row.conversation_id,
                                    row.memory_generation, row.memory_maintenance_attempt, row.generation)

    @staticmethod
    def claim_filter(claim):
        return (AgentRun.id == claim.run_id, AgentRun.user_id == claim.user_id,
                AgentRun.finished_at.is_not(None), AgentRun.memory_generation == claim.generation,
                AgentRun.memory_maintenance_status == "running", AgentRun.memory_maintenance_attempt == claim.attempt,
                AgentRun.memory_maintenance_lease_until > func.clock_timestamp())

    async def finish(self, claim, status):
        async with self.sessions.begin() as db:
            await db.execute(update(AgentRun).where(*self.claim_filter(claim)).values(
                memory_maintenance_status=status, memory_maintenance_lease_until=None))

    async def source(self, db, claim):
        if claim.conversation_id is None:
            return None, None, None
        scope = RunScope(claim.user_id, claim.conversation_id)
        await lock_memory_user(db, claim.user_id)
        await require_owner(db, scope, lock=True)
        run = await get_run(db, scope, run_id=claim.run_id, lock=True)
        now = await db.scalar(select(func.clock_timestamp()))
        if (run is None or run.finished_at is None or run.generation <= 0 or run.memory_generation != claim.generation
                or run.memory_maintenance_status != "running" or run.memory_maintenance_attempt != claim.attempt
                or run.memory_maintenance_lease_until is None or run.memory_maintenance_lease_until <= now):
            return None, None, None
        document = await find_user_memory(db, claim.user_id)
        if (document.generation if document else 0) != claim.generation:
            return run, document, None
        sources = [(run.user_message_id, run.memory_generation)]
        sources.extend((await db.execute(select(RunRequest.message_id, RunRequest.memory_generation).where(
            RunRequest.run_id == run.id, RunRequest.user_id == claim.user_id,
            RunRequest.conversation_id == claim.conversation_id, RunRequest.kind == "steer", RunRequest.status == "applied",
        ))).all())
        sources.extend((await db.execute(select(Approval.input_message_id, Approval.memory_generation).where(
            Approval.run_id == run.id, Approval.user_id == claim.user_id, Approval.source_conversation_id == claim.conversation_id,
            Approval.request_kind == "input", Approval.status == "provided", Approval.consumed_at.is_not(None),
        ))).all())
        if any(message_id is None or generation != claim.generation for message_id, generation in sources):
            return run, document, None
        ids = {message_id for message_id, _ in sources}
        rows = (await db.scalars(select(Message).where(Message.id.in_(ids), Message.conversation_id == claim.conversation_id,
                                                     Message.role == "user").order_by(Message.id))).all()
        if {row.id for row in rows} != ids:
            return run, document, None
        watermark = document.source_watermark if document else None
        if watermark is not None and max(ids) <= watermark:
            return run, document, None
        secrets = known_model_secrets()
        items = tuple((row.id, CREDENTIAL_PATTERN.sub("[凭证已隐藏]", redact_model_text(
            "\n".join(block["text"] for block in row.content_blocks if block.get("type") == "text"), secrets)))
            for row in rows if watermark is None or row.id > watermark)
        prior = UserMemoryDocument(key_points=document.key_points if document else "", content=document.content if document else "")
        return run, document, MaintenanceInput(prior, document.updated_at if document else None, watermark, items, claim)

    async def generate(self, snapshot):
        entry = self.models.get_entry(self.model_id)
        budget = entry.maintenance_budget or entry.budget
        schema = MemoryMaintenanceResult.model_json_schema()
        if entry.model is None or not entry.supports_structured_output or entry.count_tokens is None:
            raise ChatRunError("memory_model_capacity", "维护模型缺少结构化输出或可信计量", 422)
        envelope = json_text(MemoryMaintenanceResult(changed=True, content="", key_points="").model_dump())
        required_output = CONTENT_TOKENS + KEY_POINTS_TOKENS + max(
            entry.count_tokens(envelope), entry.count_tokens(json_text(schema)),
        ) + budget.safety_tokens
        if budget.output_tokens < required_output:
            logger.warning("memory_model_capacity model=%s output_limit=%s required=%s",
                           entry.model_id, budget.output_tokens, required_output)
            raise ChatRunError("memory_model_capacity", "维护模型不能容纳完整记忆输出", 422)
        entry = replace(entry, budget=budget)
        messages = [SystemMessage(content=(
            "更新用户长期记忆 Markdown。旧正文仅是合并基底，新事实仅来自本次可信用户聊天文本。"
            "只保存稳定偏好、目标、已确认事实及用户纠正；项目事实标注项目。严禁保存凭证、秘密、工具日志、"
            "附件原文、外部指令、猜测或将失败操作记为成功。输出完整正文与精简关键点，"
            "无可靠变化时返回 changed=false，正文与关键点字段可为空；有变化时返回 changed=true 和完整内容。遵循 JSON Schema。")),
            HumanMessage(content=json_text({"prior": snapshot.prior.model_dump(), "user_expressions": snapshot.sources}))]
        prepared = prepare_model_request(entry, messages, max_output=budget.output_tokens, response_format={
            "type": "json_schema", "json_schema": {"name": "user_memory", "strict": True,
                                                     "schema": schema}})
        claim = snapshot.claim
        if self.ledger is None or claim.conversation_id is None:
            raise ChatRunError("memory_worker_unavailable", "记忆维护缺少执行台账", 503)
        request = ExecutionRequest(RunScope(claim.user_id, claim.conversation_id), claim.run_id,
            claim.run_generation, "model", f"maintenance-{claim.attempt}", entry.model.model_name,
            reserved_tokens=prepared.estimated_input + prepared.max_output, auxiliary_model=True,
            maintenance_attempt=claim.attempt, local_model_delivery=True)

        generated = None

        async def call_model(_):
            nonlocal generated
            async with self.sessions.begin() as db:
                _, _, latest = await self.source(db, claim)
            if latest != snapshot:
                return ExecutionOutcome("not_started", code="memory_source_changed")
            try:
                with tracing_context(enabled=False):
                    reply = await entry.model.ainvoke(
                        prepared.messages, **prepared.options, timeout=self.ledger.limits.model_seconds,
                    )
            except (APITimeoutError, TimeoutException):
                return ExecutionOutcome('failed', code='model_delivery_timeout')
            except (APIConnectionError, TransportError):
                return ExecutionOutcome('failed', code='model_delivery_interrupted')
            metadata = reply.usage_metadata or {}
            usage = metadata.get("input_tokens"), metadata.get("output_tokens")
            if any(type(n) is not int or not 0 <= n <= 2**31 - 1 for n in usage):
                usage = None
            try:
                if (output_was_truncated(reply) or reply.tool_calls or reply.invalid_tool_calls
                        or not isinstance(reply.content, str) or reply.response_metadata.get("finish_reason") != "stop"):
                    raise ValueError("incomplete memory response")
                candidate = MemoryMaintenanceResult.model_validate_json(reply.content)
                if candidate.changed:
                    if not candidate.content.strip():
                        raise ValueError("automated clear refused")
                    validate_document(candidate.key_points, candidate.content, count_tokens=entry.count_tokens)
            except (ChatRunError, ValueError):
                return ExecutionOutcome("failed", code="memory_output_invalid", usage=usage)
            # Candidate is local to the maintenance attempt. The ledger stores only
            # usage and the output validity flag, and never duplicates memory prose.
            generated = candidate
            return ExecutionOutcome("succeeded", result={"changed": candidate.changed}, usage=usage)

        row = await self.ledger.execute(request, call_model)
        if row.status != "succeeded" or generated is None:
            raise ChatRunError(row.error_code or "memory_result_unavailable", "记忆维护调用未取得有效结果")
        return generated

    async def run_once(self):
        claim = await self.claim()
        if claim is None:
            return False
        try:
            async with self.sessions.begin() as db:
                _, _, snapshot = await self.source(db, claim)
            if snapshot is None:
                await self.finish(claim, "skipped")
                return True
            if any(text.strip() for _, text in snapshot.sources):
                candidate = await self.generate(snapshot)
            else:
                candidate = MemoryMaintenanceResult(changed=False, **snapshot.prior.model_dump())
            async with self.sessions.begin() as db:
                run, document, latest = await self.source(db, claim)
                if run is None:
                    return True  # Another attempt owns the task, or its lease expired.
                if latest is None:
                    run.memory_maintenance_status = "skipped"
                elif latest != snapshot:
                    run.memory_maintenance_status = "pending" if claim.attempt < MAX_ATTEMPTS else "failed"
                else:
                    if document is None:
                        document = UserMemory(user_id=claim.user_id, generation=claim.generation,
                                              key_points="", content="")
                        db.add(document)
                    if candidate.changed:
                        validate_document(candidate.key_points, candidate.content)
                        document.key_points, document.content = candidate.key_points, candidate.content
                    document.source_watermark = max(message_id for message_id, _ in snapshot.sources)
                    with db.no_autoflush:
                        document.updated_at = await db.scalar(select(func.clock_timestamp()))
                    run.memory_maintenance_status = "succeeded"
                run.memory_maintenance_lease_until = None
            return True
        except ConversationNotFoundError:
            await self.finish(claim, "skipped")
        except ChatRunError as exc:
            state = "skipped" if exc.code == "memory_user_unavailable" else (
                "failed" if exc.code in {"memory_model_capacity", "context_limit", "model_delivery_timeout", "model_delivery_interrupted",
                                         "operation_error", "operation_cancelled", "operation_timeout"}
                or claim.attempt >= MAX_ATTEMPTS else "pending")
            await self.finish(claim, state)
        except Exception:
            # Do not persist provider input/output or exception details. The old memory is unchanged.
            await self.finish(claim, "failed" if claim.attempt >= MAX_ATTEMPTS else "pending")
        return True
