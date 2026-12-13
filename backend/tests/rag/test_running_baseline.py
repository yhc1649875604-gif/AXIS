import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from app.rag.runtime import environment as runtime
from app.rag.runtime import text
from app.core.rag_settings import COLLECTION_NAME, ManifestPin, RagSettings
from app.rag.runtime.identity import (
    CollectionIdentity,
    EmbeddingManifest,
    ModelEvidence,
    RagUnavailable,
    RerankerManifest,
    canonical_json,
    digest,
    load_manifest,
    model_snapshot,
)
from app.rag.runtime.model_inputs import encode_bge, forward_pairs


def test_milvus_https_private_ca_uses_dedicated_connection(tmp_path, monkeypatch):
    ca = tmp_path / "milvus-ca.pem"
    ca.write_bytes(b"test PEM")
    sdk_client = Mock()
    monkeypatch.setattr("pymilvus.AsyncMilvusClient", sdk_client)
    config = RagSettings(
        milvus_uri="https://milvus.r16.internal:19530",
        milvus_database="rag_r16",
        milvus_tls_ca_file=ca,
    )

    runtime.new_milvus_client(config)

    sdk_client.assert_called_once_with(
        uri="https://milvus.r16.internal:19530",
        db_name="rag_r16",
        token="",
        timeout=5,
        server_pem_path=str(ca),
        dedicated=True,
    )


@pytest.mark.parametrize(
    ("uri", "ca", "reason"),
    [
        ("http://127.0.0.1:19530", "ca.pem", "milvus_tls_requires_https"),
        ("https://127.0.0.1:19530", "ca.pem", "milvus_tls_ca_unavailable"),
    ],
)
def test_milvus_private_ca_fails_closed(uri, ca, reason, monkeypatch):
    sdk_client = Mock()
    monkeypatch.setattr("pymilvus.AsyncMilvusClient", sdk_client)
    config = RagSettings(milvus_uri=uri, milvus_tls_ca_file=ca)

    with pytest.raises(RagUnavailable, match=reason):
        runtime.new_milvus_client(config)

    sdk_client.assert_not_called()


class TestTokenizer:
    __test__ = False
    bos_token_id = 0
    eos_token_id = 2
    pad_token_id = 1

    def encode(self, text, *, add_special_tokens, truncation, verbose):
        assert truncation is False
        encoded = list(text.encode("utf-8"))
        return [0, *encoded, 2] if add_special_tokens else encoded


def test_shared_text_preserves_origin_bytes():
    chunk = "  台账\r\n\tP3|800 "
    context = "单位：元／晚\n说明"
    expected = "单位：元／晚\n说明\n\n  台账\r\n\tP3|800 ".encode()
    assert text.make_embedding_text(chunk, None) == chunk
    assert text.make_embedding_text(chunk, context).encode() == expected
    assert text.count_tokens(TestTokenizer(), expected.decode()) == len(expected) + 2
    with pytest.raises(ValueError, match="归一化"):
        text.make_embedding_text(chunk, "\t \n")
    with pytest.raises(ValueError, match="正文"):
        text.make_embedding_text(" ", None)


def test_separate_query_and_body_budgets_prevent_reranker_forward():
    tokenizer = TestTokenizer()
    budget = text.RerankBudget(pair_limit=12, query_limit=4)
    assert budget.text_limit == 4
    pair = budget.pair_ids(tokenizer, " a\n ", "元 ")
    assert pair == [0, 32, 97, 10, 32, 2, 2, *"元 ".encode(), 2]
    model = Mock()
    for query, body in (("12345", "a"), ("q", "12345"), (" ", "a")):
        with pytest.raises(ValueError):
            forward_pairs(model, tokenizer, [(query, body)], budget, list)
    model.assert_not_called()
    forward_pairs(model, tokenizer, [(" a\n ", "元 "), ("q", "x")], budget, list)
    assert model.call_args.kwargs["input_ids"][0] == pair
    assert model.call_args.kwargs["attention_mask"][1] == [1] * 6 + [0] * 6


def test_embedding_routes_and_does_not_forward_over_limit():
    model = SimpleNamespace(
        tokenizer=TestTokenizer(), encode_corpus=Mock(), encode_queries=Mock()
    )
    with pytest.raises(ValueError, match="超限"):
        encode_bge(model, ["中文"], 7)
    model.encode_corpus.assert_not_called()
    encode_bge(model, ["中文"], 8)
    assert model.encode_corpus.call_args.kwargs["max_length"] == 8
    encode_bge(model, [" raw "], 7, query=True)
    assert model.encode_queries.call_args.args == ([" raw "],)


def evidence(**changes):
    return ModelEvidence(
        model_files={"pytorch_model.bin": digest("weights")},
        tokenizer={"backend_sha256": digest("tokenizer"), "special_ids": [0, 2]},
        device="cpu",
        precision="float32",
    ).model_copy(update=changes)


def test_snapshot_reads_weight_contents_and_rejects_missing_tokenizer(tmp_path):
    for name in (
        "config.json",
        "tokenizer.json",
        "tokenizer_config.json",
        "sparse_linear.pt",
        "colbert_linear.pt",
        "pytorch_model.bin",
    ):
        (tmp_path / name).write_bytes(b"snapshot")
    before = model_snapshot(tmp_path, "embedding")
    (tmp_path / "pytorch_model.bin").write_bytes(b"new model")
    after = model_snapshot(tmp_path, "embedding")
    assert before["pytorch_model.bin"] != after["pytorch_model.bin"]
    (tmp_path / "tokenizer.json").unlink()
    with pytest.raises(RagUnavailable, match="files_missing"):
        model_snapshot(tmp_path, "embedding")


