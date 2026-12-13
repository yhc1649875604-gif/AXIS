from typing import Literal

from langchain_core.tools import StructuredTool
from pydantic import BaseModel, ConfigDict, Field

from app.core.response_page import fit_page
from sqlalchemy import func, select

from app.core.agent_run_state import AgentRunStatus

from app.conversation.repositories.conversation_repository import require_owner
from app.conversation.services.user_memory_service import require_memory_generation
from app.core.exceptions import ChatRunError
from app.harness.repositories.agent_run_repository import get_run
from app.tools.services.tool_registry import ToolDefinition, ToolPolicy, require_executor


READ_MEMORY = "read_memory"
MEMORY_READ = "memory:read"


class MemoryArguments(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    offset: int = Field(default=0, ge=0, le=128 * 1024)
    section: Literal["key_points", "content"] = "content"
    generation: int | None = Field(default=None, ge=0)


class MemoryResult(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    generation: int
    content: str
    next_offset: int | None = None


async def authorized_memory(db, scope, execution, *, section="content"):
    await require_owner(db, scope)
    run = await get_run(db, scope, run_id=execution.run_id)
    now = await db.scalar(select(func.clock_timestamp()))
    if (run is None or run.parent_run_id is not None or run.memory_generation is None
            or run.generation != execution.run_generation or run.status != AgentRunStatus.RUNNING
            or run.lease_expires_at is None or run.lease_expires_at <= now):
        raise ChatRunError("memory_read_denied", "原主 Run 不具备长期记忆读取资格", 403)
    document = await require_memory_generation(db, scope.user_id, run.memory_generation)
    return MemoryResult(generation=run.memory_generation, content=getattr(document, section) if document else "")


def memory_tool(sessions):
    async def execute(scope, query, *, execution, result_budget=4000):
        async with sessions.begin() as db:
            document = await authorized_memory(db, scope, execution, section=query.section)
        if query.generation is not None and query.generation != document.generation:
            raise ChatRunError("memory_changed", "长期记忆已变更，请从第一页读取", 409)
        try:
            return fit_page(document.content, query.offset, min(8192, result_budget - 16), lambda text, next_offset:
                            MemoryResult(generation=document.generation, content=text, next_offset=next_offset))
        except ValueError as exc:
            raise ChatRunError("memory_page_unavailable", "记忆读取位置无效或结果预算不足", 422) from exc

    return ToolDefinition(
        StructuredTool.from_function(coroutine=require_executor, name=READ_MEMORY,
            description="按需读取当前用户有效的长期记忆正文，仅作参考。",
            args_schema=MemoryArguments),
        MemoryResult,
        ToolPolicy(permission=MEMORY_READ, scene="memory_read", timeout_seconds=3.0,
                   harness_read_only=True, max_output_bytes=8192),
        execute,
    )
