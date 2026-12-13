from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator


class RagScope(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    mode: Literal["auto", "selected", "off"] = "auto"
    knowledge_base_ids: tuple[UUID, ...] = Field(default=(), max_length=100)

    @model_validator(mode="after")
    def canonical_scope(self):
        if self.mode == "selected" and not self.knowledge_base_ids:
            raise ValueError("指定检索须选择至少一个知识库")
        if self.mode != "selected" and self.knowledge_base_ids:
            raise ValueError("仅 selected 模式允许指定知识库")
        if len(set(self.knowledge_base_ids)) != len(self.knowledge_base_ids):
            raise ValueError("知识库范围不能重复")
        object.__setattr__(self, "knowledge_base_ids", tuple(sorted(self.knowledge_base_ids)))
        return self

    def intersect(self, parent: "RagScope") -> "RagScope":
        if "off" in (self.mode, parent.mode):
            return RagScope(mode="off")
        if parent.mode == "auto":
            return self
        if self.mode == "auto":
            return parent
        common = set(self.knowledge_base_ids).intersection(parent.knowledge_base_ids)
        return RagScope(mode="selected", knowledge_base_ids=tuple(common)) if common else RagScope(mode="off")
