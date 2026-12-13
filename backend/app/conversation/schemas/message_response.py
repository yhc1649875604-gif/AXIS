from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue

from app.core.agent_run_state import AgentRunStatus
from app.rag.schemas.citation import RagCitation


class MessageResponse(BaseModel):
    """单条业务消息的响应模型。"""

    model_config = ConfigDict(from_attributes=True)

    id: int
    conversation_id: int
    role: Literal["user", "assistant"]

    # 统一使用结构化 Content Blocks。
    # 目前保留 JSON 类型兼容性，后续对接统一输出块模型。
    content_blocks: list[dict[str, JsonValue]]
    citations: list[RagCitation] = Field(default_factory=list)

    created_at: datetime
    run_status: AgentRunStatus | None = None
    error_code: str | None = None
    harness_run_id: int | None = None
    reply_run_id: int | None = None
    tool_count: int | None = None
    elapsed_seconds: int | None = None
    result_completeness: str | None = None
    approvals: list[dict[str, JsonValue]] = Field(default_factory=list)
    artifacts: list[dict[str, JsonValue]] = Field(default_factory=list)
    reply_paged: bool = False


class MessagePageResponse(BaseModel):
    """会话历史消息的游标分页响应模型。"""

    # 按权威会话时间线排列，Harness 消息不一定按 ID 递增。
    messages: list[MessageResponse]

    # 是否存在更早的消息。
    has_more: bool

    # 下一页游标；没有更早记录时返回 None。
    next_cursor: int | None
