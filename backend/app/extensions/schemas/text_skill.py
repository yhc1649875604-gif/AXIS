from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.skills.schemas.skill_metadata import SkillName
from app.skills.services.skill_document import SKILL_DOCUMENT_BYTES


class SkillSource(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    directory: SkillName
    document: str = Field(min_length=1, max_length=SKILL_DOCUMENT_BYTES, repr=False)

    @field_validator("document")
    @classmethod
    def bounded_document(cls, value):
        if value is not None and (len(value.encode("utf-8")) > SKILL_DOCUMENT_BYTES or "\0" in value):
            raise ValueError("SKILL.md 字节数超限或包含空字符")
        return value


class SkillReplacement(SkillSource):
    revision: int = Field(ge=1, lt=2**31 - 1)


class SkillSwitch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision: int = Field(ge=1, lt=2**31 - 1)
    enabled: bool


class SkillSummary(BaseModel):
    id: UUID
    name: str
    description: str | None
    validation_state: Literal["pending", "validating", "passed", "rejected"]
    validation_error: str | None
    content_sha256: str | None
    enabled: bool
    revision: int


class SkillBundle(BaseModel):
    model_config = ConfigDict(extra="forbid")
    directory: SkillName
    archive: str | None = Field(default=None, min_length=1, max_length=699052, repr=False)
    files: dict[str, str | dict[Literal["base64"], str]] | None = Field(default=None, min_length=1, max_length=48, repr=False)


class SkillBundleReplacement(SkillBundle):
    revision: int = Field(ge=1, lt=2**31 - 1)
