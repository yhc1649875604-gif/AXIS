from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

SkillName = Annotated[
    str,
    StringConstraints(
        min_length=1, max_length=64, pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$"
    ),
]
SkillDescription = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1024)
]


class SkillMetadata(BaseModel):
    model_config = ConfigDict(strict=True, extra="allow", frozen=True)

    name: SkillName
    description: SkillDescription
    license: str | None = None
    compatibility: Annotated[str, StringConstraints(max_length=500)] | None = None
    metadata: dict[str, str] | None = None
    allowed_tools: str | None = Field(default=None, alias="allowed-tools")
