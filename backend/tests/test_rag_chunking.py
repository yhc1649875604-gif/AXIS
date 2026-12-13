import json

import pytest
from test_rag_canonical import source_plan
from test_rag_parse_relations import element

from app.rag.chunking.strategy import ChunkConfig, Chunker, ReviewRequired
from app.rag.parsing.canonical import (
    CanonicalDocument,
    Element,
    Evidence,
    Relation,
    SourceSpan,
    location_index,
)
from app.rag.parsing.loader import LoaderRegistry, text_loaders
from app.rag.parsing.relations import resolve_relations


class Tokenizer:
    vocab_size = 1000
    all_special_ids = (0, 1, 2)
    pad_token_id = 1
    bos_token_id = 0
    eos_token_id = 2
    padding_side = truncation_side = "right"

    def __init__(self, metric):
        self.metric = metric
        self.backend_tokenizer = self

    def to_str(self):
        return json.dumps({"test_metric": self.metric})

    def __len__(self):
        return self.vocab_size

    def encode(self, text, *, add_special_tokens, truncation, verbose):
        size = len(text.split()) if self.metric == "word" else len(text)
        assert not truncation and not verbose
        return [31] * (size + 2 * add_special_tokens)


def policy(**options):
    return ChunkConfig(
        **(
            {
                "structural_limit": 768,
                "embedding_limit": 768,
                "pair_limit": 1280,
                "shard_count_limit": 4,
                "shard_token_limit": 8192,
            }
            | options
        ),
    )


def setup(
    tmp_path,
    chunker,
    items=None,
    source=b"Employee handbook policy.",
    native_relations=(),
):
    registry = LoaderRegistry(text_loaders(), config_version="chunk-test")
    file = tmp_path / "object"
    plan = source_plan(file, source, "text/plain", registry)
    document = registry.parse(file, plan)
    if items is not None:
        relations, warnings, blocked = resolve_relations(items, native_relations)
        assert not blocked
        document = CanonicalDocument.model_validate(
            document.model_dump()
            | dict(
                elements=items,
                element_relations=relations,
                warnings=warnings,
                element_index={item.element_id: i for i, item in enumerate(items)},
                location_index=location_index(items),
            )
        )
    return plan, document


def test_independent_table_keeps_separate_evidence_and_no_parent(tmp_path):
    chunker = Chunker(policy(), Tokenizer("word"), Tokenizer("word"))
    support = element("intro", 1, text="表 7：员工出差住宿报销标准，单位元/晚。")
    table = element("table", 2, title="表 7")
    plan, document = setup(tmp_path, chunker, (support, table))
    candidate = chunker.build_chunks(plan.scope, document)
    (row,) = [row for row in candidate if row.chunk_type == "table"]
    assert row.parent_content is None and row.parent_chunk_id is None
    assert row.source_object_id == "table"
    assert row.context_text == support.text
    assert "350" in row.chunk_content
    assert [span.element_id for span in row.source_spans.context] == ["intro"]
    assert [span.element_id for span in row.source_spans.chunk] == ["table"]
    assert row.source_spans.parent == ()
    assert chunker.build_chunks(plan.scope, document) == candidate


def test_independent_table_keeps_confirmed_condition_even_with_full_headers(tmp_path):
    chunker = Chunker(policy(), Tokenizer("word"), Tokenizer("word"))
    condition = element("condition", 1, text="只限非紧急的普通维修订单。")
    table = element("table", 2, title="维修审批规则，金额单位为元")
    edge = Relation(
        from_element_id="table",
        to_element_id="condition",
        kind="condition",
        status="confirmed",
        evidence=(
            Evidence(
                kind="explicit_source",
                ref="维修审批规则",
                source_spans=(*table.source_spans, *condition.source_spans),
            ),
        ),
    )
    plan, doc = setup(tmp_path, chunker, (condition, table), native_relations=(edge,))
    (hit,) = [
        row
        for row in chunker.build_chunks(plan.scope, doc)
        if row.chunk_type == "table"
    ]
    assert hit.context_text == condition.text and hit.parent_chunk_id is None
    assert hit.source_spans.context == condition.source_spans
    plan, doc = setup(
        tmp_path,
        chunker,
        (condition, table),
        native_relations=(edge.model_copy(update={"status": "candidate"}),),
    )
    (hit,) = [
        row
        for row in chunker.build_chunks(plan.scope, doc)
        if row.chunk_type == "table"
    ]
    assert hit.context_text is None


