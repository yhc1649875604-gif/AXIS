from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

CITATION_BLOCK_TYPE = "rag_citations_v1"
MAX_CITATIONS = 8


class CitationLocator(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    page: int | None = Field(default=None, ge=1, strict=True)
    slide: int | None = Field(default=None, ge=1, strict=True)
    frame: int | None = Field(default=None, ge=1, strict=True)
    sheet: str | None = Field(default=None, min_length=1, max_length=128)
    cell_range: str | None = Field(default=None, min_length=1, max_length=40)
    line_start: int | None = Field(default=None, ge=1, strict=True)
    line_end: int | None = Field(default=None, ge=1, strict=True)

    @model_validator(mode="after")
    def check_scope(self):
        if (
            self.cell_range is not None
            and self.sheet is None
            or (self.line_start is None) != (self.line_end is None)
            or self.line_start is not None
            and self.line_end < self.line_start
        ):
            raise ValueError("引用位置范围无效")
        return self


class CitationTarget(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    knowledge_base_id: UUID
    document_id: UUID
    document_version_id: UUID
    source_kind: Literal["chunk", "context", "parent"]
    locators: tuple[CitationLocator, ...] = Field(max_length=4)

    @property
    def identity(self):
        return self.knowledge_base_id, self.document_id, self.document_version_id


class StoredCitation(CitationTarget):
    citation_id: UUID
    ordinal: int = Field(ge=1, le=MAX_CITATIONS, strict=True)


class RagCitation(StoredCitation):
    document_name: str
