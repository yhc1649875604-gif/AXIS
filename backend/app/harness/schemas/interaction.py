from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.harness.runtime.harness_planning import TodoProposal


class InteractionResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    response_id: UUID
    request_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    decision: Literal["approve", "amend_and_approve", "reject", "replan", "provide_input"]
    todos: list[TodoProposal] | None = None
    reason: str | None = Field(default=None, min_length=1, max_length=512)
    text: str | None = Field(default=None, min_length=1, max_length=20000)

    @model_validator(mode="after")
    def verify_payload(self):
        if (self.todos is not None) != (self.decision == "amend_and_approve"):
            raise ValueError("修改后批准必须包含实际计划")
        if (self.text is not None) != (self.decision == "provide_input"):
            raise ValueError("补充输入必须包含实际用户表达")
        if self.reason is not None and self.decision not in ("reject", "replan"):
            raise ValueError("该响应不能附带拒绝或重规划原因")
        return self


class InteractionReconsiderRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
