import asyncio
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_rag_business_tables import pg16 as pg16
from test_rag_business_tables import target_db as target_db
from test_rag_pipeline import admit
from test_rag_pipeline import import_db as import_db

from app.rag.runtime.identity import RagDataError, RagUnavailable, digest
from app.rag.services.recall import (
    PublishedDocument,
    PublishedScope,
    RecallAccessDenied,
    RecallRangeTooLarge,
    RecallService,
    _parse_hits,
    authorized_scope,
)


def test_recall_uses_exact_pairs_and_rejects_conflicting_hits():
    kb = uuid4()
    first = PublishedDocument(uuid4(), uuid4(), "first")
    another = PublishedDocument(uuid4(), uuid4(), "another")
    scope = PublishedScope(kb, (first, another))
    expression = scope.expression(4096)
    assert expression.startswith("document_version_id in [")
    assert str(first.document_version_id) in expression
    assert str(another.document_version_id) in expression
    assert str(first.document_id) not in expression
    with pytest.raises(RecallRangeTooLarge):
        scope.expression(30)

    def hit(doc, version, *, text="合法正文"):
        identity = digest([str(kb), str(doc), str(version), "a" * 64])
        return {
            "id": identity,
            "distance": 0.8,
            "entity": {
                "id": identity,
                "chunk_id": "a" * 64,
                "knowledge_base_id": str(kb),
                "document_id": str(doc),
                "document_version_id": str(version),
                "chunk_type": "text",
                "chunk_content": text,
                "source_spans": {
                    "chunk": [{"element_id": "e1", "precision": "element", "page": 1}]
                },
            },
        }

    safe = hit(first.document_id, first.document_version_id)
    assert len(_parse_hits([[safe, safe]], scope)) == 1
    with pytest.raises(RagDataError, match="精确授权"):
        _parse_hits(
            [[hit(first.document_id, another.document_version_id)]],
            scope,
        )
    with pytest.raises(RagDataError, match="冲突"):
        _parse_hits(
            [
                [
                    safe,
                    hit(first.document_id, first.document_version_id, text="异样正文"),
                ]
            ],
            scope,
        )


