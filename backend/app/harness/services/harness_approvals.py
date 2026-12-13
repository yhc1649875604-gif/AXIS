"""Durable human interaction for the existing Harness Worker and Graph."""

import hashlib
import json
from uuid import NAMESPACE_URL, uuid5

from sqlalchemy import func, or_, select, update

from app.core.agent_run_state import AgentRunStatus as Status, RunProtocol, is_terminal
from app.core.exceptions import ChatRunError
from app.harness.models.approval import Approval
from app.conversation.models.message import Message
from app.harness.models.run_execution import RunExecution
from app.harness.services.run_execution_service import tree_executions
from app.harness.repositories import agent_run_repository as runs
from app.conversation.repositories.message_repository import create_message
from app.conversation.repositories.conversation_repository import require_owner


def fingerprint(value):
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(encoded.encode()).hexdigest()


def approval_view(row):
    return {
        "id": row.id, "run_id": row.run_id, "kind": row.request_kind,
        "target_id": str(row.target_id), "request_hash": row.request_hash,
        "payload": row.request_payload, "status": row.status, "decision": row.decision,
        "response_id": str(row.response_id) if row.response_id else None,
        "consumed": row.consumed_at is not None,
        "decision_payload": row.decision_payload, "decision_reason": row.decision_reason,
    }


async def publication_plan(db, root_id):
    """Use the latest approved plan, preserving a rejected amendment's predecessor."""
    plans = (await db.scalars(select(Approval).where(
        Approval.run_id == root_id, Approval.request_kind == "plan",
    ).order_by(Approval.id.desc()))).all()
    if not plans:
        return None
    approved = next((plan for plan in plans if plan.status == "approved"), None)
    if approved is None or any(plan.status == "pending" for plan in plans):
        raise ChatRunError("planning_required", "正式计划尚未取得当前范围的批准")
    return approved


