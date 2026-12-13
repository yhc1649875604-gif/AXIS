from types import SimpleNamespace
from uuid import uuid4

from app.rag.schemas.citation import CITATION_BLOCK_TYPE
from app.conversation.services.chat_memory_service import business_text
from app.rag.services.rag_citation_service import (
    project_citations,
    public_content_blocks,
    stored_citations,
)


def sample():
    return {
        "citation_id": str(uuid4()),
        "ordinal": 1,
        "knowledge_base_id": str(uuid4()),
        "document_id": str(uuid4()),
        "document_version_id": str(uuid4()),
        "source_kind": "chunk",
        "locators": [{"page": 3}],
    }


def test_grounded_answer_text_enters_history_and_memory_without_citation_metadata():
    persisted = [
        {"type": "text", "text": "旧答复", "internal": "忽略"},
        {"type": CITATION_BLOCK_TYPE, "items": [sample()]},
        {"type": "tool_result", "text": "内部原文"},
    ]
    assert public_content_blocks(persisted) == [{"type": "text", "text": "旧答复"}]
    assert (
        business_text(SimpleNamespace(role="assistant", content_blocks=persisted[:2]))
        == "旧答复"
    )
    assert stored_citations(persisted[:2])[0].locators[0].page == 3


def test_revoked_and_wrong_version_are_not_projected():
    blocks = [{"type": CITATION_BLOCK_TYPE, "items": [sample()]}]
    parsed = stored_citations(blocks)
    kb, doc, ver = parsed[0].identity
    assert not project_citations(parsed, {(kb, doc, uuid4()): "新版"})
    assert not project_citations(parsed, {})
    assert (
        project_citations(parsed, {(kb, doc, ver): "当前可见"})[0].document_name
        == "当前可见"
    )
    assert not stored_citations(
        [{"type": CITATION_BLOCK_TYPE, "items": [sample() | {"oss_key": "private"}]}]
    )


def test_marker_budget_can_omit_aliases_without_removing_evidence():
    from types import SimpleNamespace

    from app.rag.runtime.identity import canonical_json
    from app.rag.services.rag_outbound_citations import annotate_projection

    hit = {
        key: value
        for key, value in sample().items()
        if key in {"knowledge_base_id", "document_id", "document_version_id"}
    }
    body = {
        "evidence": {
            "status": "ok",
            "hits": [
                hit
                | {
                    "chunk": {
                        "text": "only exact source",
                        "source_spans": [{"page": 7}],
                    },
                    "context": None,
                },
            ],
            "parents": [],
        }
    }
    content = canonical_json(body).decode()

    def wire(value):
        return {"content": value}

    small = SimpleNamespace(
        byte_limit=len(canonical_json(wire(content))),
        token_limit=2000,
        count_tokens=len,
    )
    assert annotate_projection(content, small, wire) == (content, {})
    full = SimpleNamespace(byte_limit=2000, token_limit=2000, count_tokens=len)
    updated, markers = annotate_projection(content, full, wire)
    assert "only exact source" in updated
    assert len(markers) == 1 and next(iter(markers.values())).locators[0].page == 7
