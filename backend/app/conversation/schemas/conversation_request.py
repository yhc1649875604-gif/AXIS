from typing import Annotated
from uuid import UUID

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    computed_field,
)


class ConversationCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    project_id: UUID | None = None

    title: Annotated[
        str,
        StringConstraints(strip_whitespace=True, min_length=1),
    ]


class ConversationUpdate(BaseModel):
    title: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]


class ConversationResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    user_id: int
    title: str
    model_id: str
    project_id: UUID | None = None

    @computed_field
    @property
    def user_id_str(self) -> str:
        return str(self.user_id)


class ConversationModelUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    model_id: Annotated[
        str,
        StringConstraints(
            strip_whitespace=True,
            min_length=1,
            max_length=64,
        ),
    ]


class ActivityCursor(BaseModel):
    at: AwareDatetime
    id: int = Field(gt=0)


class LibraryQuery(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    query: str = Field(default='', max_length=128)
    after: ActivityCursor | None = None
    only_id: int | None = Field(default=None, gt=0)
    limit: int = Field(default=20, ge=1, le=100)
    candidates: bool = False


class LibraryEntry(ConversationResponse):
    last_activity_at: AwareDatetime | None
    title_source: str
    title_status: str
    task_id: int | None = None
    project_name: str | None = None
    match_id: int | None = None
    snippet: str | None = None


class LibraryPage(BaseModel):
    naming_enabled: bool
    items: list[LibraryEntry]
    next: ActivityCursor | None


class NameRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    model_id: str = Field(min_length=1, max_length=64)
    confirmed: bool = Field(default=False, strict=True)
    retry: bool = Field(default=False, strict=True)
    task_id: int = Field(gt=0)
