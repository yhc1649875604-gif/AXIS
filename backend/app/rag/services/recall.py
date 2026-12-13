import asyncio
import json
import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal
from uuid import UUID

from sqlalchemy import select, text

from app.rag.models.knowledge_base import KnowledgeBase
from app.rag.models.knowledge_base_document import KnowledgeBaseDocument
from app.rag.chunking.contract import ChunkType, SourceGroups
from app.core.rag_settings import (
    COLLECTION_NAME,
    RAG_DENSE_SPARSE_WEIGHTS,
    RAG_DENSE_TOP,
    RAG_FUSION_TOP,
    RAG_NPROBE,
    RAG_SPARSE_TOP,
)
from app.rag.runtime.embedding import convert_dense, convert_sparse
from app.rag.runtime.identity import RagDataError, RagUnavailable, digest
from app.rag.runtime.model_inputs import checked_bge_ids
from app.rag.parsing.canonical import Contract, Digest
from app.rag.repositories.knowledge_base_repository import (
    get_accessible_knowledge_base,
    readable_by,
)

VERSION_FILTER = "document_version_id in "
CANDIDATE_FIELDS = (
    "id",
    "chunk_id",
    "knowledge_base_id",
    "document_id",
    "document_version_id",
    "chunk_content",
    "context_text",
    "chunk_type",
    "source_object_id",
    "parent_chunk_id",
    "source_spans",
)


class RecallAccessDenied(Exception):
    """库或显式限定的文档不可访问。"""


class RecallRangeTooLarge(ValueError):
    """授权范围超过批准的精确过滤容量。"""


class RecallInputInvalid(ValueError):
    """合法模型输入的格式或容量检查失败。"""


@dataclass(frozen=True)
class PublishedDocument:
    document_id: UUID
    document_version_id: UUID
    name: str
    knowledge_base_id: UUID | None = None


@dataclass(frozen=True)
class PublishedScope:
    knowledge_base_id: UUID | None
    documents: tuple[PublishedDocument, ...]

    @property
    def pairs(self):
        return frozenset(
            (row.document_id, row.document_version_id) for row in self.documents
        )

    @property
    def identities(self):
        return frozenset(
            (
                self.knowledge_base_id or row.knowledge_base_id,
                row.document_id,
                row.document_version_id,
            )
            for row in self.documents
        )

    def expression(self, max_filter_bytes):
        if not self.documents:
            raise RecallRangeTooLarge("没有可构建过滤表达式的范围")
        # PostgreSQL enforces a globally unique version UUID. Returned hits are
        # still validated against the exact authorized library/document/version.
        versions = sorted(str(row.document_version_id) for row in self.documents)
        expression = VERSION_FILTER + json.dumps(versions, separators=(",", ":"))
        if len(expression.encode("utf-8")) > max_filter_bytes:
            raise RecallRangeTooLarge("检索范围超过安全容量")
        return expression