@pytest.mark.asyncio
async def test_current_acl_and_published_scope_with_real_postgres(import_db):  # noqa: F811
    conn, engine, owner, shared, asset, kb, foreign_kb = import_db
    try:
        first = await admit(engine, owner, asset, kb)
        other = await admit(engine, owner, asset, foreign_kb)
        sessions = async_sessionmaker(engine)
        assert not (
            await authorized_scope(sessions, owner, kb, first.document_id, max_pairs=1)
        ).documents
        with pytest.raises(RecallAccessDenied):
            await authorized_scope(sessions, owner, kb, other.document_id, max_pairs=1)
        conn.execute(
            "UPDATE agent.knowledge_base_documents SET status='ready',progress=100 WHERE document_id=%s",
            (first.document_id,),
        )
        with pytest.raises(RecallAccessDenied):
            await authorized_scope(sessions, shared, kb, max_pairs=1)
        allowed = await authorized_scope(sessions, owner, kb, max_pairs=1)
        assert allowed.pairs == {(first.document_id, first.document_version_id)}
        second = await admit(engine, owner, asset, kb, name="second published fixture")
        conn.execute(
            "UPDATE agent.knowledge_base_documents SET status='ready',progress=100 WHERE document_id=%s",
            (second.document_id,),
        )
        with pytest.raises(RecallRangeTooLarge):
            await authorized_scope(sessions, owner, kb, max_pairs=1)
        gone = (second.document_version_id, second.document_id)
        conn.execute(
            "UPDATE agent.knowledge_base_documents SET document_version_id=gen_random_uuid() WHERE document_id=%s",
            (gone[1],),
        )
        for index in range(32):
            await admit(engine, owner, asset, kb, name=f"bulk-{index}")
        conn.execute(
            "UPDATE agent.knowledge_base_documents SET status='ready',progress=100 "
            "WHERE knowledge_base_id=%s AND name LIKE 'bulk-%%'",
            (kb,),
        )
        conn.execute(
            "UPDATE agent.knowledge_base_documents SET status='ready',progress=100 WHERE document_id=%s",
            (other.document_id,),
        )
        conn.execute(
            "UPDATE agent.knowledge_bases SET status='disabled' WHERE id=%s",
            (foreign_kb,),
        )
        wide = await authorized_scope(sessions, owner, None, max_pairs=104)
        assert len(wide.documents) == 34
        assert str(other.document_version_id) not in wide.expression(4096)
        assert len(wide.expression(4096)) < 4096
        visible = await authorized_scope(
            sessions, owner, kb, second.document_id, max_pairs=1
        )
        assert (gone[1], gone[0]) not in visible.pairs
        conn.execute(
            "UPDATE agent.knowledge_bases SET status='disabled' WHERE id=%s", (kb,)
        )
        with pytest.raises(RecallAccessDenied):
            await authorized_scope(sessions, owner, kb, max_pairs=10)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_empty_sparse_never_runs_dense_only_and_rpc_failure_surfaces(import_db):  # noqa: F811
    conn, engine, owner, _, asset, kb, _ = import_db

    class Tokenizer:
        cls_token_id, eos_token_id, pad_token_id, unk_token_id = 0, 2, 1, 3

        def encode(self, _text, **_options):
            return [0, 31, 2]

    class Backend:
        def __init__(self):
            self.dense_calls = 0

        async def hybrid_search(self, *, reqs, ranker, **kwargs):
            assert [(r.anns_field, r.limit) for r in reqs] == [
                ("dense_vector", 50),
                ("sparse_vector", 50),
            ]
            assert reqs[0].param == {"metric_type": "IP", "params": {"nprobe": 16}}
            assert reqs[1].param == {
                "metric_type": "IP",
                "params": {"drop_ratio_search": 0.0},
            }
            assert (
                reqs[0].expr == reqs[1].expr
                and str(new.document_version_id) in reqs[0].expr
            )
            assert ranker.dict() == {
                "strategy": "weighted",
                "params": {"weights": [0.7, 0.3], "norm_score": True},
            }
            assert kwargs["limit"] == 20 and kwargs["consistency_level"] == "Strong"
            raise TimeoutError("synthetic RPC failure")

        async def search(self, **_args):
            self.dense_calls += 1
            return [[]]

    backend = Backend()
    sparse = {31: 0.5}

    async def embed(_text, _deadline):
        return ((1.0,) + (0.0,) * 1023, sparse)

    def recall():
        return RecallService(
            async_sessionmaker(engine),
            backend,
            query_encoder=embed,
            tokenizer=Tokenizer(),
            query_limit=512,
            max_filter_bytes=8192,
        )

    def deadline():
        return asyncio.get_running_loop().time() + 5

    try:
        new = await admit(engine, owner, asset, kb)
        conn.execute(
            "UPDATE agent.knowledge_base_documents SET status='ready',progress=100 WHERE document_id=%s",
            (new.document_id,),
        )
        with pytest.raises(TimeoutError):
            await recall().recall(owner, kb, "问候", deadline=deadline())
        assert backend.dense_calls == 0
        sparse = {31: -1.0}
        with pytest.raises(RagDataError):
            await recall().recall(owner, kb, "问候", deadline=deadline())
        assert backend.dense_calls == 0
        sparse = {}
        with pytest.raises(RagUnavailable):
            await recall().recall(owner, kb, "问候", deadline=deadline())
        assert backend.dense_calls == 0
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_selected_scope_and_outbound_evidence_recheck(import_db):
    from app.core.exceptions import ChatRunError
    from app.rag.schemas.run_scope import RagScope
    from app.rag.services.rag_outbound_citations import annotate_projection, validate_final_citations, verify_search_result
    from app.rag.services.rag_citation_service import stored_citations
    from app.rag.runtime.identity import canonical_json
    from app.rag.services.retrieval import EvidenceBudget

    conn, engine, owner, shared, asset, kb, foreign_kb = import_db
    sessions = async_sessionmaker(engine)
    try:
        first = await admit(engine, owner, asset, kb)
        second = await admit(engine, owner, asset, foreign_kb)
        conn.execute("UPDATE agent.knowledge_base_documents SET status='ready',progress=100")
        selected = await authorized_scope(sessions, owner, None, max_pairs=4, knowledge_base_ids=(kb,))
        assert selected.pairs == {(first.document_id, first.document_version_id)}
        both = await authorized_scope(sessions, owner, None, max_pairs=4, knowledge_base_ids=(kb, foreign_kb))
        assert both.pairs == {(first.document_id, first.document_version_id), (second.document_id, second.document_version_id)}
        with pytest.raises(RecallAccessDenied):
            await authorized_scope(sessions, owner, foreign_kb, max_pairs=4, knowledge_base_ids=(kb,))

        def evidence(library, doc):
            import json
            raw = {'evidence': {'status': 'ok', 'hits': [dict(knowledge_base_id=str(library),
                document_id=str(doc.document_id), document_version_id=str(doc.document_version_id),
                chunk={'source_spans': [{'page': 1}], 'text': '资料'}, context=None)], 'parents': []}}
            projected, aliases = annotate_projection(canonical_json(raw).decode(), EvidenceBudget(2000, 10000, len), json.loads)
            return {**json.loads(projected), 'citation_targets': {k: v.model_dump(mode='json') for k, v in aliases.items()}}

        one, two = evidence(kb, first), evidence(foreign_kb, second)
        mode = RagScope(mode='selected', knowledge_base_ids=(kb, foreign_kb)).model_dump(mode='json')
        async with sessions.begin() as db:
            aliases = await verify_search_result(db, owner, mode, one)
            other_aliases = await verify_search_result(db, owner, mode, two)
            assert aliases.keys().isdisjoint(other_aliases)
            aliases.update(other_aliases)
            markers = ' '.join(f'[[ref:{key}]]' for key in aliases)
            blocks = validate_final_citations([{'type': 'text', 'text': markers}], aliases)
            assert {item.identity for item in stored_citations(blocks)} == both.identities
            with pytest.raises(ChatRunError) as exc:
                validate_final_citations([{'type': 'text', 'text': '[[ref:' + uuid4().hex + ']]'}], aliases)
            assert exc.value.code == 'rag_citation_invalid'
        conn.execute("UPDATE agent.knowledge_bases SET status='disabled' WHERE id=%s", (foreign_kb,))
        async with sessions.begin() as db:
            with pytest.raises(ChatRunError) as exc:
                await verify_search_result(db, owner, mode, two)
            assert exc.value.code == 'rag_evidence_revoked'
            assert await verify_search_result(db, owner, mode, one)
        async with sessions.begin() as db:
            with pytest.raises(ChatRunError) as exc:
                await verify_search_result(db, shared, mode, one)
            assert exc.value.code == 'rag_evidence_revoked'
    finally:
        await engine.dispose()
