import json
from uuid import UUID

from langchain_core.messages import AIMessage
from sqlalchemy import String, func, or_, select, update

from app.assets.repositories.artifact_repository import artifact_recheck_due, artifact_recheck_unresolved
from app.assets.models.artifact import ARTIFACT_PUBLISH, PUBLISH_ARTIFACT
from app.conversation.repositories.conversation_repository import require_owner
from app.conversation.models.message import Message
from app.extensions.runtime.skill_tool import LOAD_SKILL, READ_SKILL_RESOURCE, SKILL_READ
from app.extensions.repositories.user_extensions import user_extensions
from app.tools.services.tool_registry import REMOTE_MCP, REMOTE_MCP_PERMISSION
from app.workspace.runtime.project_tool import PROJECT_ACCESS, PROJECT_FILE
from app.workspace.runtime.tools import WORKSPACE_OPERATIONS, WORKSPACE_READ, WORKSPACE_WRITE
from app.sandbox.runtime.command_tool import EXECUTE_COMMAND, SANDBOX_EXECUTE
from app.core.agent_run_state import AgentRunStatus as Status, RunProtocol
from app.core.exceptions import ChatRunError
from app.core.chat_context_policy import message_tokens
from app.workspace.services.files import RESULT_BYTES, WorkspaceError, relative_parts
from app.harness.models.agent_run import AgentRun
from app.harness.models.approval import Approval
from app.harness.models.run_execution import RunExecution
from app.harness.models.run_request import RunRequest
from app.harness.models.static_subagent import StaticSubagent
from app.harness.repositories.agent_run_repository import RunScope, get_run
from app.harness.runtime.harness_model_request import known_model_secrets, sanitize_reference
from app.harness.runtime.subagent_tool import DELEGATE_TASK
from app.harness.services.harness_approvals import fingerprint
from app.harness.services.run_execution_service import tree_executions
from app.harness.services.static_subagents import static_subagent
from app.rag.runtime.rag_tools import LIST_KNOWLEDGE_BASES, SEARCH_KNOWLEDGE_BASE
from app.rag.schemas.run_scope import RagScope
from app.rag.services.rag_outbound_citations import verify_run_evidence

CHILD_PERMISSIONS = {
    LIST_KNOWLEDGE_BASES: "rag:read", SEARCH_KNOWLEDGE_BASE: "rag:read",
    LOAD_SKILL: SKILL_READ, READ_SKILL_RESOURCE: SKILL_READ,
    REMOTE_MCP: REMOTE_MCP_PERMISSION, PROJECT_FILE: PROJECT_ACCESS,
    "list_files": WORKSPACE_READ, "read_file": WORKSPACE_READ, "search_files": WORKSPACE_READ,
    "write_file": WORKSPACE_WRITE, "edit_file": WORKSPACE_WRITE, "copy_file": WORKSPACE_WRITE,
    EXECUTE_COMMAND: SANDBOX_EXECUTE, PUBLISH_ARTIFACT: ARTIFACT_PUBLISH,
}
MAX_CHILDREN_PER_RUN = 10
MAX_ACTIVE_CHILDREN_PER_RUN = 3


async def require_child_config(db, run):
    await db.refresh(run, attribute_names=("subagent_spec", "delegate_execution_id"))
    spec = run.subagent_spec
    if not spec:
        raise ChatRunError("subagent_config_invalid", "缺少可靠的委派配置")
    if spec.get("static_id"):
        config = await static_subagent(db, run.user_id, UUID(spec["static_id"]))
        if not config.enabled or config.updated_at.isoformat() != spec["static_revision"]:
            raise ChatRunError("subagent_config_changed", "静态子 Agent 已变更，原委派现场不可继续")
    return spec


