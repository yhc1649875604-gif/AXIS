from typing import Literal
from uuid import UUID

from pydantic import Field, model_validator

from app.rag.runtime.identity import digest
from app.rag.parsing.canonical import Contract, Digest, Positive, SourceSpan

ChunkType = Literal[
    "text", "list", "table", "image", "code", "formula", "clause", "step", "quote"
]


class SourceGroups(Contract):
    chunk: tuple[SourceSpan, ...] = Field(min_length=1)
    context: tuple[SourceSpan, ...] = ()
    parent: tuple[SourceSpan, ...] = ()


class ChunkRecord(Contract):
    chunk_id: Digest
    knowledge_base_id: UUID
    document_id: UUID
    document_version_id: UUID
    chunk_role: Literal["retrieval", "context"]
    chunk_type: ChunkType
    parent_chunk_id: Digest | None = None
    source_object_id: str | None = None
    source_element_ids: tuple[str, ...] = Field(min_length=1)
    heading_path: tuple[str, ...] = ()
    source_spans: SourceGroups
    sequence: Positive
    chunk_content: str
    context_text: str | None = None
    parent_content: str | None = None
    token_count: Positive | None = None
    strategy_version: str
    strategy_config_hash: Digest
    parser_artifact_hash: Digest
    content_hash: Digest

    @model_validator(mode="after")
    def check_invariants(self):
        if not self.chunk_content.strip() or (
            self.context_text is not None and not self.context_text.strip()
        ):
            raise ValueError("正文与实际补全必须非空白")
        if (
            tuple(dict.fromkeys(span.element_id for span in self.source_spans.chunk))
            != self.source_element_ids
        ):
            raise ValueError("正文来源与元素清单不一致")
        if (self.context_text is not None) != bool(self.source_spans.context):
            raise ValueError("补全与补全来源必须同时存在")
        if (
            len(
                {
                    self.parent_chunk_id is not None,
                    self.parent_content is not None,
                    bool(self.source_spans.parent),
                }
            )
            != 1
        ):
            raise ValueError("父 ID、完整快照与来源必须同时存在")
        if self.chunk_role == "context":
            if (
                self.token_count is not None
                or self.context_text is not None
                or self.parent_chunk_id is not None
            ):
                raise ValueError("内部父块不参与模型输入或再次回填")
        elif self.token_count is None:
            raise ValueError("检索块必须提供完整向量输入长度")
        spans = self.source_spans.model_dump(mode="json")
        content_hash = digest(
            [
                self.chunk_type,
                self.chunk_content,
                self.context_text,
                self.source_object_id,
                spans["chunk"],
                spans["context"],
            ]
        )
        if self.content_hash != content_hash or self.chunk_id != digest(
            [
                str(self.document_version_id),
                self.parser_artifact_hash,
                self.strategy_version,
                self.strategy_config_hash,
                self.chunk_role,
                spans["chunk"],
                self.sequence,
                content_hash,
            ]
        ):
            raise ValueError("分块声明身份与当前正文及来源不一致")
        return self

    @property
    def physical_id(self):
        return digest(
            [
                str(self.knowledge_base_id),
                str(self.document_id),
                str(self.document_version_id),
                self.chunk_id,
            ]
        )
