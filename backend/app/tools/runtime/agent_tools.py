import json
from typing import Literal
from types import SimpleNamespace

from langchain_core.tools import StructuredTool
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text

from app.assets.models.artifact import PUBLISH_ARTIFACT
from app.core.exceptions import ChatRunError, ConversationNotFoundError
from app.harness.runtime.subagent_tool import DELEGATE_TASK
from app.harness.runtime.harness_model_request import known_model_secrets
from app.conversation.repositories.conversation_repository import require_owner
from app.conversation.runtime.memory_tool import MEMORY_READ, READ_MEMORY, authorized_memory
from app.rag.runtime.rag_tools import LIST_KNOWLEDGE_BASES, SEARCH_KNOWLEDGE_BASE, trusted_scope
from app.rag.services.rag_outbound_citations import verify_search_result
from app.harness.services.run_execution_service import (
    ExecutionOutcome,
    ExecutionRequest,
    RunExecutionService,
)
from app.tools.services.tool_registry import (
    PYTHON_TOOL,
    READ_CONVERSATION,
    REMOTE_MCP,
    ToolAccess,
    ToolDefinition,
    ToolDenied,
    ToolPolicy,
    ToolRegistry,
    require_executor,
)
from app.core.chat_context_policy import message_tokens
from app.workspace.services.files import WorkspaceError, relative_parts
from app.workspace.runtime.project_tool import (
    PROJECT_FILE, PROJECT_LOCATE, PROJECT_READS, ProjectArguments, project_replaces_entire_file, project_requires_approval,
)
from app.extensions.runtime.install_tools import CONNECT_MCP, MANAGED_INSTALLS, normalized_connection
from app.extensions.runtime.skill_tool import LOAD_SKILL, READ_SKILL_RESOURCE, SKILL_READ
from app.sandbox.runtime.command_tool import EXECUTE_COMMAND

