from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, StringConstraints, field_validator

Name = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)
]
Description = Annotated[str, StringConstraints(max_length=500)]
UserId = Annotated[
    str, StringConstraints(strict=True, pattern=r"^[1-9][0-9]{0,18}$")
]
KnowledgeBaseStatus = Literal["active", "disabled"]


class KnowledgeBaseCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: Name
    description: Description | None = None


class KnowledgeBaseUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: Name | None = None
    description: Description | None = None

    @field_validator("name")
    @classmethod
    def validate_explicit_name(cls, value):
        if value is None:
            raise ValueError("知识库名称不能为空")
        return value


class KnowledgeBaseStatusUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    status: KnowledgeBaseStatus


class KnowledgeBaseResponse(BaseModel):
    id: UUID
    name: str
    description: str | None
    owner_user_id: UserId
    is_owner: bool
    status: KnowledgeBaseStatus
    created_at: datetime
    updated_at: datetime
