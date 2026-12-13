import asyncio
import json
import math
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal
from uuid import UUID

from sqlalchemy import select, text, tuple_

from app.rag.models.knowledge_base import KnowledgeBase
from app.rag.models.knowledge_base_document import KnowledgeBaseDocument
from app.rag.chunking.contract import ChunkType, SourceGroups
from app.core.rag_settings import (
    COLLECTION_NAME,
    RAG_EVIDENCE_BYTES,
    RAG_EVIDENCE_TOKENS,
    RAG_RERANK_TOP,
)
from app.rag.runtime.identity import (
    DocumentScope,
    RagDataError,
    RagUnavailable,
    canonical_json,
    digest,
)
from app.rag.repositories.milvus_store import _scope_filter
from app.rag.parsing.canonical import Contract, Digest, SourceSpan
from app.rag.services.recall import RecallAccessDenied
from app.rag.runtime.rerank import encode_pair_input, sigmoid_once
from app.rag.repositories.knowledge_base_repository import (
    get_accessible_knowledge_base,
    readable_by,
)

MAX_HITS = RAG_RERANK_TOP


class EvidenceText(Contract):
    text: str
    source_spans: tuple[SourceSpan, ...]


class EvidenceHit(Contract):
    rank: int
    id: Digest
    knowledge_base_id: UUID
    document_id: UUID
    document_version_id: UUID
    document_name: str
    chunk_id: Digest
    chunk_type: ChunkType
    source_object_id: str | None = None
    fusion_score: float | None = None
    rerank_score: float
    chunk: EvidenceText
    context: EvidenceText | None = None
    parent_ref: Digest | None = None
    parent_status: Literal["not_applicable", "included", "omitted_budget"]

    @property
    def pair(self):
        return self.document_id, self.document_version_id


class ParentEvidence(Contract):
    ref: Digest
    knowledge_base_id: UUID
    document_id: UUID
    document_version_id: UUID
    parent_chunk_id: Digest
    text: str
    source_spans: tuple[SourceSpan, ...]


class RetrievalResult(Contract):
    status: Literal["ok", "no_evidence", "budget_insufficient"]
    retrieval_mode: Literal["hybrid"] | None = None
    budget_limited: bool = False
    hits: tuple[EvidenceHit, ...] = ()
    parents: tuple[ParentEvidence, ...] = ()


@dataclass(frozen=True)
class EvidenceBudget:
    token_limit: int
    byte_limit: int
    count_tokens: Callable[[str], int]
    wrap: Callable[[dict], object] = dict

    def __post_init__(self):
        if (
            not 0 < self.token_limit <= RAG_EVIDENCE_TOKENS
            or not 0 < self.byte_limit <= RAG_EVIDENCE_BYTES
        ):
            raise ValueError("证据预算须取调用链剩余量与部署上限的较小值")

    def fits(self, result):
        payload = canonical_json(self.wrap(result.model_dump(mode="json")))
        tokens = self.count_tokens(payload.decode("utf-8"))
        if type(tokens) is not int or tokens < 0:
            raise RagUnavailable("evidence_token_measure_unavailable")
        return len(payload) <= self.byte_limit and tokens <= self.token_limit


def _pair(record):
    return record.document_id, record.document_version_id


async def current_emission_names(sessions, user_id, kb_id, pairs, *, identities=()):
    async with sessions() as db:
        await db.execute(
            text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        )
        if (
            kb_id is not None
            and await get_accessible_knowledge_base(db, user_id, kb_id) is None
        ):
            raise RecallAccessDenied("知识库或文档不可访问")
        if not pairs:
            return {}
        if kb_id is None:
            scope = (
                *readable_by(user_id),
                tuple_(
                    KnowledgeBaseDocument.knowledge_base_id,
                    KnowledgeBaseDocument.document_id,
                    KnowledgeBaseDocument.document_version_id,
                ).in_(identities),
            )
        else:
            scope = (KnowledgeBaseDocument.knowledge_base_id == kb_id,)
        results = await db.execute(
            select(
                KnowledgeBaseDocument.document_id,
                KnowledgeBaseDocument.document_version_id,
                KnowledgeBaseDocument.name,
            )
            .join(
                KnowledgeBase,
                KnowledgeBase.id == KnowledgeBaseDocument.knowledge_base_id,
            )
            .where(
                *scope,
                KnowledgeBaseDocument.status == "ready",
                KnowledgeBaseDocument.progress == 100,
                tuple_(
                    KnowledgeBaseDocument.document_id,
                    KnowledgeBaseDocument.document_version_id,
                ).in_(pairs),
            )
        )
        return {(document, version): name for document, version, name in results.all()}