def test_one_bad_table_blocks_the_entire_batch(tmp_path):
    chunker = Chunker(policy(), Tokenizer("word"), Tokenizer("word"))
    plan, document = setup(
        tmp_path,
        chunker,
        (element("normal", 1, text="员工管理制度自今天起生效。"), element("table", 2)),
    )
    with pytest.raises(ReviewRequired, match="table_topic_or_unit_unverified"):
        chunker.build_chunks(plan.scope, document)


def test_same_batch_parent_is_full_and_independent_of_input_text(tmp_path):
    chunker = Chunker(policy(), Tokenizer("word"), Tokenizer("word"))
    elements = tuple(
        Element(
            element_id=f"p{i}",
            order=i + 1,
            type="paragraph",
            text=(f"paragraph{i} " * 305).rstrip(),
            section_path=("Employee handbook",),
            source_spans=(
                SourceSpan(element_id=f"p{i}", precision="element", page=i + 1),
            ),
        )
        for i in range(3)
    )
    plan, document = setup(tmp_path, chunker, elements)
    candidate = chunker.build_chunks(plan.scope, document)
    assert len(candidate) == 3
    parent_id = candidate[0].parent_chunk_id
    assert parent_id is not None
    for row in candidate:
        assert row.parent_chunk_id == parent_id
        assert all(f"paragraph{i}" in row.parent_content for i in range(3))
        assert [span.page for span in row.source_spans.parent] == [1, 2, 3]
        assert row.token_count == 307
        assert row.context_text is None


def test_cross_model_limit_without_truncation(tmp_path):
    chunker = Chunker(policy(pair_limit=546), Tokenizer("word"), Tokenizer("char"))
    plan, document = setup(tmp_path, chunker, source=b"x" * 30)
    assert len(chunker.build_chunks(plan.scope, document)) == 1
    plan, document = setup(tmp_path, chunker, source=b"x" * 31)
    with pytest.raises(ReviewRequired, match="reranker_pair_exceeds_budget"):
        chunker.build_chunks(plan.scope, document)


def test_real_tokenizers_exact_pair_boundary_and_complete_tail(tmp_path):
    import os
    from pathlib import Path

    root = os.environ.get("RAG_R08_MODEL_ROOT")
    if not root:
        pytest.skip("显式提供批准的本地 Tokenizer 目录后运行")
    from app.rag.runtime.identity import local_tokenizer
    from app.rag.runtime.text import count_tokens

    root = Path(root)
    embedding = local_tokenizer(root / "bge-m3")
    reranker = local_tokenizer(root / "bge-reranker-v2-m3")
    chunker = Chunker(policy(), embedding, reranker)
    tail = "中文尾部唯一"
    by_size = {}
    for count in range(700, 770):
        text = f'def quote():\n    return "{" test" * count} {tail}"\n'
        length = chunker.rerank_budget.text_token_count(reranker, text)
        by_size[length] = text
    for length in (764, 765):
        text = by_size[length]
        item = Element(
            element_id="code",
            type="code",
            order=1,
            text=text,
            source_spans=(
                SourceSpan(
                    element_id="code", precision="element", line_start=1, line_end=2
                ),
            ),
        )
        plan, document = setup(tmp_path, chunker, (item,), text.encode())
        assert count_tokens(embedding, text) <= 768
        if length == 764:
            (row,) = chunker.build_chunks(plan.scope, document)
            assert row.chunk_content == text and tail in row.chunk_content
            assert row.token_count == count_tokens(embedding, text)
        else:
            with pytest.raises(ReviewRequired):
                chunker.build_chunks(plan.scope, document)


def test_safe_python_declaration_split_preserves_every_original_byte(tmp_path):
    chunker = Chunker(policy(structural_limit=40), Tokenizer("word"), Tokenizer("word"))
    one = 'def first():\n    return "' + " first" * 23 + '"\n\n'
    two = 'def second():\n    return "' + " second" * 23 + '"\n'
    text = one + two
    item = Element(
        element_id="code",
        type="code",
        order=1,
        text=text,
        source_spans=(
            SourceSpan(
                element_id="code", precision="element", line_start=1, line_end=5
            ),
        ),
    )
    plan, document = setup(tmp_path, chunker, (item,), text.encode())
    candidate = chunker.build_chunks(plan.scope, document)
    assert [row.chunk_content for row in candidate] == [one, two]
    assert all(
        row.source_object_id == "code" and row.parent_chunk_id is None
        for row in candidate
    )
