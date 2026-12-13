from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

from app.extensions.schemas.remote_mcp import Revision
from app.sandbox.services.wheel_lock import validated_pins

ToolName = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_-]{1,63}$")]


class PythonToolSource(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)
    name: ToolName
    description: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
    source: Annotated[str, Field(min_length=1, max_length=65_536, repr=False)]
    input_schema: dict = Field(max_length=40)
    test_input: dict = Field(max_length=50)
    dependencies: list[str] = Field(default_factory=list, max_length=12)

    @field_validator('dependencies')
    @classmethod
    def exact_dependencies(cls, value):
        return validated_pins(value)


class PythonToolReplacement(PythonToolSource):
    revision: Revision


class PythonToolSummary(BaseModel):
    id: UUID
    name: str
    description: str
    input_schema: dict
    dependencies: list[str] = Field(default_factory=list)
    enabled: bool
    validation_state: Literal["pending", "validating", "passed", "rejected"]
    validation_error: str | None
    revision: int
