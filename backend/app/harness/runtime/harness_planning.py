"""Plan validation; stable IDs assigned by the trusted application."""

from uuid import NAMESPACE_URL, uuid5

from pydantic import BaseModel, ConfigDict, Field, model_validator
from typing import Literal

from app.core.exceptions import ChatRunError


class TodoProposal(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    id: str | None = None
    content: str = Field(min_length=1, max_length=20000)
    status: Literal["pending", "in_progress", "completed", "failed", "skipped", "cancelled"] = "pending"
    reason: str | None = Field(default=None, max_length=2048)

    @model_validator(mode="after")
    def check_reason(self):
        if self.status in ("failed", "skipped", "cancelled") and not self.reason:
            raise ValueError("此状态必须说明原因")
        return self


class TodoWrite(BaseModel):
    model_config = ConfigDict(extra="forbid")
    todos: list[TodoProposal] = Field(min_length=1)
    reason: str = Field(min_length=1, max_length=2048)
    ordered: bool | None = Field(default=None, description="用户明确要求确认执行顺序时为 true")
    source: Literal["agent_proposal", "user_guidance"] = Field(
        default="agent_proposal", description="依据用户实际引导或补充要求变更时为 user_guidance，否则为 agent_proposal"
    )


class InputQuestion(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    question: str = Field(min_length=1, max_length=4000)


def normalize_todos(proposals, previous, anchor, *, amendment=False, required_ids=None):
    if not proposals:
        raise ChatRunError("invalid_plan", "正式计划至少包含一个任务", 422)
    old = {row["id"]: row for row in previous}
    result = []
    used = set()
    for index, proposal in enumerate(proposals):
        item = TodoProposal.model_validate(proposal).model_dump()
        identity = item["id"]
        if identity is None:
            identity = str(uuid5(NAMESPACE_URL, f"harness:todo:{anchor}:{index}"))
            item["id"], item["status"], item["reason"] = identity, "pending", None
        elif identity not in old:
            raise ChatRunError("invalid_plan", "Todo ID 不属于当前计划", 422)
        if identity in used:
            raise ChatRunError("invalid_plan", "Todo ID 重复", 422)
        used.add(identity)
        result.append(item)
        if identity in old:
            prior = old[identity]
            if prior["status"] == "completed" and item["content"] != prior["content"]:
                raise ChatRunError("invalid_plan", "已完成事项的实际内容必须保留", 422)
            if amendment and item["status"] != prior["status"] and item["status"] not in ("skipped", "cancelled"):
                raise ChatRunError("invalid_plan", "修改草案不能改写真实执行进度", 422)
            if prior["status"] == "completed" and item["status"] not in ("completed", "in_progress"):
                raise ChatRunError("invalid_plan", "已完成事项不能被改写为未执行", 422)
    if (set(old) if required_ids is None else set(required_ids)) - used:
        raise ChatRunError("invalid_plan", "必须保留已有 Todo 及其真实状态", 422)
    return result


def plan_identity(todos, *, ordered=False):
    identity = [(item["id"], item["content"], item["status"] if item["status"] in ("skipped", "cancelled") else None) for item in todos]
    return identity if ordered else sorted(identity)
