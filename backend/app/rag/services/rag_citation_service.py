from sqlalchemy import select, tuple_

from app.rag.models.knowledge_base import KnowledgeBase
from app.rag.models.knowledge_base_document import KnowledgeBaseDocument
from app.rag.repositories.knowledge_base_repository import readable_by
from app.rag.schemas.citation import (
    CITATION_BLOCK_TYPE,
    MAX_CITATIONS,
    RagCitation,
    StoredCitation,
)


def public_content_blocks(blocks):
    public = []
    for block in blocks:
        if not isinstance(block, dict):
            continue
        kind = block.get("type")
        if kind == "text" and isinstance(block.get("text"), str):
            public.append({"type": kind, "text": block["text"]})
        elif kind in ("file", "image", "audio", "video") and isinstance(
            block.get("asset_id"), str
        ):
            public.append({"type": kind, "asset_id": block["asset_id"]})
    return public


def stored_citations(blocks):
    envelopes = [
        block
        for block in blocks
        if isinstance(block, dict) and block.get("type") == CITATION_BLOCK_TYPE
    ]
    if len(envelopes) != 1 or set(envelopes[0]) != {"type", "items"}:
        return ()
    items = envelopes[0]["items"]
    if not isinstance(items, list) or not 1 <= len(items) <= MAX_CITATIONS:
        return ()
    try:
        parsed = tuple(StoredCitation.model_validate(item) for item in items)
    except ValueError:
        return ()
    if len({item.citation_id for item in parsed}) != len(parsed) or tuple(
        item.ordinal for item in parsed
    ) != tuple(range(1, len(parsed) + 1)):
        return ()
    return parsed


async def allowed_citation_targets(db, actor, citations, *, lock=False):
    identities = {item.identity for item in citations}
    if not identities:
        return {}
    doc = KnowledgeBaseDocument
    if lock:
        await db.execute(select(KnowledgeBase.id).where(
            KnowledgeBase.id.in_({item[0] for item in identities}), *readable_by(actor)
        ).order_by(KnowledgeBase.id).with_for_update(read=True))
    query = (
        select(doc.knowledge_base_id, doc.document_id, doc.document_version_id, doc.name)
        .join(KnowledgeBase, KnowledgeBase.id == doc.knowledge_base_id)
        .where(doc.status == "ready", doc.progress == 100,
            tuple_(doc.knowledge_base_id, doc.document_id, doc.document_version_id).in_(identities),
            *readable_by(actor))
    )
    if lock:
        query = query.order_by(doc.document_id).with_for_update(read=True, of=doc)
    rows = await db.execute(query)
    return {(kb, doc_id, version): name for kb, doc_id, version, name in rows}


def project_citations(citations, authorized):
    return [
        RagCitation(**item.model_dump(), document_name=authorized[item.identity])
        for item in citations
        if item.identity in authorized
    ]