class HarnessApprovals:
    def __init__(self, scheduling):
        self.scheduling = scheduling
        self.sessions = scheduling.sessions
        self.events = scheduling.events

    async def get_run(self, db, scope, run_id, *, generation=None, background=False):
        await require_owner(db, scope, lock=True)
        run = await runs.get_run(db, scope, run_id=run_id, lock=True)
        if run is None or run.protocol_version != RunProtocol.HARNESS or run.parent_run_id is not None:
            raise ChatRunError("run_not_found", "原主 Run 不存在", 404)
        if generation is not None:
            now = await db.scalar(select(func.clock_timestamp()))
            if (run.generation != generation or not (
                    (run.status == Status.RUNNING and run.lease_expires_at is not None and run.lease_expires_at > now)
                    or (background and run.status == Status.WAITING))):
                raise ChatRunError("execution_not_authorized", "原 Run 无有效推进资格")
        return run

    async def operation_scope(self, db, scope, run_id, generation, *, background=False):
        await require_owner(db, scope, lock=True)
        operation_run = await runs.get_run(db, scope, run_id=run_id, lock=True, include_children=True)
        if operation_run is None:
            raise ChatRunError("run_not_found", "原操作 Run 不存在", 404)
        if operation_run.parent_run_id is None:
            root = await self.get_run(db, scope, run_id, generation=generation, background=background)
            return root, root, ()
        now = await db.scalar(select(func.clock_timestamp()))
        if (operation_run.protocol_version != RunProtocol.HARNESS or operation_run.generation != generation
                or operation_run.status != Status.RUNNING or operation_run.lease_expires_at is None
                or operation_run.lease_expires_at <= now):
            raise ChatRunError("execution_not_authorized", "子 Run 无有效推进资格")
        root = await self.get_run(db, scope, operation_run.parent_run_id)
        return operation_run, root, (Approval.request_payload["delegated_run_id"].astext == str(run_id),)

    @staticmethod
    def scoped(run):
        return (Approval.run_id == run.id, Approval.user_id == run.user_id,
                Approval.source_conversation_id == run.source_conversation_id)

    async def request(self, scope, run_id, generation, *, kind, anchor, payload, target=None):
        from app.harness.runtime.harness_model_request import known_model_secrets, sanitize_reference

        if kind not in ("plan", "operation", "input") or not isinstance(payload, dict) or not payload:
            raise ChatRunError("invalid_interaction", "交互申请格式无效", 422)
        if len(json.dumps(payload, ensure_ascii=False, allow_nan=False).encode()) > 262144:
            raise ChatRunError("interaction_size_limit", "人工交互内容超出可靠保存上限", 422)
        if sanitize_reference(payload, known_model_secrets()) != payload:
            raise ChatRunError("interaction_contains_secret", "申请含有不能保存的凭证", 422)
        key = fingerprint([run_id, kind, anchor])
        target_id = target or uuid5(NAMESPACE_URL, f"harness:interaction:{key}")
        async with self.sessions.begin() as db:
            if kind == "operation":
                operation_run, run, _ = await self.operation_scope(db, scope, run_id, generation)
                if operation_run.parent_run_id is not None:
                    payload = {**payload, "delegated_run_id": str(operation_run.id)}
            else:
                run = operation_run = await self.get_run(db, scope, run_id, generation=generation)
            digest = fingerprint([scope.user_id, scope.conversation_id, run_id, kind, str(target_id), payload])
            row = await db.scalar(select(Approval).where(*self.scoped(run), Approval.request_key == key))
            await self.scheduling.ensure_operation_allowed(db, operation_run)
            if row is not None:
                if row.request_hash != digest:
                    raise ChatRunError("interaction_identity_conflict", "原交互的审核对象发生变化")
                return row
            if kind == "operation":
                from app.harness.services.run_execution_service import ExecutionRequest
                request = ExecutionRequest(scope, run_id, generation, "tool", anchor[0],
                                           payload["operation"], anchor[1])
                if target != request.identity():
                    raise ChatRunError("interaction_identity_conflict", "具体操作未绑定原执行身份")
                rejected = (await db.scalars(select(Approval).where(
                    *self.scoped(run), Approval.request_kind == "operation", Approval.status == "rejected",
                ))).all()
                if any(item.request_payload.get("effect_key") == payload.get("effect_key") for item in rejected):
                    raise ChatRunError("approval_denied", "原主 Run 已拒绝同一操作效果")
            row = Approval(user_id=run.user_id, run_id=run.id, source_conversation_id=scope.conversation_id,
                           request_kind=kind, request_key=key, target_id=target_id,
                           request_payload=payload, request_hash=digest)
            db.add(row)
            await db.flush()
            if self.events is not None:
                await self.events.observe(db, scope, run.id, run.generation, approval_id=row.id)
            return row

    async def list(self, scope, run_id):
        from app.harness.services.harness_events import history_is_available

        async with self.sessions.begin() as db:
            # Delegated operation approvals are also stored on the root Run.
            root = await self.get_run(db, scope, run_id)
            if not history_is_available(root.finished_at, await db.scalar(select(func.clock_timestamp()))):
                raise ChatRunError("history_expired", "审批历史已过期", 410)
            rows = (await db.scalars(select(Approval).where(*self.scoped(root)).order_by(Approval.id))).all()
            return [approval_view(row) for row in rows]

    async def respond(self, scope, run_id, approval_id, data):
        from app.harness.runtime.harness_model_request import known_model_secrets, sanitize_reference
        from app.harness.runtime.harness_planning import normalize_todos

        response = data.model_dump(mode="json")
        if sanitize_reference(response, known_model_secrets()) != response:
            raise ChatRunError("interaction_contains_secret", "请通过可信凭证配置入口处理密钥", 422)
        digest = fingerprint(response)
        async with self.sessions.begin() as db:
            memory_generation = None
            if data.decision == "provide_input":
                from app.conversation.repositories.user_memory_repository import reception_generation
                memory_generation = await reception_generation(db, scope.user_id)
            run = await self.get_run(db, scope, run_id)
            row = await db.scalar(select(Approval).where(*self.scoped(run), Approval.id == approval_id))
            if row is None:
                raise ChatRunError("interaction_not_found", "原人工交互不存在", 404)
            if row.response_id is not None and row.status != "invalidated":
                if row.response_id == data.response_id and row.response_hash == digest:
                    return approval_view(row)
                raise ChatRunError("interaction_already_decided", "人工交互已经收到有效响应")
            if (is_terminal(Status(run.status)) or row.status != "pending"
                    or await self.scheduling.pending_control(db, run.id, ("cancel", "steer"))):
                raise ChatRunError("interaction_invalidated", "原人工交互已失效")
            if data.request_hash != row.request_hash:
                raise ChatRunError("interaction_identity_conflict", "审核内容已变化")
            choices = {"plan": ("approve", "amend_and_approve", "reject", "replan"),
                       "operation": ("approve", "reject"), "input": ("provide_input",)}
            if data.decision not in choices[row.request_kind]:
                raise ChatRunError("invalid_interaction_response", "响应与交互类型不匹配", 422)
            duplicate = await db.scalar(select(Approval.id).where(*self.scoped(run), Approval.response_id == data.response_id))
            if duplicate is not None:
                raise ChatRunError("interaction_response_conflict", "响应身份已用于其他申请")
            if data.decision == "amend_and_approve":
                row.decision_payload = {"todos": normalize_todos(data.todos, row.request_payload["candidate"], str(row.target_id), amendment=True,
                    required_ids=[item["id"] for item in row.request_payload["previous"]])}
                if len(json.dumps(row.decision_payload, ensure_ascii=False).encode()) > 262144:
                    raise ChatRunError("interaction_size_limit", "修改后的计划超出可靠保存上限", 422)
            if data.decision == "provide_input":
                message = await create_message(db, user_id=scope.user_id, conversation_id=scope.conversation_id,
                                               role="user", content_blocks=[{"type": "text", "text": data.text}])
                if message is None:
                    raise ChatRunError("interaction_identity_conflict", "补充输入缺少真实用户消息")
                row.input_message_id = message.id
                row.memory_generation = memory_generation
            row.response_id = data.response_id
            row.response_hash = digest
            row.decision = data.decision
            row.status = {"approve": "approved", "amend_and_approve": "approved", "reject": "rejected",
                          "replan": "rejected", "provide_input": "provided"}[data.decision]
            row.decision_reason = data.reason
            # Avoid an autoflush of the incomplete response before setting its timestamp.
            with db.no_autoflush:
                row.decided_at = await db.scalar(select(func.clock_timestamp()))
            await db.flush()
            if self.events is not None:
                await self.events.observe(db, scope, run.id, run.generation, approval_id=row.id)
            return approval_view(row)

    async def reconsider(self, scope, run_id, approval_id, request_hash):
        """Explicit human change of a consumed rejection only permits a new Ask."""
        async with self.sessions.begin() as db:
            run = await self.get_run(db, scope, run_id)
            row = await db.scalar(select(Approval).where(*self.scoped(run), Approval.id == approval_id))
            if row is None:
                raise ChatRunError("interaction_not_found", "原人工交互不存在", 404)
            if row.request_hash != request_hash:
                raise ChatRunError("interaction_identity_conflict", "原拒绝对象不匹配")
            if (row.request_kind != "operation" or row.decision != "reject"
                    or row.consumed_at is None or row.status not in ("rejected", "invalidated")):
                raise ChatRunError("interaction_not_reconsiderable", "仅可明确变更已消费的具体操作拒绝决定")
            if is_terminal(Status(run.status)) or await self.scheduling.pending_control(db, run.id, ("cancel",)):
                raise ChatRunError("interaction_invalidated", "原 Run 已结束或正在取消")
            if row.status == "rejected":
                row.status = "invalidated"
                await db.flush()
                if self.events is not None:
                    await self.events.observe(db, scope, run.id, run.generation, approval_id=row.id)
            return approval_view(row)

    async def park(self, scope, run_id, generation, *, background=False):
        async with self.sessions.begin() as db:
            run = await self.get_run(db, scope, run_id, generation=generation)
            occupied_query = tree_executions(run.id)
            if background:
                from sqlalchemy.orm import aliased
                first = aliased(RunExecution)
                occupied_query = occupied_query.where(or_(RunExecution.status == "unknown",
                    (RunExecution.run_id == run.id) & ~select(first.execution_id).where(first.execution_id == RunExecution.execution_id,
                        first.attempt == 1, first.background_request.is_not(None)).exists()))
            occupied = await db.scalar(occupied_query.limit(1))
            if occupied is not None:
                run.error_code = "execution_reconciliation_required"
                return False
            run.updated_at = await db.scalar(select(func.clock_timestamp()))
            run.status, run.lease_expires_at = Status.WAITING, None
            await db.flush()
            if self.events is not None:
                await self.events.observe(db, scope, run.id, generation)
            return True

    @staticmethod
    def ready(run_id):
        pending = select(Approval.id).where(Approval.run_id == run_id, Approval.status == "pending").exists()
        answered = select(Approval.id).where(Approval.run_id == run_id, Approval.status.in_(
            ("approved", "rejected", "provided")), Approval.consumed_at.is_(None)).exists()
        return ~pending & answered

    async def resume(self, scope, run_id, lease):
        async with self.sessions.begin() as db:
            await require_owner(db, scope, lock=True)
            await runs.lock_run_admission(db)
            run = await self.get_run(db, scope, run_id)
            if run.status != Status.WAITING or await self.scheduling.pending_control(db, run.id, ("cancel",)):
                return None
            steer = await self.scheduling.pending_control(db, run.id, ("steer",))
            from app.harness.services.run_execution_service import RunExecutionService
            # Do not change the generation of a still-owned background attempt.
            if await db.scalar(tree_executions(run.id).limit(1)) is not None:
                return None
            if not steer and not await db.scalar(select(or_(self.ready(run.id), RunExecutionService.background_ready(run.id)))):
                return None
            if not await runs.running_capacity(db, scope.user_id):
                return None
            now = await db.scalar(select(func.clock_timestamp()))
            run.status, run.generation, run.lease_expires_at = Status.RUNNING, run.generation + 1, now + lease
            run.error_code = None
            run.updated_at = now
            await db.flush()
            if self.events is not None:
                await self.events.observe(db, scope, run.id, run.generation)
            return run

    async def acknowledge(self, scope, run_id, generation, ids):
        """Called only with consumption IDs present in the durable Graph checkpoint."""
        if not ids:
            return
        async with self.sessions.begin() as db:
            _, run, child_scope = await self.operation_scope(db, scope, run_id, generation)
            input_consumed = False
            for key in ids:
                row = await db.scalar(select(Approval).where(*self.scoped(run), *child_scope, Approval.id == key))
                if row is None or (row.status not in ("approved", "rejected", "provided") and row.consumed_at is None):
                    raise ChatRunError("interaction_identity_conflict", "Checkpoint 的交互归属无法确认")
                if row.consumed_at is None and row.decided_at is not None:
                    row.consumed_at = await db.scalar(select(func.clock_timestamp()))
                    input_consumed = input_consumed or row.request_kind == "input"
                    await db.flush()
                    if self.events is not None:
                        await self.events.observe(db, scope, run.id, run.generation, approval_id=row.id)

            if input_consumed:
                # Actual new task input can change the previous operation scope.
                # Preserve all completed decisions/results; require a new valid
                # approval before any further operation with changed scope.
                invalidated = (await db.scalars(update(Approval).where(
                    *self.scoped(run), Approval.request_kind == "operation",
                    Approval.status.in_(("pending", "approved")),
                ).values(status="invalidated").returning(Approval.id))).all()
                if self.events is not None:
                    for approval_id in invalidated:
                        await self.events.observe(db, scope, run.id, generation, approval_id=approval_id)

    async def plan_contract(self, scope, run_id, generation, consumed_ids, todos, *, for_publication=False):
        from app.harness.runtime.harness_planning import plan_identity

        async with self.sessions.begin() as db:
            run = await self.get_run(db, scope, run_id, generation=generation)
            if for_publication:
                row = await publication_plan(db, run.id)
                if row is None and not todos:
                    return False
            else:
                row = await db.scalar(select(Approval).where(
                    *self.scoped(run), Approval.request_kind == "plan", Approval.status == "approved",
                ).order_by(Approval.id.desc()).limit(1))
            if row is None or (row.consumed_at is None and row.id not in consumed_ids):
                raise ChatRunError("approval_required", "当前正式计划缺少可靠批准或尚未应用")
            ordered = row.request_payload.get("ordered", False)
            approved = row.decision_payload["todos"] if row.decision_payload else row.request_payload["candidate"]
            if plan_identity(approved, ordered=ordered) != plan_identity(todos, ordered=ordered):
                raise ChatRunError("interaction_identity_conflict", "正式计划与批准内容不一致")
            return ordered

    async def authorize_operation(self, request, payload, *, required=True):
        async with self.sessions.begin() as db:
            operation_run, run, _ = await self.operation_scope(
                db, request.scope, request.run_id, request.generation, background=request.background,
            )
            await self.scheduling.ensure_operation_allowed(db, operation_run)
            if operation_run.parent_run_id is not None:
                payload = {**payload, "delegated_run_id": str(operation_run.id)}
            rows = (await db.scalars(select(Approval).where(
                *self.scoped(run), Approval.request_kind == "operation"))).all()
            same_effect = [row for row in rows if row.request_payload.get("effect_key") == payload.get("effect_key")]
            if any(row.status == "rejected" for row in same_effect):
                raise ChatRunError("approval_denied", "原主 Run 已拒绝同一操作效果")
            reconsidered = any(row.status == "invalidated" and row.decision == "reject" for row in same_effect)
            if not required and not reconsidered:
                return None
            valid = next((row for row in rows if row.target_id == request.identity() and row.status == "approved"
                          and row.request_payload == payload), None)
            if valid is None:
                raise ChatRunError("approval_required", "缺少当前实际操作的有效批准")
            return valid.id

    async def interrupt_ready(self, scope, run_id, generation, ids):
        """Resume the original Interrupt only after a valid response or Steer."""
        async with self.sessions.begin() as db:
            run = await self.get_run(db, scope, run_id, generation=generation)
            if await self.scheduling.stop_kind(db, run.id):
                return False
            if await self.scheduling.pending_control(db, run.id, ("steer",)):
                return True
            rows = (await db.scalars(select(Approval).where(
                *self.scoped(run), Approval.id.in_(ids),
            ))).all()
            if len(rows) != len(ids):
                raise ChatRunError("interaction_identity_conflict", "原 Interrupt 的审批身份缺失")
            return all(row.status != "pending" for row in rows)

    async def decisions(self, scope, run_id, generation, ids):
        async with self.sessions.begin() as db:
            operation_run, run, child_scope = await self.operation_scope(db, scope, run_id, generation)
            await self.scheduling.ensure_operation_allowed(db, operation_run)
            rows = (await db.scalars(select(Approval).where(
                *self.scoped(run), *child_scope, Approval.id.in_(ids),
            ))).all()
            by_id = {row.id: row for row in rows}
            if len(by_id) != len(ids) or any(row.status not in ("approved", "rejected", "provided") for row in rows):
                raise ChatRunError("interaction_invalidated", "原交互尚未获得全部有效响应")
            return [by_id[key] for key in ids]

    async def input_message(self, scope, run_id, generation, approval_id):
        async with self.sessions.begin() as db:
            run = await self.get_run(db, scope, run_id, generation=generation)
            await self.scheduling.ensure_operation_allowed(db, run)
            row = await db.scalar(select(Approval).where(*self.scoped(run), Approval.id == approval_id))
            if row is None or row.request_kind != "input" or row.status != "provided" or row.decision != "provide_input":
                raise ChatRunError("interaction_invalidated", "补充输入无效")
            message = await db.scalar(select(Message).where(Message.id == row.input_message_id,
                Message.conversation_id == scope.conversation_id, Message.role == "user"))
            if message is None:
                raise ChatRunError("interaction_identity_conflict", "补充输入缺少真实用户消息")
            return message

    async def invalidate(self, db, run):
        from app.harness.repositories.agent_run_repository import RunScope

        ids = (await db.scalars(update(Approval).where(Approval.run_id == run.id,
            Approval.status.in_(("pending", "approved", "provided")),
            or_(Approval.consumed_at.is_(None), Approval.request_kind == "operation"))
            .values(status="invalidated").returning(Approval.id))).all()
        if self.events is not None:
            scope = RunScope(run.user_id, run.source_conversation_id)
            for approval_id in ids:
                await self.events.observe(db, scope, run.id, run.generation, approval_id=approval_id)