class ToolSchema(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")


class ConversationLookup(ToolSchema):
    conversation_id: int = Field(gt=0, le=2**63 - 1)


class BackgroundConversationLookup(ConversationLookup):
    background: bool = False


class ConversationStatus(ConversationLookup):
    model_id: Literal["qwen", "deepseek", "qwen3.8-omni-flash"]


def conversation_tool(sessions, *, background_enabled=False):
    async def execute(scope, query):
        if query.conversation_id != scope.conversation_id:
            raise ToolDenied
        async with sessions.begin() as db:
            # 工具独立事务仅允许读，避免未来改动意外复用写入口。
            await db.execute(text("SET TRANSACTION READ ONLY"))
            row = await require_owner(db, scope)
            return {
                "conversation_id": row.id,
                "model_id": row.model_id,
            }

    return ToolDefinition(
        StructuredTool.from_function(
            coroutine=require_executor,
            name="get_conversation_status",
            description="查询当前会话的数字编号与当前配置的模型，只能查询当前会话。" + (" 可选择后台执行，受理后使用任务结果读取工具。" if background_enabled else ""),
            args_schema=BackgroundConversationLookup if background_enabled else ConversationLookup,
        ),
        ConversationStatus,
        ToolPolicy(
            permission=READ_CONVERSATION,
            scene="conversation_status",
            timeout_seconds=3.0,
            harness_read_only=True,
            allow_background=background_enabled,
        ),
        execute,
    )


class ToolInputTooLarge(ValueError):
    pass


def tool_input(entry, arguments):
    query = entry.tool.args_schema.model_validate(arguments)
    name = entry.tool.name
    body_fields = {
        "write_file": ("content",), "edit_file": ("old_text", "new_text"),
        "project_file": ("content", "old_text", "new_text"),
    }.get(name, ())
    body_size = sum(len(value.encode()) for key in body_fields if isinstance((value := arguments.get(key)), str))
    if body_fields and body_size > (256 * 1024 if name == "project_file" else 32 * 1024**2):
        raise ToolInputTooLarge("工具正文超出直接传输上限")
    controls = {key: value for key, value in arguments.items() if key not in body_fields}
    if len(json.dumps(controls, ensure_ascii=False).encode()) > entry.policy.max_input_bytes:
        raise ToolInputTooLarge("工具控制参数超出限制")
    if name == REMOTE_MCP and len(json.dumps(arguments.get("arguments"), ensure_ascii=False).encode()) > 256 * 1024:
        raise ToolInputTooLarge("远程工具参数超出限制")
    if name in {"install_tool", "install_skill"}:
        value = arguments.get("source" if name == "install_tool" else "document")
        if isinstance(value, str) and len(value.encode()) > 16 * 1024:
            raise ToolInputTooLarge("内联正文过长，请从已授权文件安装")
    return query


def tool_output(entry, result, *, max_bytes=None):
    # 先取字段再校验，防止 Pydantic 跳过构造态或被修改的输出实例。
    if isinstance(result, entry.result_schema):
        result = result.model_dump(warnings=False)
    safe = entry.result_schema.model_validate(result).model_dump_json()
    limit = entry.policy.max_output_bytes
    if len(safe.encode()) > (limit if max_bytes is None else min(limit, max_bytes)):
        raise ValueError("工具返回超出限制")
    return safe


class ToolExecutor:
    def __init__(self, registry: ToolRegistry, sessions, *, approvals=None, workspace=None, remote_mcp=None, python_tools=None, projects=None):
        self.registry = registry
        self.subagents = None
        self.sessions = sessions
        self.approvals = approvals
        self.workspace = workspace
        self.remote_mcp = remote_mcp
        self.python_tools = python_tools
        self.projects = projects

    def workspace_call(self, access, name, *, write_only=False, arguments=None):
        try:
            policy = self.registry.require(name, access, harness=True).policy
        except ToolDenied:
            return False
        if name == PROJECT_FILE:
            if write_only and isinstance(arguments, dict):
                return arguments.get("operation") not in PROJECT_READS or arguments.get("operation") == "stage_test"
            return True
        if write_only:
            return policy.effect in {"remote_operation", "extension_execution", "artifact_publication"} or (self.workspace is not None and policy.effect == "workspace_write")
        return self.workspace is not None and policy.scene in {"workspace_files", "remote_mcp", "sandbox_command"}

    def summary_safe(self, access, name, result):
        # Only an already returned durable success may be marked by the graph.
        # Keep references and source-dependent content until their owner can recheck them.
        try:
            policy = self.registry.require(name, access, harness=True).policy
        except ToolDenied:
            return False
        if policy.effect != "read_only" or policy.requires_approval or not policy.harness_read_only:
            return False
        if policy.permission in {SKILL_READ, MEMORY_READ, "workspace:read", "project:files"}:
            return False
        if policy.permission == "rag:read" and "libraries" not in result:
            return False
        return not ({"evidence", "citation_targets", "result_ref", "task_id", "skill_ref",
                     "skill_resource_ref", "desktop_record", "asset_path"} & result.keys())

    async def authorize(self, access):
        async with self.sessions.begin() as db:
            await db.execute(text("SET TRANSACTION READ ONLY"))
            await require_owner(db, access.scope)

    @staticmethod
    def check_delegated_tool(access, name, query):
        delegated = access.delegated
        if delegated is None:
            return
        if name == PUBLISH_ARTIFACT and not delegated.get("isolated_workspace"):
            raise ToolDenied
        if name in {LOAD_SKILL, READ_SKILL_RESOURCE}:
            reference = delegated["skills"].get(query.skill_id)
            if reference is None or (name == READ_SKILL_RESOURCE and (
                (query.stage_asset and not delegated.get("isolated_workspace")) or query.revision != reference["revision"]
                or query.content_sha256 != reference["content_sha256"]
            )):
                raise ToolDenied
        if name == EXECUTE_COMMAND and query.skill_script is not None:
            script = query.skill_script
            ref = delegated["skills"].get(script.skill_id)
            if not ref or script.revision != ref["revision"] or script.content_sha256 != ref["content_sha256"]:
                raise ToolDenied
        if name == REMOTE_MCP and not any(
            query.service_id == target["service_id"] and query.name == target["name"]
            for target in delegated["mcp"]
        ):
            raise ToolDenied
        if name == PROJECT_FILE:
            if query.device != delegated["origin_device"] or query.operation not in {"read", "create", "write", "edit", "copy"}:
                raise ToolDenied
            paths = {"/".join(relative_parts(f"work/{query.path}")[1:])}
            if query.operation == "copy":
                paths.add("/".join(relative_parts(f"work/{query.source}")[1:]))
            if not any(grant["grant"] == query.project and paths <= set(grant["paths"])
                       and (query.operation in PROJECT_READS or grant["write"])
                       for grant in delegated["projects"]):
                raise ToolDenied

    async def approval_payload(self, access, name, arguments, *, force=False):
        """Return the server-derived Ask object for an available, currently authorized tool."""
        from app.harness.services.harness_approvals import fingerprint

        entry = self.registry.require(name, access, harness=True)
        if not force and not entry.policy.requires_approval and name != PROJECT_FILE:
            return None
        query = tool_input(entry, arguments)
        self.check_delegated_tool(access, name, query)
        if name == PROJECT_FILE and not force and not project_requires_approval(query):
            return None
        if name == REMOTE_MCP and self.remote_mcp is not None:
            await self.authorize(access)
            params = query.model_dump(mode="json")
            target = await self.remote_mcp.approval_target(access.scope, query)
            if access.delegated is not None and not any(
                item["service_id"] == query.service_id and item["name"] == query.name and item["revision"] == target["revision"]
                for item in access.delegated["mcp"]
            ):
                raise ToolDenied
            return {"operation": name, "arguments": params, "target": target,
                    "effect_key": fingerprint([name, params, target])}
        if name == PYTHON_TOOL and self.python_tools is not None:
            await self.authorize(access)
            row = await self.python_tools.snapshot(access.scope.user_id, query.tool_id, query.arguments)
            target = self.python_tools.target(row)
            params = query.model_dump(mode="json")
            return {"operation": name, "arguments": params, "target": target,
                    "effect_key": fingerprint([name, params, target])}
        if name in MANAGED_INSTALLS:
            await self.authorize(access)
            params = query.model_dump(mode="json", exclude_none=True)
            if name == CONNECT_MCP:
                params = normalized_connection(query)
                target = {"name": params["name"], "endpoint": params["endpoint"], "auth": params["auth"]}
            else:
                target = {"name": params.get("name") or params["directory"], "content_sha256": fingerprint(params)}
                if "source_ref" in params:
                    target["source"] = params["source_ref"]
            return {"operation": name, "arguments": params, "target": target,
                    "effect_key": fingerprint([name, target])}
        if name == PROJECT_FILE and self.projects is not None:
            await self.authorize(access)
            params = query.model_dump(mode="json", exclude_none=True)
            grants = await self.projects.request({"type": "projects", "user": str(access.scope.user_id)})
            target = next((grant for grant in grants if grant["device"] == query.device and grant["project"] == query.project), None)
            if target is None:
                raise ToolDenied
            effect = params
            if query.operation == "edit" and project_replaces_entire_file(query):
                # A rejected full replacement remains rejected if the model changes verbs.
                effect = {**params, "operation": "write", "content": params["new_text"]}
                del effect["old_text"], effect["new_text"]
            return {"operation": name, "arguments": params, "target": target,
                    "effect_key": fingerprint([name, effect, target])}
        if name != "get_conversation_status" or query.conversation_id != access.scope.conversation_id:
            raise ToolDenied
        await self.authorize(access)
        params = query.model_dump(mode="json", exclude={"background"})
        return {"operation": entry.tool.name, "arguments": params, "policy": entry.policy.model_dump(mode="json"),
                "effect_key": fingerprint([entry.policy.effect, "conversation_status", params])}

    async def run_harness(
        self,
        ledger: RunExecutionService,
        access: ToolAccess,
        *,
        run_id: int,
        generation: int,
        message_id: str,
        call_id: str,
        name: str,
        arguments: dict,
        worker_background: bool = False,
    ) -> dict:
        from app.harness.services.harness_approvals import fingerprint

        try:
            entry = self.registry.require(name, access, harness=True)
            operation = entry.tool.name
        except ToolDenied:
            if worker_background:
                return {"error": "tool_denied"}
            denied = ExecutionRequest(
                access.scope,
                run_id,
                generation,
                "tool",
                message_id,
                "unavailable_tool",
                call_id,
            )
            await ledger.reserve(denied, denial="tool_denied")
            return {"error": "tool_denied"}
        request = ExecutionRequest(
            access.scope, run_id, generation, "tool", message_id, operation, call_id,
            background=worker_background,
            project_action=(arguments.get("operation" if name == PROJECT_FILE else "location")
                            if name in (PROJECT_FILE, PROJECT_LOCATE) and isinstance(arguments, dict) else None),
        )
        try:
            query = tool_input(entry, arguments)
            if (
                operation == "get_conversation_status"
                and query.conversation_id != access.scope.conversation_id
            ):
                raise ValueError("工具目标不属于当前会话")
        except (TypeError, ValueError) as exc:
            code = "tool_input_too_large" if isinstance(exc, ToolInputTooLarge) else "invalid_input"
            if not worker_background:
                await ledger.reserve(request, denial=code)
            return {"error": code}

        try:
            self.check_delegated_tool(access, name, query)
        except (ToolDenied, WorkspaceError):
            await ledger.reserve(request, denial="tool_denied")
            return {"error": "tool_denied"}
        if name == EXECUTE_COMMAND and query.skill_script is not None and (
            SKILL_READ not in access.permissions and access.delegated is None
        ):
            if not worker_background:
                await ledger.reserve(request, denial="tool_denied")
            return {"error": "tool_denied"}

        if name == DELEGATE_TASK:
            if worker_background or self.subagents is None:
                return {"error": "tool_denied"}
            metadata = {
                "message_id": message_id, "tool_call_id": call_id,
                "arguments": query.model_dump(mode="json"),
                "configuration_fingerprint": fingerprint(query.model_dump(mode="json")),
            }
            parent_tools = {tool.name for tool in self.registry.discover(access, harness=True)}

            async def accept(db, parent, execution_id):
                await self.subagents.accept(db, parent, execution_id, query, parent_tools, result_budget=access.result_budget, read_only=access.delegation_read_only)

            task_id = await ledger.accept_background(request, metadata, on_accept=accept)
            return {"status": "accepted", "task_id": str(task_id)}

        background = getattr(query, "background", False)
        if background:
            if not entry.policy.allow_background or entry.policy.requires_approval or operation != "get_conversation_status":
                return {"error": "tool_denied"}
            try:
                await self.authorize(access)
                metadata = {
                    "message_id": message_id, "tool_call_id": call_id,
                    "arguments": query.model_dump(mode="json"),
                    "configuration_fingerprint": fingerprint([operation, entry.policy.model_dump(mode="json"),
                        entry.tool.args_schema.model_json_schema(), entry.result_schema.model_json_schema()]),
                }
                if not worker_background:
                    task_id = await ledger.accept_background(request, metadata)
                    return {"status": "accepted", "task_id": str(task_id)}
                async with ledger.sessions.begin() as db:
                    from app.harness.models.run_execution import RunExecution
                    first = await db.get(RunExecution, (request.identity(), 1))
                    if first is None or first.background_request != metadata:
                        raise ChatRunError("execution_identity_conflict", "后台配置或恢复参数已变化")
            except (ToolDenied, ConversationNotFoundError, ChatRunError) as exc:
                return {"error": getattr(exc, "code", "tool_denied")}
        elif worker_background:
            return {"error": "tool_denied"}

        async def invoke(_execution):
            payload = None
            try:
                await self.authorize(access)
                required = entry.policy.requires_approval or (
                    isinstance(query, ProjectArguments) and project_requires_approval(query)
                )
                if self.approvals is not None and name in ({"get_conversation_status", REMOTE_MCP, PYTHON_TOOL, PROJECT_FILE} | MANAGED_INSTALLS):
                    payload = await self.approval_payload(access, name, arguments, force=True)
                    await self.approvals.authorize_operation(request, payload, required=required)
                elif required:
                    return ExecutionOutcome("not_started", code="approval_required")
            except ChatRunError as exc:
                return ExecutionOutcome("not_started", code=exc.code)
            except (ToolDenied, ConversationNotFoundError):
                return ExecutionOutcome("not_started", code="tool_denied")
            except WorkspaceError as exc:
                return ExecutionOutcome("not_started", code=exc.code)
            workspace_call = self.workspace_call(access, name)
            read_only_project = isinstance(query, ProjectArguments) and query.operation in PROJECT_READS
            try:
                if name in {REMOTE_MCP, PYTHON_TOOL}:
                    if payload is None:
                        return ExecutionOutcome("not_started", code="approval_required")

                    async def authorize_dispatch():
                        await self.approvals.authorize_operation(request, payload)

                    execution_context = {"execution": _execution} if name == PYTHON_TOOL else {}
                    raw = await entry.execute(access.scope, query, approved_target=payload["target"],
                                              authorize=authorize_dispatch, **execution_context)
                elif name in {READ_MEMORY, READ_SKILL_RESOURCE}:
                    raw = await entry.execute(access.scope, query, execution=_execution, result_budget=access.result_budget)
                elif name in MANAGED_INSTALLS or name in {PROJECT_LOCATE, PUBLISH_ARTIFACT}:
                    raw = await entry.execute(access.scope, query, execution=_execution)
                elif workspace_call or name in {LIST_KNOWLEDGE_BASES, SEARCH_KNOWLEDGE_BASE}:
                    raw = await entry.execute(
                        access.scope, query, execution=_execution,
                        result_budget=access.rag_result_budget if name in {LIST_KNOWLEDGE_BASES, SEARCH_KNOWLEDGE_BASE} else access.result_budget,
                    )
                else:
                    raw = await entry.execute(access.scope, query)
            except ChatRunError as exc:
                return ExecutionOutcome("failed", code=exc.code)
            except WorkspaceError as exc:
                if name in {PROJECT_FILE, PROJECT_LOCATE} and exc.code in {
                    'device_denied', 'device_update_required', 'device_offline', 'device_busy', 'authorization_changed',
                }:
                    return ExecutionOutcome("not_started", code=exc.code)
                if exc.code == 'workspace_unavailable_before_write':
                    return ExecutionOutcome('not_started', code=exc.code)
                uncertain = exc.code in {
                    'storage_unavailable', 'workspace_not_authorized', 'result_unknown',
                    'artifact_result_unknown', 'artifact_access_denied',
                } and self.workspace_call(access, name, write_only=True, arguments=arguments)
                return ExecutionOutcome('unknown' if uncertain else 'failed', code=exc.code)
            try:
                safe = tool_output(entry, raw, max_bytes=None if workspace_call or name in {READ_MEMORY, LIST_KNOWLEDGE_BASES, SEARCH_KNOWLEDGE_BASE, "read_skill_resource", REMOTE_MCP} else 4000)
            except (TypeError, ValueError):
                return ExecutionOutcome("failed", code="invalid_result")
            if any(
                json.dumps(secret, ensure_ascii=False)[1:-1] in safe
                for secret in known_model_secrets()
            ):
                return ExecutionOutcome("failed", code="invalid_result")
            result = json.loads(safe)
            result_size = 0 if name in {LIST_KNOWLEDGE_BASES, SEARCH_KNOWLEDGE_BASE} else message_tokens(safe)
            if result_size > access.result_budget:
                if name in {"read_file", PROJECT_FILE} or access.result_budget < 256 or self.workspace is None:
                    return ExecutionOutcome("failed", code="context_budget_exceeded")
                try:
                    result = await self.workspace.save_result_for_model(
                        access.scope, run_id, generation, _execution.execution_id, result, access.result_budget,
                    )
                except WorkspaceError:
                    return ExecutionOutcome("failed", code="result_storage_failed")
            if (
                operation == "get_conversation_status"
                and result["conversation_id"] != query.conversation_id
            ):
                return ExecutionOutcome("failed", code="invalid_result")
            if name == PROJECT_FILE:
                unchanged = result["data"].pop("unchanged", False) is True
                result["desktop_record"] = {
                    "device": query.device,
                    "backup": "none" if read_only_project or unchanged else "retained",
                }
            return ExecutionOutcome("succeeded", result=result)

        row = await ledger.execute(request, invoke, timeout_seconds=entry.policy.timeout_seconds if worker_background or name in ({REMOTE_MCP, PYTHON_TOOL, PROJECT_FILE, PROJECT_LOCATE, SEARCH_KNOWLEDGE_BASE, LIST_KNOWLEDGE_BASES, PUBLISH_ARTIFACT} | MANAGED_INSTALLS) or entry.policy.scene == "sandbox_command" else None,
                                   tool_effect_uncertain=self.workspace_call(access, name, write_only=True, arguments=arguments) or name in MANAGED_INSTALLS)
        if row.status in {'unknown', 'running'}:
            # Do not feed an ambiguous effect back to the model as a retryable error.
            return {'error': 'execution_reconciliation_required'}
        # 成功重放与首次执行返回都要复核可信用户和会话。
        try:
            await self.authorize(access)
        except (ToolDenied, ConversationNotFoundError):
            return {"error": "tool_denied"}
        if row.status == "succeeded":
            current_execution = SimpleNamespace(run_id=run_id, run_generation=generation)
            if name in {REMOTE_MCP, PYTHON_TOOL}:
                try:
                    payload = await self.approval_payload(access, name, arguments, force=True)
                    await self.approvals.authorize_operation(request, payload)
                except (ToolDenied, ValueError, ChatRunError):
                    return {"error": "mcp_changed" if name == REMOTE_MCP else "python_tool_changed"}
            if (
                operation == "get_conversation_status"
                and row.result.get("conversation_id") != query.conversation_id
            ):
                return {"error": "invalid_result"}
            if name == "read_file" and query.path.startswith("parent:"):
                try:
                    await self.workspace.read_delegated(access.scope, run_id, generation, query.path, metadata_only=True)
                except WorkspaceError as exc:
                    return {"error": exc.code}
            if name == PROJECT_FILE:
                if access.delegated is not None:
                    try:
                        await self.approval_payload(access, name, arguments, force=True)
                    except (ToolDenied, ValueError, WorkspaceError, ChatRunError):
                        return {"error": "authorization_changed"}
                return {"data": row.result["data"]}
            if name == LOAD_SKILL and access.delegated is not None:
                if row.result.get("skill_ref") != access.delegated["skills"].get(query.skill_id):
                    return {"error": "skill_changed"}
            if name == READ_MEMORY:
                try:
                    async with self.sessions.begin() as db:
                        await authorized_memory(db, access.scope, current_execution)
                except ChatRunError as exc:
                    return {"error": exc.code}
            if name == LIST_KNOWLEDGE_BASES:
                try:
                    current = await entry.execute(access.scope, query, execution=current_execution, result_budget=access.rag_result_budget)
                    if current.model_dump(mode="json") != row.result:
                        return {"error": "rag_scope_changed"}
                except ChatRunError as exc:
                    return {"error": exc.code}
            if name == SEARCH_KNOWLEDGE_BASE:
                try:
                    async with self.sessions.begin() as db:
                        config = await trusted_scope(db, access.scope, current_execution)
                        await verify_search_result(db, access.scope.user_id, config.model_dump(mode="json"), row.result)
                except ChatRunError as exc:
                    return {"error": exc.code}
                return {"evidence": row.result["evidence"]}
            return row.result
        return {"error": row.error_code or "execution_in_flight"}
