from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field, JsonValue

from app.core.agent_run_state import AgentRunStatus
from app.rag.schemas.citation import RagCitation


class AgentChatResponse(BaseModel):
    """Run 回查和聊天提交使用相同的业务响应。"""

    conversation_id: int
    run_id: int
    client_request_id: UUID
    user_message_id: int
    assistant_message_id: int | None
    status: AgentRunStatus
    result_completeness: Literal["complete", "partial"] | None = None
    error_code: str | None
    context_incomplete: bool | None = None
    cancellation_pending: bool = False
    desktop_check: bool = False
    check_window_seconds: int = 0
    recoverable_reply: bool = False
    reply_paged: bool = False
    content_blocks: list[dict[str, JsonValue]]
    citations: list[RagCitation] = Field(default_factory=list)


class QueueRequestResponse(BaseModel):
    kind: Literal["queue"] = "queue"
    summary: str | None = None
    conversation_id: int
    client_request_id: UUID
    run_id: int | None
    status: Literal["pending", "applied", "cancelled", "timed_out", "rejected"]
    error_code: str | None = None


class RunControlResponse(BaseModel):
    conversation_id: int
    run_id: int
    client_request_id: UUID
    kind: Literal["steer", "pause", "resume", "cancel"]
    status: Literal["pending", "applied", "cancelled", "rejected"]
