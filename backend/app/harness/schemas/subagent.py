from datetime import datetime
from typing import Annotated
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
Guidance = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=8000)]
ToolId = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_]{0,63}$")]


class StaticSubagentInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Name
    description: str = Field(default="", max_length=500)
    system_prompt: Guidance
    tool_ids: list[ToolId] = Field(default_factory=list, max_length=24)
    skill_ids: list[UUID] = Field(default_factory=list, max_length=12)
    model_id: str | None = Field(default=None, max_length=64)
    enabled: bool = True


class StaticSubagentView(StaticSubagentInput):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    created_at: datetime
    updated_at: datetime
