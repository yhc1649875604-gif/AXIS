import json
import re
from uuid import uuid4

from app.rag.runtime.identity import canonical_json
from app.rag.schemas.citation import (
    CITATION_BLOCK_TYPE,
    MAX_CITATIONS,
    CitationLocator,
    CitationTarget,
    StoredCitation,
)

_MARKER = re.compile(r"\[\[ref:([a-f0-9]{32})\]\]")
_ANY_MARKER = re.compile(r"\[\[ref:[^\r\n]*?\]\]", re.IGNORECASE)


def _target(document, kind, spans):
    locators = []
    for span in spans:
        try:
            locator = CitationLocator.model_validate(
                {
                    field: span[field]
                    for field in CitationLocator.model_fields
                    if field in span
                }
            )
        except ValueError:
            continue
        if locator not in locators and any(
            value is not None for value in locator.model_dump().values()
        ):
            locators.append(locator)
        if len(locators) == 4:
            break
    return CitationTarget(
        knowledge_base_id=document["knowledge_base_id"],
        document_id=document["document_id"],
        document_version_id=document["document_version_id"],
        source_kind=kind,
        locators=tuple(locators),
    )


def annotate_projection(
    content, budget, wire, *, capacity=MAX_CITATIONS, short_labels=False
):
    """只为本次投影真正保留的三类证据生成标记。作用域在请求结束后丢弃。"""
    if capacity <= 0:
        return content, {}
    envelope = json.loads(content)
    payload = envelope["evidence"]
    if payload.get("status") != "ok":
        return content, {}
    candidates = []
    for hit in payload["hits"]:
        candidates.append((hit, "chunk", hit["chunk"]))
        if hit["context"] is not None:
            candidates.append((hit, "context", hit["context"]))
    candidates.extend((parent, "parent", parent) for parent in payload["parents"])
    aliases = {}
    for document, kind, subsection in candidates:
        if len(aliases) >= capacity:
            break
        alias = f"S{len(aliases) + 1}" if short_labels else uuid4().hex
        target = _target(document, kind, subsection["source_spans"])
        subsection["citation_marker"] = alias if short_labels else f"[[ref:{alias}]]"
        updated = canonical_json(envelope).decode()
        outbound = canonical_json(wire(updated))
        if (
            len(outbound) <= budget.byte_limit
            and budget.count_tokens(outbound.decode()) <= budget.token_limit
        ):
            aliases[alias] = target
            content = updated
        else:
            del subsection["citation_marker"]
    return content, aliases


def attach_known_citations(blocks, targets):
    """将已通过最终回答校验的来源直接写入公开引用。"""
    citations = [
        StoredCitation(
            **target.model_dump(), citation_id=uuid4(), ordinal=number
        ).model_dump(mode="json", exclude_none=True)
        for number, target in enumerate(targets, start=1)
    ]
    text = _ANY_MARKER.sub("", blocks[0]["text"]).strip()
    references = " ".join(f"[{number}]" for number in range(1, len(citations) + 1))
    return [
        {"type": "text", "text": f"{text}\n\n{references}"},
        {"type": CITATION_BLOCK_TYPE, "items": citations},
    ]


async def verify_search_result(db, user_id, scope, result, *, lock=False):
    """Recheck every evidence identity, including sections without a citation marker."""
    from app.core.exceptions import ChatRunError
    from app.rag.schemas.run_scope import RagScope
    from app.rag.services.rag_citation_service import allowed_citation_targets

    config = RagScope.model_validate(scope) if scope is not None else None
    if config is None or config.mode == "off":
        raise ChatRunError("rag_scope_denied", "检索范围已失效，请开启新任务")
    try:
        evidence = result["evidence"]
        candidates = []
        markers = {}
        for hit in evidence.get("hits", []):
            candidates.append(_target(hit, "chunk", hit["chunk"]["source_spans"]))
            for kind in ("chunk", "context"):
                section = hit.get(kind)
                if section and section.get("citation_marker"):
                    markers[section["citation_marker"]] = _target(hit, kind, section["source_spans"])
        for parent in evidence.get("parents", []):
            candidates.append(_target(parent, "parent", parent["source_spans"]))
            if parent.get("citation_marker"):
                markers[parent["citation_marker"]] = _target(parent, "parent", parent["source_spans"])
        targets = {alias: CitationTarget.model_validate(value) for alias, value in result["citation_targets"].items()}
        if any(markers.get(f"[[ref:{alias}]]") != target for alias, target in targets.items()) or len(markers) != len(targets):
            raise ValueError("citation identity")
    except (KeyError, TypeError, ValueError):
        raise ChatRunError("rag_evidence_invalid", "原检索证据无法核验，请开启新任务") from None
    if config.mode == "selected" and any(target.knowledge_base_id not in config.knowledge_base_ids for target in candidates):
        raise ChatRunError("rag_scope_denied", "原检索证据超出受理范围")
    allowed = await allowed_citation_targets(db, user_id, candidates, lock=lock)
    if any(target.identity not in allowed for target in candidates):
        raise ChatRunError("rag_evidence_revoked", "原检索证据已失效，请开启新任务")
    return targets


