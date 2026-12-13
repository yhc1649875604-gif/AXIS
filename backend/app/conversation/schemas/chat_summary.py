from typing import Annotated

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    field_validator,
    model_validator,
)
from pydantic_core import PydanticCustomError


def clean_entry(value: str) -> str:
    if "\x00" in value:
        raise PydanticCustomError("summary_nul", "摘要条目含非法字符")
    value = value.strip()
    if value.casefold().startswith(
        (
            "previous conversation was too long",
            "no previous conversation history",
            "error:",
            "provider error",
            "error generating summary",
            "摘要失败",
            "无法生成摘要",
            "模型调用失败",
        )
    ):
        raise PydanticCustomError("summary_placeholder", "摘要条目含失败占位")
    return value


SummaryEntry = Annotated[str, AfterValidator(clean_entry)]


class SummaryDocument(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    facts: list[SummaryEntry]
    constraints: list[SummaryEntry]
    decisions: list[SummaryEntry]
    open_items: list[SummaryEntry]
    superseded: list[SummaryEntry]

    @field_validator("*", mode="after")
    @classmethod
    def remove_blank_entries(cls, entries: list[str]) -> list[str]:
        return [entry for entry in entries if entry]

    @model_validator(mode="after")
    def require_meaningful_entry(self):
        if not any(getattr(self, name) for name in type(self).model_fields):
            raise PydanticCustomError("summary_empty", "摘要至少需要一条有效记录")
        return self


class RunSummaryDocument(BaseModel):
    """Current Run execution summary; separate from cross-conversation memory."""

    model_config = ConfigDict(extra="forbid", strict=True)

    completed: list[SummaryEntry]
    results: list[SummaryEntry]
    errors: list[SummaryEntry]
    remaining: list[SummaryEntry]

    @field_validator("*", mode="after")
    @classmethod
    def remove_blank_entries(cls, entries: list[str]) -> list[str]:
        return [entry for entry in entries if entry]

    @model_validator(mode="after")
    def require_meaningful_entry(self):
        if not any(getattr(self, name) for name in type(self).model_fields):
            raise PydanticCustomError("summary_empty", "摘要至少需要一条有效记录")
        return self