async def read_parent(milvus, candidate, timeout):
    if candidate.parent_chunk_id is None:
        return None
    scope = DocumentScope(
        candidate.knowledge_base_id,
        candidate.document_id,
        candidate.document_version_id,
    )
    attrs = (
        "id",
        "chunk_id",
        "knowledge_base_id",
        "document_id",
        "document_version_id",
        "parent_chunk_id",
        "parent_content",
        "source_spans",
    )
    rows = await milvus.query(
        collection_name=COLLECTION_NAME,
        filter=f"{_scope_filter(scope)} and id == {json.dumps(candidate.id)}",
        output_fields=list(attrs),
        consistency_level="Strong",
        timeout=timeout,
        limit=2,
    )
    if not rows:
        return None
    actual = rows[0]
    parents = actual.get("parent_content")
    expected_ids = (
        candidate.id,
        candidate.chunk_id,
        str(candidate.knowledge_base_id),
        str(candidate.document_id),
        str(candidate.document_version_id),
        candidate.parent_chunk_id,
    )
    try:
        sources = SourceGroups.model_validate(actual.get("source_spans"))
    except ValueError:
        raise RagDataError("父快照来源格式错误") from None
    if (
        len(rows) != 1
        or tuple(actual.get(key) for key in attrs[:6]) != expected_ids
        or sources != candidate.source_spans
        or not isinstance(parents, str)
        or not parents.strip()
        or len(parents.encode("utf-8")) > 65535
    ):
        raise RagDataError("真实命中缺少当前父快照或来源身份")
    return ParentEvidence(
        ref=digest(
            [
                str(scope.knowledge_base_id),
                str(scope.document_id),
                str(scope.document_version_id),
                candidate.parent_chunk_id,
            ]
        ),
        knowledge_base_id=scope.knowledge_base_id,
        document_id=scope.document_id,
        document_version_id=scope.document_version_id,
        parent_chunk_id=candidate.parent_chunk_id,
        text=parents,
        source_spans=sources.parent,
    )


def _hit(scored, probability, name, rank):
    candidate = scored.record
    context = (
        EvidenceText(
            text=candidate.context_text,
            source_spans=candidate.source_spans.context,
        )
        if candidate.context_text is not None
        else None
    )
    return EvidenceHit(
        rank=rank,
        id=candidate.id,
        knowledge_base_id=candidate.knowledge_base_id,
        document_id=candidate.document_id,
        document_version_id=candidate.document_version_id,
        document_name=name,
        chunk_id=candidate.chunk_id,
        chunk_type=candidate.chunk_type,
        source_object_id=candidate.source_object_id,
        fusion_score=scored.fusion_score,
        rerank_score=probability,
        chunk=EvidenceText(
            text=candidate.chunk_content, source_spans=candidate.source_spans.chunk
        ),
        context=context,
        parent_status="omitted_budget"
        if candidate.parent_chunk_id
        else "not_applicable",
    )


async def _assemble(recall, ranked, names, budget, milvus, deadline, *, max_hits):
    base = RetrievalResult(
        status="ok",
        retrieval_mode=recall.mode,
    )
    chosen, by_id = [], {}
    limited = False
    for scored, probability in ranked:
        candidate = scored.record
        if _pair(candidate) not in names:
            continue
        hit = _hit(scored, probability, names[_pair(candidate)], len(chosen) + 1)
        proposed = base.model_copy(update={"hits": (*chosen, hit)})
        if budget.fits(proposed):
            chosen.append(hit)
            by_id[hit.id] = candidate
            if len(chosen) == max_hits:
                break
        else:
            limited = True
    if not chosen:
        return base.model_copy(
            update={
                "status": "budget_insufficient" if limited else "no_evidence",
                "budget_limited": limited,
            }
        ), set()

    parents, observed, vanished = {}, {}, set()
    for i, hit in enumerate(chosen):
        candidate = by_id[hit.id]
        if candidate.parent_chunk_id is None:
            continue
        timeout = deadline - asyncio.get_running_loop().time()
        if timeout <= 0:
            raise TimeoutError("证据回查期限已到")
        parent = await read_parent(milvus, candidate, timeout)
        if parent is None:
            vanished.add(hit.pair)
            continue
        if parent.ref in observed and observed[parent.ref] != parent:
            raise RagDataError("同批父快照出现冲突")
        observed[parent.ref] = parent
        filled = hit.model_copy(
            update={"parent_ref": parent.ref, "parent_status": "included"}
        )
        proposed_hits = (*chosen[:i], filled, *chosen[i + 1 :])
        proposed_parents = parents | {parent.ref: parent}
        proposal = base.model_copy(
            update={"hits": proposed_hits, "parents": tuple(proposed_parents.values())}
        )
        if budget.fits(proposal):
            chosen[i] = filled
            parents = proposed_parents
        else:
            limited = True
    return base.model_copy(
        update={
            "hits": tuple(chosen),
            "parents": tuple(parents.values()),
            "budget_limited": limited,
        }
    ), vanished


