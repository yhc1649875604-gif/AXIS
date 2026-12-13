import asyncio
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_rag_business_tables import pg16 as pg16
from test_rag_business_tables import target_db as target_db
from test_rag_chunking import Tokenizer
from test_rag_pipeline import admit
from test_rag_pipeline import import_db as import_db

from app.rag.runtime.identity import RagDataError, digest
from app.rag.services.recall import (
    PublishedDocument,
    PublishedScope,
    RecallCandidate,
    RecallResult,
    ScoredCandidate,
)
from app.rag.runtime.rerank import PairLogit
from app.rag.services.retrieval import EvidenceBudget, RetrievalService
from app.rag.runtime.text import RerankBudget


def candidate(kb, doc, index, *, parent=None, context=False):
    chunk = f"{index:064x}"
    args = [str(kb), str(doc.document_id), str(doc.document_version_id)]
    detail = {"element_id": f"e{index}", "precision": "element", "page": 1}
    return ScoredCandidate(
        RecallCandidate(
            id=digest([*args, chunk]),
            chunk_id=chunk,
            knowledge_base_id=kb,
            document_id=doc.document_id,
            document_version_id=doc.document_version_id,
            chunk_content=f"合成证据正文 {index}",
            chunk_type="text",
            context_text="合成解释与适用单位" if context else None,
            parent_chunk_id=parent,
            source_spans={
                "chunk": [detail],
                "context": [detail | {"element_id": "condition"}] if context else [],
                "parent": [detail | {"element_id": "section"}] if parent else [],
            },
        ),
        fusion_score=0.2,
    )


@pytest.mark.parametrize("scenario", ["all", "budget", "revoked", "missing_parent"])
@pytest.mark.asyncio
async def test_complete_evidence_budget_and_final_acl(import_db, scenario):
    conn, engine, owner, _, asset, kb, _ = import_db
    try:
        first = await admit(engine, owner, asset, kb)
        second = await admit(engine, owner, asset, kb, name="次选文档")
        conn.execute(
            "UPDATE agent.knowledge_base_documents SET status='ready',progress=100 WHERE knowledge_base_id=%s",
            (kb,),
        )
        parent = "a" * 64
        hits = [
            candidate(kb, first, 1, parent=parent, context=True),
            candidate(kb, first, 2, parent=parent),
            candidate(kb, second, 3, context=True),
            candidate(kb, second, 4),
        ]
        before = PublishedScope(
            kb,
            tuple(
                PublishedDocument(
                    doc.document_id,
                    doc.document_version_id,
                    doc.name,
                )
                for doc in (first, second)
            ),
        )

        class Recall:
            async def recall(self, *_args, **_kwargs):
                return RecallResult(before, "hybrid", tuple(hits))

        class ParentStore:
            async def query(self, **args):
                assert args["consistency_level"] == "Strong"
                found = next(
                    hit.record for hit in hits if hit.record.id in args["filter"]
                )
                if scenario == "revoked":
                    conn.execute(
                        "UPDATE agent.knowledge_base_documents SET status='deleting',progress=99 WHERE document_id=%s",
                        (found.document_id,),
                    )
                    return []
                if scenario == "missing_parent":
                    return []
                expanded = (
                    "父块完整原文" if scenario != "budget" else "父块完整原文" * 800
                )
                fields = found.model_dump(mode="json")
                return [
                    {
                        key: fields[key]
                        for key in args["output_fields"]
                        if key != "parent_content"
                    }
                    | {"parent_content": expanded}
                ]

        async def score(pairs, _deadline):
            assert len(pairs) == 4
            assert pairs[0].text.startswith("合成解释与适用单位\n\n合成证据正文")
            return tuple(
                PairLogit(row.id, row.input_sha256, 10 - i)
                for i, row in enumerate(pairs)
            )

        service = RetrievalService(
            async_sessionmaker(engine),
            ParentStore(),
            Recall(),
            rerank_tokenizer=Tokenizer("word"),
            rerank_budget=RerankBudget(1280),
            scorer=score,
            threshold=0.5,
        )
        budget = EvidenceBudget(6000, 8192, lambda payload: len(payload.split()))
        kwargs = {"deadline": asyncio.get_running_loop().time() + 8, "budget": budget}
        if scenario == "missing_parent":
            with pytest.raises(RagDataError, match="缺少父快照"):
                await service.search(owner, kb, "问题", **kwargs)
        else:
            result = await service.search(owner, kb, "问题", **kwargs)
            assert budget.fits(result)
            if scenario == "all":
                assert len(result.parents) == 1 and len(result.hits) == 4
                assert result.hits[0].parent_ref == result.hits[1].parent_ref
                assert (
                    result.hits[0].context is not None
                    and result.hits[2].context is not None
                )
                assert result.hits[3].parent_status == "not_applicable"
            elif scenario == "budget":
                assert len(result.hits) == 4 and not result.parents
                assert (
                    result.hits[0].parent_status == "omitted_budget"
                    and result.budget_limited
                )
            else:
                assert all(hit.document_id == second.document_id for hit in result.hits)
                assert len(result.hits) == 2 and not result.parents
    finally:
        await engine.dispose()


def test_search_route_requires_server_binding_and_disallows_scope_override():
    from types import SimpleNamespace

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.rag.routers.knowledge_base_controller import (
        get_current_user,
        require_knowledge_bases,
    )
    from app.rag.routers.rag_search_controller import router
    from app.rag.services.retrieval import RetrievalResult, SearchBinding

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[require_knowledge_bases] = lambda: None
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=17)
    ids = uuid4(), uuid4()

    class Bound:
        approved = True

        async def search(self, user, kb, query, *, document_id, deadline, budget):
            assert user == 17 and (kb, document_id) == ids
            assert (
                query == "  原始问题  " and deadline > asyncio.get_running_loop().time()
            )
            assert budget.token_limit == 6000
            return RetrievalResult(status="no_evidence")

    with TestClient(app) as client:
        url = f"/knowledge-bases/{ids[0]}/search"
        assert client.post(url, json={"query": "test"}).status_code == 503
        app.state.rag_search = SearchBinding(
            Bound(), EvidenceBudget(6000, 4096, len), 20
        )
        response = client.post(
            url, json={"query": "  原始问题  ", "document_id": str(ids[1])}
        )
        assert (
            response.status_code == 200 and response.json()["status"] == "no_evidence"
        )
        assert client.post(url, json={"query": "test", "user_id": 1}).status_code == 422