async def authorized_scope(sessions, user_id, kb_id, document_id=None, *, max_pairs, knowledge_base_ids=None):
    if (
        type(user_id) is not int
        or user_id < 1
        or (
            kb_id is None
            and document_id is not None
            or kb_id is not None
            and not isinstance(kb_id, UUID)
        )
    ):
        raise RecallAccessDenied("知识库或文档不可访问")
    if knowledge_base_ids is not None and kb_id is not None and kb_id not in knowledge_base_ids:
        raise RecallAccessDenied("知识库不在受理检索范围")
    async with sessions() as db:
        # 权限与发布范围在同一短只读快照确认。在向量化前结束事务。
        await db.execute(
            text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        )
        if kb_id is None:
            rows = (
                await db.execute(
                    select(
                        KnowledgeBaseDocument.document_id,
                        KnowledgeBaseDocument.document_version_id,
                        KnowledgeBaseDocument.name,
                        KnowledgeBaseDocument.knowledge_base_id,
                    )
                    .join(
                        KnowledgeBase,
                        KnowledgeBase.id == KnowledgeBaseDocument.knowledge_base_id,
                    )
                    .where(
                        *readable_by(user_id),
                        *((KnowledgeBase.id.in_(knowledge_base_ids),) if knowledge_base_ids is not None else ()),
                        KnowledgeBaseDocument.status == "ready",
                        KnowledgeBaseDocument.progress == 100,
                    )
                    .order_by(KnowledgeBaseDocument.document_id)
                    .limit(max_pairs + 1)
                )
            ).all()
            if len(rows) > max_pairs:
                raise RecallRangeTooLarge("自动检索范围超过安全容量")
            return PublishedScope(None, tuple(PublishedDocument(*row) for row in rows))
        kb = await get_accessible_knowledge_base(db, user_id, kb_id)
        if kb is None:
            raise RecallAccessDenied("知识库或文档不可访问")
        query = select(
            KnowledgeBaseDocument.document_id,
            KnowledgeBaseDocument.document_version_id,
            KnowledgeBaseDocument.name,
            KnowledgeBaseDocument.status,
            KnowledgeBaseDocument.progress,
        ).where(KnowledgeBaseDocument.knowledge_base_id == kb_id)
        if document_id is not None:
            if not isinstance(document_id, UUID):
                raise RecallAccessDenied("知识库或文档不可访问")
            row = (
                await db.execute(
                    query.where(KnowledgeBaseDocument.document_id == document_id)
                )
            ).one_or_none()
            if row is None:
                raise RecallAccessDenied("知识库或文档不可访问")
            documents = (
                (PublishedDocument(*row[:3]),)
                if (row.status, row.progress) == ("ready", 100)
                else ()
            )
        else:
            rows = (
                await db.execute(
                    query.where(
                        KnowledgeBaseDocument.status == "ready",
                        KnowledgeBaseDocument.progress == 100,
                    )
                    .order_by(
                        KnowledgeBaseDocument.document_id,
                        KnowledgeBaseDocument.document_version_id,
                    )
                    .limit(max_pairs + 1)
                )
            ).all()
            if len(rows) > max_pairs:
                raise RecallRangeTooLarge("检索范围过大，请指定文档")
            documents = tuple(PublishedDocument(*row[:3]) for row in rows)
    return PublishedScope(kb_id, documents)


class RecallCandidate(Contract):
    id: Digest
    chunk_id: Digest
    knowledge_base_id: UUID
    document_id: UUID
    document_version_id: UUID
    chunk_content: str
    context_text: str | None = None
    chunk_type: ChunkType
    source_object_id: str | None = None
    parent_chunk_id: Digest | None = None
    source_spans: SourceGroups


@dataclass(frozen=True)
class ScoredCandidate:
    record: RecallCandidate
    fusion_score: float


@dataclass(frozen=True)
class RecallResult:
    scope: PublishedScope
    mode: Literal["hybrid"] | None
    candidates: tuple[ScoredCandidate, ...]


def _parse_hits(raw, scope):
    from pymilvus.client.entity_helper import convert_to_json

    if len(raw) != 1:
        raise RagDataError("检索结果的查询批形态不符合一次 query")
    found = {}
    identities = scope.identities
    for item in raw[0]:
        if not isinstance(item, Mapping) or not isinstance(item.get("entity"), Mapping):
            raise RagDataError("候选响应无法核对实体")
        score = item.get("distance", item.get("score"))
        if (
            not isinstance(score, (int, float))
            or isinstance(score, bool)
            or not math.isfinite(score)
            or not 0 <= score <= 1
        ):
            raise RagDataError("候选召回分数非法")
        payload = dict(item["entity"])
        if "id" in payload and payload["id"] != item.get("id"):
            raise RagDataError("外层命中和实体物理主键不同")
        payload["id"] = item.get("id")
        try:
            record = RecallCandidate.model_validate(payload)
        except ValueError:
            raise RagDataError("候选字段或来源契约不一致") from None
        if (
            record.knowledge_base_id,
            record.document_id,
            record.document_version_id,
        ) not in identities or record.id != digest(
            [
                str(record.knowledge_base_id),
                str(record.document_id),
                str(record.document_version_id),
                record.chunk_id,
            ]
        ):
            raise RagDataError("物理命中不属于可检索的精确授权范围")
        if (
            any(
                value is not None
                and (not value.strip() or len(value.encode("utf-8")) > maximum)
                for value, maximum in (
                    (record.chunk_content, 65535),
                    (record.context_text, 65535),
                    (record.source_object_id, 256),
                )
            )
            or (record.context_text is not None) != bool(record.source_spans.context)
            or (record.parent_chunk_id is not None) != bool(record.source_spans.parent)
            or len(convert_to_json(record.source_spans.model_dump(mode="json"))) > 61440
        ):
            raise RagDataError("候选正文、补全或父来源不能安全交接")
        scored = ScoredCandidate(record, fusion_score=score)
        if record.id in found and found[record.id] != scored:
            raise RagDataError("同物理 ID 命中内容或分数冲突")
        found[record.id] = scored
    if len(found) > RAG_FUSION_TOP:
        raise RagDataError("召回返回超过已配置的上限")

    def rank(entry):
        return -entry.fusion_score, entry.record.id

    return tuple(sorted(found.values(), key=rank)[:RAG_FUSION_TOP])