class Subagents:
    def __init__(self, sessions, models, events=None, *, workspace=None, skills=None, projects=None):
        self.sessions = sessions
        self.models = models
        self.events = events
        self.workspace = workspace
        self.skills = skills
        self.projects = projects

    async def catalog(self, user_id):
        async with self.sessions.begin() as db:
            rows = await db.execute(select(StaticSubagent.id, StaticSubagent.name, StaticSubagent.description)
                .where(StaticSubagent.user_id == user_id, StaticSubagent.enabled.is_(True))
                .order_by(StaticSubagent.name, StaticSubagent.id).limit(24))
            return [{"id": str(key), "name": name, "description": desc} for key, name, desc in rows]

    async def accept(self, db, parent, execution_id, query, parent_tools, *, result_budget=4000, read_only=False):
        existing = await db.scalar(select(AgentRun).where(
            AgentRun.parent_run_id == parent.id, AgentRun.delegate_execution_id == execution_id,
        ))
        if existing is not None:
            return
        if parent.parent_run_id is not None:
            raise ChatRunError("subagent_nested_denied", "子 Run 不能再次委派", 403)
        total, active = (await db.execute(select(func.count(), func.count().filter(AgentRun.finished_at.is_(None)))
            .where(AgentRun.parent_run_id == parent.id))).one()
        if total >= MAX_CHILDREN_PER_RUN or active >= MAX_ACTIVE_CHILDREN_PER_RUN:
            raise ChatRunError("subagent_limit", "当前 Run 达到子任务数量上限", 422)
        config = await static_subagent(db, parent.user_id, UUID(query.agent_id)) if query.agent_id else None
        if config is not None and not config.enabled:
            raise ChatRunError("subagent_disabled", "静态子 Agent 已停用", 403)
        model_id = (config.model_id if config else None) or parent.model_id
        try:
            entry = self.models.get_entry(model_id)
        except ValueError:
            raise ChatRunError("model_unavailable", "子 Agent 模型未注册", 422) from None
        if entry.model is None or entry.provider is None:
            raise ChatRunError("model_unavailable", "子 Agent 模型不可用", 422)
        requested = set(config.tool_ids if config else query.tools or ())
        skills = config.skill_ids if config else query.skills
        if skills:
            requested.add(LOAD_SKILL)
        if requested - CHILD_PERMISSIONS.keys():
            raise ChatRunError("subagent_capability_unavailable", "当前子 Run 无法隔离所请求的工具", 403)
        workspace_tools = set(WORKSPACE_OPERATIONS) | {EXECUTE_COMMAND, PUBLISH_ARTIFACT}
        if requested & workspace_tools and (not query.isolated_workspace or self.workspace is None):
            raise ChatRunError("subagent_capability_unavailable", "当前子 Run 未获可用的隔离工作区", 403)
        if EXECUTE_COMMAND in requested and self.workspace.sandbox is None:
            raise ChatRunError("subagent_capability_unavailable", "当前子 Run 未获实际 Sandbox", 403)
        if read_only and (REMOTE_MCP in requested or any(project.write for project in query.projects)
                          or any(CHILD_PERMISSIONS[tool] in {WORKSPACE_WRITE, SANDBOX_EXECUTE, ARTIFACT_PUBLISH} for tool in requested)):
            raise ChatRunError("planning_required", "已批准计划形成之前，仅可委派实际只读任务", 403)
        if requested & {LOAD_SKILL, READ_SKILL_RESOURCE} and (not skills or self.skills is None):
            raise ChatRunError("subagent_skill_denied", "委派技能必须显式分配并通过当前版本校验", 403)
        tools = sorted(requested & parent_tools)
        if len(tools) != len(requested) or (tools and not entry.supports_tools):
            raise ChatRunError("subagent_tool_denied", "所请求工具超出父 Run 或消费模型能力", 403)
        parent_rag = RagScope.model_validate(parent.rag_scope) if parent.rag_scope else RagScope(mode="off")
        rag = (query.rag_scope or RagScope()).intersect(parent_rag)
        if rag.mode == "off":
            tools = [tool for tool in tools if CHILD_PERMISSIONS[tool] != "rag:read"]
        skill_refs = {str(key): await self.skills.reference(parent.user_id, UUID(str(key))) for key in skills or ()}
        mcp = []
        if bool(query.mcp) != (REMOTE_MCP in tools):
            raise ChatRunError("subagent_mcp_denied", "委派 MCP 必须明确限定远程服务与操作", 403)
        for target in query.mcp:
            row = (await db.execute(select(user_extensions.c.revision, user_extensions.c.validation_report).where(
                user_extensions.c.id == UUID(target.service_id), user_extensions.c.user_id == parent.user_id,
                user_extensions.c.kind == "remote_mcp", user_extensions.c.enabled.is_(True),
                user_extensions.c.validation_state == "passed",
            ))).one_or_none()
            if row is None or not any(tool["name"] == target.name for tool in row.validation_report["tools"]):
                raise ChatRunError("subagent_mcp_denied", "委派的 MCP 工具不存在或未授权", 403)
            mcp.append({**target.model_dump(), "revision": row.revision})
        projects = []
        origin = None
        if bool(query.projects) != (PROJECT_FILE in tools):
            raise ChatRunError("subagent_project_denied", "委派文件工具必须明确限定目录和文件", 403)
        if query.projects:
            device = await db.scalar(select(Message.origin_device_id).where(Message.id == parent.user_message_id))
            if device is None or self.projects is None:
                raise ChatRunError("subagent_project_denied", "原 Run 没有当前可信设备", 403)
            origin = str(device)
            grants = await self.projects.request({"type": "projects", "device": origin, "user": str(parent.user_id)})
            available = {grant["project"] for grant in grants}
            for project in query.projects:
                if project.grant not in available:
                    raise ChatRunError("subagent_project_denied", "委派目录不属于父级当前授权", 403)
                try:
                    paths = ["/".join(relative_parts(f"work/{path}")[1:]) for path in project.paths]
                except WorkspaceError as exc:
                    raise ChatRunError("subagent_project_denied", "委派路径无效", 403) from exc
                projects.append({"grant": project.grant, "paths": paths, "write": project.write})
        references = {}
        if query.context_refs and "read_file" not in tools:
            raise ChatRunError("subagent_reference_denied", "委派资料需要父子两侧均有读取资格", 403)
        for target in query.context_refs:
            try:
                if target.path.startswith("result:"):
                    result_id = UUID(target.path.removeprefix("result:"))
                    row = await db.scalar(select(RunExecution).where(
                        RunExecution.run_id == parent.id, RunExecution.execution_id == result_id,
                        RunExecution.status == "succeeded",
                    ).order_by(RunExecution.attempt.desc()).limit(1))
                    value = row.result if row is not None else None
                    if not value or target.path not in {value.get("result_ref"), (value.get("data") or {}).get("result_ref")
                            if isinstance(value.get("data"), dict) else None}:
                        raise ValueError("unpublished result")
                    path = f"result:{result_id}"
                else:
                    parts = relative_parts(target.path)
                    if len(parts) < 2:
                        raise ValueError("file required")
                    path = "/".join(parts)
                if path in references:
                    raise ValueError("duplicate reference")
                references[path] = target.sha256
            except (ValueError, WorkspaceError) as exc:
                raise ChatRunError("subagent_reference_denied", "委派资料缺少有效路径或真实结果关联", 403) from exc
        spec = {
            "name": config.name if config else query.name,
            "instructions": config.system_prompt if config else query.instructions,
            "task": query.task,
            "tools": tools,
            "result_budget": min(4000, result_budget),
            "skills": skill_refs,
            "mcp": mcp,
            "projects": projects,
            "origin_device": origin,
            "context_refs": references,
            "isolated_workspace": bool(requested & workspace_tools),
            "static_id": str(config.id) if config else None,
            "static_revision": config.updated_at.isoformat() if config else None,
        }
        if sanitize_reference(spec, known_model_secrets()) != spec:
            raise ChatRunError("subagent_config_invalid", "委派含受保护凭证", 422)
        db.add(AgentRun(user_id=parent.user_id, conversation_id=parent.conversation_id,
            source_conversation_id=parent.source_conversation_id, parent_run_id=parent.id,
            client_request_id=execution_id, delegate_execution_id=execution_id,
            request_fingerprint=fingerprint(spec), model_id=model_id,
            protocol_version=RunProtocol.HARNESS, status=Status.PENDING,
            subagent_spec=spec, rag_scope=rag.model_dump(mode="json")))

    @staticmethod
    def parent_control(parent_id, kinds):
        return select(RunRequest.id).where(RunRequest.run_id == parent_id,
            RunRequest.status == "pending", RunRequest.kind.in_(kinds)).exists()

    async def candidates(self, limit):
        from sqlalchemy.orm import aliased

        parent = aliased(AgentRun)
        async with self.sessions.begin() as db:
            pending_approval = select(Approval.id).where(
                Approval.run_id == parent.id, Approval.status == "pending",
                Approval.request_payload["delegated_run_id"].astext == func.cast(AgentRun.id, String),
            ).correlate(AgentRun, parent).exists()
            return (await db.scalars(select(AgentRun).join(parent, AgentRun.parent_run_id == parent.id).where(
                AgentRun.finished_at.is_(None), parent.finished_at.is_(None),
                or_(AgentRun.status.in_((Status.PENDING, Status.PAUSED)) & (
                        self.parent_control(parent.id, ('cancel', 'steer')) | ~tree_executions(parent.id, ('unknown',)).exists()),
                    (AgentRun.status == Status.RUNNING) & (AgentRun.lease_expires_at <= func.clock_timestamp())
                    & or_(~artifact_recheck_unresolved(AgentRun.id), artifact_recheck_due(AgentRun.id))),
                or_(self.parent_control(parent.id, ("cancel", "steer")),
                    parent.status.in_((Status.RUNNING, Status.WAITING)) & ~self.parent_control(parent.id, ("pause",)) & ~pending_approval),
            ).order_by(AgentRun.id).limit(limit))).all()

    async def claim(self, candidate, lease):
        scope = RunScope(candidate.user_id, candidate.conversation_id)
        async with self.sessions.begin() as db:
            await require_owner(db, scope, lock=True)
            child = await get_run(db, scope, run_id=candidate.id, lock=True, include_children=True)
            now = await db.scalar(select(func.clock_timestamp()))
            if (child is None or child.finished_at is not None or child.generation != candidate.generation
                    or (child.status == Status.RUNNING and child.lease_expires_at > now)):
                return None
            if child.status == Status.RUNNING:
                # Preserve an ambiguous provider operation as unknown. A restarted
                # Worker must never issue it again with the same execution identity.
                lost = (await db.scalars(update(RunExecution).where(RunExecution.run_id == child.id,
                    RunExecution.status == "running").values(status="unknown", error_code="child_call_interrupted",
                    finished_at=now).returning(RunExecution.execution_id))).all()
                if lost or await db.scalar(tree_executions(child.id, ('unknown',)).limit(1)) is not None:
                    await self.finish(db, child, Status.FAILED, "child_call_interrupted")
                    return None
            if await db.scalar(select(self.parent_control(child.parent_run_id, ("cancel", "steer")))):
                await self.finish(db, child, Status.CANCELLED, "parent_scope_changed")
                return None
            parent = await get_run(db, scope, run_id=child.parent_run_id, lock=True)
            if (parent is None or parent.status not in (Status.RUNNING, Status.WAITING)
                    or await db.scalar(tree_executions(child.parent_run_id, ('unknown',)).limit(1)) is not None
                    or await db.scalar(select(self.parent_control(child.parent_run_id, ("pause", "steer"))))):
                return None
            try:
                await require_child_config(db, child)
            except ChatRunError as exc:
                await self.finish(db, child, Status.FAILED, exc.code)
                return None
            child.status, child.lease_expires_at = Status.RUNNING, now + lease
            child.generation += 1
            child.updated_at = now
            return child

    async def finish(self, db, child, status, error=None, result=None):
        parent = await get_run(db, RunScope(child.user_id, child.conversation_id),
                               run_id=child.parent_run_id, lock=True)
        await db.refresh(child, attribute_names=("subagent_spec", "delegate_execution_id"))
        first = await db.get(RunExecution, (child.delegate_execution_id, 1), with_for_update=True)
        if (parent is None or first is None or first.run_id != parent.id or first.operation != DELEGATE_TASK
                or first.status != "waiting" or first.background_request is None):
            raise ChatRunError("execution_identity_conflict", "缺少可靠的父级委派执行记录")
        now = await db.scalar(select(func.clock_timestamp()))
        await db.execute(update(Approval).where(
            Approval.run_id == parent.id, Approval.request_payload["delegated_run_id"].astext == str(child.id),
            Approval.status == "pending",
        ).values(status="invalidated"))
        await db.execute(update(RunExecution).where(RunExecution.run_id == child.id,
            RunExecution.status == "waiting").values(status="not_started", error_code="child_closed_before_start", finished_at=now))
        if await db.scalar(tree_executions(child.id).limit(1)) is not None:
            parent.error_code = 'execution_reconciliation_required'
        child.status, child.error_code = status, error
        child.finished_at = child.updated_at = now
        child.lease_expires_at = None
        first.started_at = first.finished_at = now
        if status == Status.COMPLETED and result:
            first.status = "succeeded"
            first.result = result
        else:
            first.status = "failed"
            first.error_code = error or "child_failed"
        if self.events is not None:
            await self.events.observe(db, RunScope(child.user_id, child.conversation_id), parent.id,
                                      parent.generation, execution_id=first.execution_id, attempt=1)

    async def settle(self, run, state):
        scope = RunScope(run.user_id, run.conversation_id)
        async with self.sessions.begin() as db:
            await require_owner(db, scope, lock=True)
            current = await get_run(db, scope, run_id=run.id, lock=True, include_children=True)
            if current is None or current.generation != run.generation or current.status != Status.RUNNING:
                return
            if await db.scalar(select(RunExecution.execution_id).where(
                RunExecution.run_id == current.id, RunExecution.status.in_(("running", "unknown")),
            ).limit(1)) is not None:
                await self.finish(db, current, Status.FAILED, "execution_reconciliation_required")
                return
            if await db.scalar(select(self.parent_control(current.parent_run_id, ("cancel",)))):
                await self.finish(db, current, Status.CANCELLED, "parent_cancelled")
                return
            if await db.scalar(select(self.parent_control(current.parent_run_id, ("steer",)))):
                await self.finish(db, current, Status.CANCELLED, "parent_scope_changed")
                return
            if state.get("control_checkpoint"):
                current.status, current.lease_expires_at = Status.PAUSED, None
                return
            outcome = state.get("outcome", {})
            reply = next((m for m in state.get("messages", ()) if m.id == outcome.get("reply_id")), None)
            if outcome.get("status") != "completed" or not isinstance(reply, AIMessage) or not isinstance(reply.content, str):
                await self.finish(db, current, Status.FAILED, outcome.get("error_code") or "child_failed")
                return
            try:
                await require_child_config(db, current)
                aliases = await verify_run_evidence(db, current)
            except ChatRunError as exc:
                await self.finish(db, current, Status.FAILED, exc.code)
                return
            from app.rag.services.rag_outbound_citations import validate_final_citations

            answer = reply.content.strip()
            try:
                validate_final_citations([{"type": "text", "text": answer}], aliases)
            except ChatRunError as exc:
                await self.finish(db, current, Status.FAILED, exc.code)
                return
            if not answer or len(answer.encode()) > RESULT_BYTES:
                await self.finish(db, current, Status.FAILED, "child_result_limit")
                return
            parent = await get_run(db, scope, run_id=current.parent_run_id)
            if parent is None or parent.finished_at is not None:
                raise ChatRunError("execution_identity_conflict", "委派父任务已不可用")
            await db.refresh(current, attribute_names=("subagent_spec", "delegate_execution_id"))
            execution_id = current.delegate_execution_id
            budget = current.subagent_spec.get("result_budget", 4000)
            actual = {"status": "completed", "data": {
                "run_id": str(current.id), "name": current.subagent_spec["name"], "conclusion": answer,
            }}
            if sanitize_reference(actual, known_model_secrets()) != actual:
                await self.finish(db, current, Status.FAILED, "invalid_result")
                return
            if message_tokens(json.dumps(actual, ensure_ascii=False)) <= budget:
                await self.finish(db, current, Status.COMPLETED, result=actual)
                return
            if self.workspace is None:
                await self.finish(db, current, Status.FAILED, "result_storage_unavailable")
                return
            parent_id, generation = parent.id, parent.generation

        try:
            data = await self.workspace.save_result_for_model(
                scope, parent_id, generation, execution_id, actual, budget, delegated=True,
            )
        except WorkspaceError:
            data = None
        async with self.sessions.begin() as db:
            await require_owner(db, scope, lock=True)
            current = await get_run(db, scope, run_id=run.id, lock=True, include_children=True)
            if current is None or current.generation != run.generation or current.status != Status.RUNNING:
                return
            if await db.scalar(select(self.parent_control(parent_id, ("cancel", "steer")))):
                await self.finish(db, current, Status.CANCELLED, "parent_scope_changed")
                return
            try:
                await require_child_config(db, current)
                await verify_run_evidence(db, current)
            except ChatRunError as exc:
                await self.finish(db, current, Status.FAILED, exc.code)
                return
            if data is None:
                await self.finish(db, current, Status.FAILED, "result_storage_failed")
            else:
                await self.finish(db, current, Status.COMPLETED, result={"status": "completed", "data": data})
