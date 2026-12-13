from typing import Annotated, Literal
from uuid import UUID

from pydantic import UUID4, BaseModel, ConfigDict, Field, StringConstraints, model_validator

from app.conversation.schemas.content_blocks import ContentBlocksChatRequest
from app.rag.schemas.run_scope import RagScope


class _ChatRequestBase(ContentBlocksChatRequest):
    """聊天请求共用字段；用户不能选择知识库范围。"""

    client_request_id: UUID4
    answer_only: bool = Field(default=False, strict=True)
    planning_mode: Literal["auto", "required"] = "auto"
    model_id: Annotated[str, StringConstraints(min_length=1, max_length=64)] | None = (
        Field(
            default=None,
        )
    )


class AgentChatRequest(_ChatRequestBase):
    """Public request. Knowledge-base scope is server-managed."""

    @model_validator(mode="before")
    @classmethod
    def reject_legacy_rag_scope(cls, value):
        if isinstance(value, dict) and "rag_scope" in value:
            raise ValueError("客户端版本过旧，知识库范围已由 AXIS 自动管理，请更新客户端。")
        return value


class ScopedAgentChatRequest(_ChatRequestBase):
    """Internal accepted request with the server-assigned retrieval scope."""

    rag_scope: RagScope


class RunControlRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    client_request_id: UUID4
    kind: Literal["pause", "resume", "cancel"]


class RunRetryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    client_request_id: UUID4
    execution_id: UUID
    attempt: int = Field(ge=1, le=3)