def write_pin(root, name, value):
    data = value.model_dump(mode="json")
    (root / name).write_bytes(canonical_json(data) + b"\n")
    return ManifestPin(path=name, sha256=digest(data))


def make_config(root):
    uri = "http://127.0.0.1:19530"
    collection = CollectionIdentity(
        endpoint_sha256=digest(uri),
        database="rag_test",
        collection_id=100,
        created_timestamp=25,
    )
    embedding = EmbeddingManifest(
        version=1,
        model="BAAI/bge-m3",
        evidence=evidence(),
        collection=collection,
        document_limit=768,
        query_limit=512,
        text_template=text.TEXT_TEMPLATE,
        query_template=text.QUERY_TEMPLATE,
        vector_contract="cls-dense1024-float32-l2-sparse-positive-raw-v1",
    )
    reranker = RerankerManifest(
        version=1,
        model="BAAI/bge-reranker-v2-m3",
        evidence=evidence(),
        verified_pair_limit=1280,
        resource_pair_limit=1024,
        query_limit=512,
        special_tokens=4,
        text_template=text.TEXT_TEMPLATE,
        pair_template=text.PAIR_TEMPLATE,
        scoring="raw-logit-sigmoid-once-v1",
    )
    return RagSettings(
        mode="development",
        milvus_database=collection.database,
        milvus_uri=uri,
        embedding_manifest=write_pin(root, "embedding", embedding),
        reranker_manifest=write_pin(root, "reranker", reranker),
    )


def mock_client():
    from pymilvus import DataType

    indexes = {
        field: {"field_name": field, "index_type": kind, "metric_type": metric}
        for field, (kind, metric) in runtime.INDEXES.items()
    }
    indexes["dense_vector"]["nlist"] = "128"
    return SimpleNamespace(
        has_collection=AsyncMock(return_value=True),
        describe_collection=AsyncMock(
            return_value={
                "collection_name": COLLECTION_NAME,
                "collection_id": 100,
                "created_timestamp": 25,
                "auto_id": False,
                "enable_dynamic_field": False,
                "fields": [
                    {
                        "name": name,
                        "type": DataType[kind],
                        "params": dict([capacity]) if capacity else {},
                        "nullable": nullable,
                        "is_primary": name == "id",
                    }
                    for name, kind, capacity, nullable in runtime.FIELDS
                ],
            }
        ),
        list_indexes=AsyncMock(return_value=list(indexes)),
        describe_index=AsyncMock(side_effect=lambda _c, name, **_kwargs: indexes[name]),
        get_server_version=AsyncMock(return_value="2.6.0"),
        close=AsyncMock(),
    )


@pytest.mark.parametrize(
    ("scenario", "status"),
    [
        ("ok", "metadata_verified"),
        ("wrong_collection", "milvus_collection_identity_mismatch"),
        ("wrong_endpoint", "milvus_target_mismatch"),
        ("wrong_indexes", "milvus_indexes_mismatch"),
        ("no_collection", "milvus_collection_missing"),
        ("missing_sdk", "milvus_sdk_missing"),
        ("network_down", "milvus_probe_failed"),
    ],
)
def test_rag_startup_fails_closed_without_leaking_credentials(
    scenario, status, tmp_path, monkeypatch, caplog
):
    config = make_config(tmp_path)
    client = mock_client()
    factory = Mock(return_value=client)
    monkeypatch.setattr(runtime, "new_milvus_client", factory)
    if scenario == "wrong_collection":
        client.describe_collection.return_value["collection_id"] = 101
    if scenario == "wrong_endpoint":
        config = config.model_copy(update={"milvus_uri": "http://wrong:19530"})
    if scenario == "wrong_indexes":
        client.list_indexes.return_value.pop()
    if scenario == "no_collection":
        client.has_collection.return_value = False
    if scenario == "missing_sdk":
        factory.side_effect = ModuleNotFoundError("pymilvus")
    if scenario == "network_down":
        client.has_collection.side_effect = OSError("should-not-log-private-token")

    async def run():
        async with runtime.open_rag_runtime(config, tmp_path) as state:
            assert state.status == status
            if scenario == "ok":
                assert state.reranker.budget().text_limit == 508
                assert state.milvus is client
                client.close.assert_not_awaited()
            else:
                assert state.milvus is None

    asyncio.run(run())
    assert "should-not-log-private-token" not in caplog.text
    if scenario in ("wrong_endpoint", "missing_sdk"):
        client.close.assert_not_awaited()
    else:
        client.close.assert_awaited_once()


def test_disabled_never_connects_and_modified_manifest_never_loads(
    tmp_path, monkeypatch
):
    factory = Mock()
    monkeypatch.setattr(runtime, "new_milvus_client", factory)

    async def run():
        async with runtime.open_rag_runtime(RagSettings(mode="disabled"), tmp_path) as state:
            assert state.status == "disabled"
            assert state.milvus is None

    asyncio.run(run())
    factory.assert_not_called()
    config = make_config(tmp_path)
    assert (
        load_manifest(config.embedding_manifest, EmbeddingManifest, tmp_path).version
        == 1
    )
    path = tmp_path / config.embedding_manifest.path
    path.write_bytes(path.read_bytes().replace(b"768", b"769"))
    with pytest.raises(RagUnavailable, match="manifest_digest"):
        load_manifest(config.embedding_manifest, EmbeddingManifest, tmp_path)