class RecallService:
    def __init__(
        self,
        sessions,
        milvus,
        *,
        query_encoder,
        tokenizer,
        query_limit,
        max_filter_bytes,
    ):
        if max_filter_bytes < len(VERSION_FILTER) + 40 or not 1 <= query_limit <= 512:
            raise ValueError("需明确批准精确过滤容量及查询上限")
        self._sessions = sessions
        self._milvus = milvus
        self._embed = query_encoder
        self._tokenizer = tokenizer
        self._query_limit = query_limit
        # 每个 UUID 占 36 字节，另有引号和分隔逗号；整个列表净加 1 字节。
        self._max_scope_pairs = (max_filter_bytes - len(VERSION_FILTER) - 1) // 39
        self._max_filter_bytes = max_filter_bytes
        self._excluded = {
            tokenizer.cls_token_id,
            tokenizer.eos_token_id,
            tokenizer.pad_token_id,
            tokenizer.unk_token_id,
        }

    async def recall(self, user_id, kb_id, query, *, document_id=None, deadline, knowledge_base_ids=None):
        from pymilvus import AnnSearchRequest, WeightedRanker

        clock = asyncio.get_running_loop().time
        async with asyncio.timeout_at(deadline):
            scope = await authorized_scope(
                self._sessions,
                user_id,
                kb_id,
                document_id,
                max_pairs=self._max_scope_pairs,
                knowledge_base_ids=knowledge_base_ids,
            )
            if not scope.documents:
                return RecallResult(scope, None, ())
            expression = scope.expression(self._max_filter_bytes)
            try:
                ids = checked_bge_ids(
                    self._tokenizer, query, self._query_limit, query=True
                )
            except ValueError:
                raise RecallInputInvalid("问题为空白或过长，请缩短后重试") from None
            dense, sparse = await self._embed(query, deadline)
            dense = list(convert_dense(dense))
            if not isinstance(sparse, dict) or any(
                type(key) is not int for key in sparse
            ):
                raise RagDataError("查询 Sparse 词项格式非法")
            sparse = convert_sparse(
                tuple(sparse.values()), tuple(sparse), set(ids) - self._excluded, set()
            )

            timeout = deadline - clock()
            if timeout <= 0:
                raise TimeoutError("检索期限已到")
            params_dense = {"metric_type": "IP", "params": {"nprobe": RAG_NPROBE}}
            params_sparse = {"metric_type": "IP", "params": {"drop_ratio_search": 0.0}}
            if not sparse:
                raise RagUnavailable("empty_sparse")
            reqs = [
                AnnSearchRequest(
                    [dense],
                    "dense_vector",
                    params_dense,
                    RAG_DENSE_TOP,
                    expr=expression,
                ),
                AnnSearchRequest(
                    [sparse],
                    "sparse_vector",
                    params_sparse,
                    RAG_SPARSE_TOP,
                    expr=expression,
                ),
            ]
            ranker = WeightedRanker(*RAG_DENSE_SPARSE_WEIGHTS, norm_score=True)
            hits = await self._milvus.hybrid_search(
                collection_name=COLLECTION_NAME,
                reqs=reqs,
                ranker=ranker,
                limit=RAG_FUSION_TOP,
                output_fields=list(CANDIDATE_FIELDS),
                consistency_level="Strong",
                timeout=timeout,
            )
            return RecallResult(scope, "hybrid", _parse_hits(hits, scope))