def _finalize(result, names, budget):
    hits = tuple(
        hit.model_copy(update={"rank": i + 1, "document_name": names[hit.pair]})
        for i, hit in enumerate(hit for hit in result.hits if hit.pair in names)
    )
    if not hits:
        if result.hits:
            return result.model_copy(
                update={"hits": (), "parents": (), "status": "no_evidence"}
            )
        return result
    refs = {item.parent_ref for item in hits}
    parents = tuple(parent for parent in result.parents if parent.ref in refs)
    value = result.model_copy(update={"hits": hits, "parents": parents})
    if budget.fits(value):
        return value

    # 文档展示名在最后快照发生改变时，先去父快照，再按完整直接证据缩减。
    hits = tuple(
        hit.model_copy(update={"parent_ref": None, "parent_status": "omitted_budget"})
        if hit.parent_ref is not None
        else hit
        for hit in hits
    )
    for size in range(len(hits), 0, -1):
        value = result.model_copy(
            update={"hits": hits[:size], "parents": (), "budget_limited": True}
        )
        if budget.fits(value):
            return value
    return result.model_copy(
        update={
            "hits": (),
            "parents": (),
            "status": "budget_insufficient",
            "budget_limited": True,
        }
    )


class RetrievalService:
    def __init__(
        self,
        sessions,
        milvus,
        recall_service,
        *,
        rerank_tokenizer,
        rerank_budget,
        scorer,
        threshold,
    ):
        if threshold is not None and (
            not math.isfinite(threshold) or not 0 <= threshold <= 1
        ):
            raise ValueError("精排阈值须在已批准的量化范围内")
        self._sessions = sessions
        self._milvus = milvus
        self._recall = recall_service
        self._tokenizer = rerank_tokenizer
        self._rerank_budget = rerank_budget
        self._score = scorer
        self._threshold = threshold

    async def search(
        self,
        user_id,
        kb_id,
        query,
        *,
        document_id=None,
        deadline,
        budget,
        knowledge_base_ids=None,
    ):
        async with asyncio.timeout_at(deadline):
            recalled = await self._recall.recall(
                user_id, kb_id, query, document_id=document_id, deadline=deadline,
                **({"knowledge_base_ids": knowledge_base_ids} if knowledge_base_ids is not None else {}),
            )
            if not recalled.candidates:
                await current_emission_names(self._sessions, user_id, kb_id, ())
                return RetrievalResult(
                    status="no_evidence",
                    retrieval_mode=recalled.mode,
                )
            pairs = tuple(
                encode_pair_input(
                    candidate, query, self._tokenizer, self._rerank_budget
                )
                for candidate in recalled.candidates
            )
            logits = tuple(await self._score(pairs, deadline))
            if [(row.id, row.input_sha256) for row in logits] != [
                (row.id, row.input_sha256) for row in pairs
            ]:
                raise RagDataError("精排分数返回身份或顺序不匹配")
            scored = []
            for candidate, logit in zip(recalled.candidates, logits, strict=True):
                probability = sigmoid_once(logit.value)
                if probability >= self._threshold:
                    scored.append((candidate, logit.value, probability))
            ranked = [
                (entry[0], entry[2])
                for entry in sorted(scored, key=lambda x: (-x[1], x[0].record.id))
            ]
            all_pairs = frozenset(_pair(candidate.record) for candidate, _ in ranked)
            identities = {
                (candidate.record.knowledge_base_id, *_pair(candidate.record))
                for candidate, _ in ranked
            }
            emission_scope = {"identities": identities} if kb_id is None else {}
            names = await current_emission_names(
                self._sessions, user_id, kb_id, all_pairs, **emission_scope
            )
            for attempt in range(2):
                result, missing = await _assemble(
                    recalled,
                    ranked,
                    names,
                    budget,
                    self._milvus,
                    deadline,
                    max_hits=MAX_HITS,
                )
                current = await current_emission_names(
                    self._sessions, user_id, kb_id, all_pairs, **emission_scope
                )
                if missing & current.keys():
                    raise RagDataError("当前有效版本缺少父快照")
                selected = {hit.pair for hit in result.hits}
                if not selected - current.keys() or attempt == 1:
                    return _finalize(result, current, budget)
                names = current
            raise RagDataError("最终证据确认未完成")


@dataclass(frozen=True)
class SearchBinding:
    service: RetrievalService
    budget: EvidenceBudget
    request_seconds: float

    def __post_init__(self):
        if not 0 < self.request_seconds <= 30:
            raise ValueError("在线检索需要部署核验过的有界时限")
