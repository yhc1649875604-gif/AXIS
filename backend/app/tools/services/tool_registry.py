import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Literal

from langchain_core.tools import StructuredTool
from pydantic import BaseModel, ConfigDict, Field

from app.harness.repositories.agent_run_repository import RunScope

logger = logging.getLogger("uvicorn.error.agent_tools")
READ_CONVERSATION = "conversation:read"
REMOTE_MCP = "call_remote_mcp"
REMOTE_MCP_PERMISSION = "extensions:remote_mcp"
PYTHON_TOOL = "call_python_tool"
PYTHON_TOOL_PERMISSION = "extensions:python_tool"


class ToolPolicy(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    permission: str = Field(pattern=r"^[a-z][a-z0-9_]{1,47}:[a-z][a-z0-9_]{1,31}$")
    scene: str = Field(pattern=r"^[a-z][a-z0-9_]{2,47}$")
    timeout_seconds: float = Field(gt=0, le=60)
    effect: Literal["read_only", "workspace_write", "remote_operation", "extension_execution", "artifact_publication"] = "read_only"
    requires_approval: bool = False
    allow_background: bool = False
    harness_read_only: bool = False  # 可信内置定义显式启用，外部声明不授予权限。
    max_input_bytes: int = Field(default=1024, ge=64, le=272 * 1024)
    max_output_bytes: int = Field(default=1024, ge=64, le=32 * 1024**2)


@dataclass(frozen=True)
class ToolDefinition:
    tool: StructuredTool
    result_schema: type[BaseModel]
    policy: ToolPolicy
    execute: Callable[..., Awaitable[object]]


@dataclass(frozen=True)
class ToolAccess:
    scope: RunScope
    permissions: frozenset[str]
    scene: str
    result_budget: int = 4000
    rag_result_budget: int = 0
    allowed_tools: frozenset[str] | None = None
    delegation_read_only: bool = False
    delegated: dict | None = None


class ToolDenied(Exception):
    pass


async def require_executor(**kwargs):
    raise ToolDenied


class ToolRegistry:
    def __init__(self, entries: list[ToolDefinition]):
        self._entries: dict[str, ToolDefinition] = {}
        for entry in entries:
            tool = entry.tool
            policy = ToolPolicy.model_validate(entry.policy.model_dump())
            if (
                tool.name in self._entries
                or not tool.description.strip()
                or tool.func is not None
                or tool.coroutine is not require_executor
                or not isinstance(tool.args_schema, type)
                or not issubclass(tool.args_schema, BaseModel)
                or not isinstance(entry.result_schema, type)
                or not issubclass(entry.result_schema, BaseModel)
                or any(
                    schema.model_config.get("extra") != "forbid"
                    or schema.model_config.get("strict") is not True
                    for schema in (tool.args_schema, entry.result_schema)
                )
                or set(tool.args_schema.model_fields)
                & {"user_id", "role", "is_admin", "tenant_id", "org_id"}
                or any(
                    info.alias is not None or info.validation_alias is not None
                    for info in tool.args_schema.model_fields.values()
                )
                or "error" in entry.result_schema.model_fields
                or not callable(entry.execute)
            ):
                raise ValueError("工具契约无效或重复")
            self._entries[tool.name] = ToolDefinition(
                tool, entry.result_schema, policy, entry.execute
            )

    @property
    def tools(self) -> list[StructuredTool]:
        return [entry.tool for entry in self._entries.values()]

    def require(
        self, name: str, access: ToolAccess, *, harness: bool = False
    ) -> ToolDefinition:
        entry = self._entries.get(name)
        if entry is None or (access.allowed_tools is not None and name not in access.allowed_tools):
            raise ToolDenied
        policy = entry.policy
        allowed = (
            policy.harness_read_only or policy.effect in {"workspace_write", "artifact_publication"} or (
                policy.effect in {"remote_operation", "extension_execution"} and policy.requires_approval
            )
            if harness else policy.scene == access.scene and not policy.requires_approval
        )
        if policy.permission not in access.permissions or not allowed:
            raise ToolDenied
        return entry

    def discover(self, access: ToolAccess, *, harness: bool = False) -> list[StructuredTool]:
        tools = []
        for name in self._entries:
            try:
                tools.append(self.require(name, access, harness=harness).tool)
            except ToolDenied:
                continue
        return tools