async def verify_run_evidence(db, run, *, lock=False):
    from sqlalchemy import or_, select
    from app.core.exceptions import ChatRunError
    from app.harness.models.agent_run import AgentRun
    from app.harness.models.run_execution import RunExecution
    from app.rag.schemas.run_scope import RagScope

    aliases = {}
    children = select(AgentRun.id).where(
        AgentRun.parent_run_id == run.id, AgentRun.user_id == run.user_id,
        AgentRun.source_conversation_id == run.source_conversation_id, AgentRun.status == "completed",
    )
    rows = (await db.execute(select(RunExecution.result, AgentRun.rag_scope, RunExecution.operation)
        .join(AgentRun, AgentRun.id == RunExecution.run_id).where(
            or_(RunExecution.run_id == run.id, RunExecution.run_id.in_(children)),
            RunExecution.operation.in_(("search_knowledge_base", "list_knowledge_bases")), RunExecution.kind == "tool",
            RunExecution.status == "succeeded",
        ))).all()
    for result, evidence_scope, operation in rows:
        if evidence_scope is not None and run.rag_scope is not None:
            evidence_scope = RagScope.model_validate(evidence_scope).intersect(
                RagScope.model_validate(run.rag_scope)
            ).model_dump(mode="json")
        if operation == "list_knowledge_bases":
            from uuid import UUID
            from app.rag.models.knowledge_base import KnowledgeBase
            from app.rag.repositories.knowledge_base_repository import readable_by

            try:
                expected = {UUID(item["knowledge_base_id"]): (item["name"], item["description"])
                            for item in result["libraries"]}
            except (KeyError, ValueError, TypeError):
                raise ChatRunError("rag_evidence_invalid", "原知识库清单无法核验") from None
            if not expected:
                continue
            config = RagScope.model_validate(evidence_scope) if evidence_scope else RagScope(mode="off")
            if config.mode == "off" or (config.mode == "selected" and not set(expected) <= set(config.knowledge_base_ids)):
                raise ChatRunError("rag_evidence_revoked", "原知识库清单权限已失效")
            current = await db.execute(select(KnowledgeBase.id, KnowledgeBase.name, KnowledgeBase.description)
                .where(KnowledgeBase.id.in_(expected), *readable_by(run.user_id)))
            if expected != {key: (name, description) for key, name, description in current}:
                raise ChatRunError("rag_evidence_revoked", "原知识库清单已变更或失效")
            continue
        targets = await verify_search_result(db, run.user_id, evidence_scope, result, lock=lock)
        if set(targets).intersection(aliases):
            raise ChatRunError("rag_evidence_invalid", "本次检索引用标识重复")
        aliases.update(targets)
    return aliases


def validate_final_citations(blocks, aliases):
    from app.core.exceptions import ChatRunError

    text = blocks[0]["text"]
    targets = []
    for marker in _ANY_MARKER.findall(text):
        matched = _MARKER.fullmatch(marker)
        if matched is None or matched.group(1) not in aliases:
            raise ChatRunError("rag_citation_invalid", "模型回复含有无法核验的检索引用")
        target = aliases[matched.group(1)]
        if target not in targets:
            targets.append(target)
    if len(targets) > MAX_CITATIONS:
        raise ChatRunError("rag_citation_invalid", "模型回复引用数量超出上限")
    return attach_known_citations(blocks, targets) if targets else blocks
