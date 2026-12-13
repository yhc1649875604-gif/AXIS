from contextlib import asynccontextmanager

from langchain_core.tools import StructuredTool
from pydantic import BaseModel, ConfigDict, Field

from app.core.exceptions import ChatRunError
from app.extensions.repositories.user_extensions import lock_active_revision
from app.sandbox.services.docker_environment import EnvironmentKind
from app.tools.services.tool_registry import PYTHON_TOOL, PYTHON_TOOL_PERMISSION, ToolDefinition, ToolPolicy, require_executor


class PythonToolArguments(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    tool_id: str = Field(pattern=r"^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$")
    arguments: dict


class PythonToolResult(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    data: dict


def python_tool(service):
    async def execute(scope, query, *, execution, approved_target, authorize):
        row = await service.snapshot(scope.user_id, query.tool_id, query.arguments)
        if service.target(row) != approved_target:
            raise ChatRunError("python_tool_changed", "Python 工具与批准的版本不一致。")

        @asynccontextmanager
        async def dispatch_guard():
            await authorize()
            async with service.sessions.begin() as db:
                if not await lock_active_revision(db, scope.user_id, "python_tool", row.id, row.revision):
                    raise ChatRunError("python_tool_changed", "Python 工具与批准的版本不一致。")
                yield

        # Preserve uncertain Docker failures in the existing Run execution ledger.
        result = await service.in_sandbox(
            EnvironmentKind.EXTENSION, scope.user_id, execution.run_id, row.config, query.arguments,
            dispatch_guard=dispatch_guard,
        )
        return {"data": result}

    return ToolDefinition(
        StructuredTool.from_function(name=PYTHON_TOOL,
            description="运行当前用户已启用的自定义 Python 工具。使用实际工具 UUID 及已校验的输入参数。",
            args_schema=PythonToolArguments, coroutine=require_executor),
        PythonToolResult,
        ToolPolicy(permission=PYTHON_TOOL_PERMISSION, scene="python_tool", timeout_seconds=50.0,
                   effect="extension_execution", requires_approval=True, max_input_bytes=32 * 1024, max_output_bytes=4000),
        execute,
    )
