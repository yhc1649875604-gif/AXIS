import json
from hashlib import sha256

import httpx
import pytest

from app.core.rag_settings import RemoteModelEndpoint
from app.rag.clients.remote_models import RemoteBgeEncoder, RemoteReranker
from app.rag.runtime.embedding import EmbeddingItem, EmptyDocumentSparse
from app.rag.runtime.identity import RagDataError, RagUnavailable
from app.rag.runtime.rerank import PairInput, sigmoid_once
from app.rag.runtime.text import RerankBudget


class Tokenizer:
    cls_token_id = bos_token_id = 0
    eos_token_id = 2
    pad_token_id = 1
    unk_token_id = 3

    def get_vocab(self):
        return {str(x): x for x in range(12)}

    def encode(self, text, *, add_special_tokens, **kwargs):
        ids = [4] * len(text)
        return [0, *ids, 2] if add_special_tokens else ids


ENDPOINT = RemoteModelEndpoint(url="https://fixture.invalid/inference", model="fixture")
DENSE = [1.0, *([0.0] * 1023)]


def encoder(response, calls):
    def handle(request):
        calls.append(json.loads(request.content))
        return httpx.Response(200, json={"data": response})

    return RemoteBgeEncoder(
        ENDPOINT,
        Tokenizer(),
        document_limit=16,
        query_limit=8,
        transport=httpx.MockTransport(handle),
    )


def test_remote_embedding_retains_dense_sparse_and_document_identity():
    calls = []
    remote = encoder(
        [{"index": 0, "embedding": DENSE, "sparse_embedding": {"4": 0.5}}], calls
    )
    value = remote.encode_documents(
        [EmbeddingItem("chunk", "physical", sha256(b"x").hexdigest(), "x", 3)]
    )[0]
    assert value.chunk_id == "chunk" and value.physical_id == "physical"
    assert value.sparse_vector == {4: 0.5} and value.dense_vector == tuple(DENSE)
    assert calls == [
        {
            "model": "fixture",
            "input": ["x"],
            "return_dense": True,
            "return_sparse": True,
        }
    ]
    with pytest.raises(RagDataError):
        remote.encode_documents([EmbeddingItem("chunk", "physical", "0" * 64, "x", 3)])
    assert len(calls) == 1


@pytest.mark.parametrize(
    "item",
    [
        {"index": 1, "embedding": DENSE, "sparse_embedding": {"4": 1}},
        {"index": 0, "embedding": DENSE},
        {"index": 0, "embedding": DENSE, "sparse_embedding": {"9": 1}},
        {"index": 0, "embedding": [2.0, *DENSE[1:]], "sparse_embedding": {"4": 1}},
    ],
)
def test_remote_embedding_rejects_dense_only_wrong_identity_and_wrong_norm(item):
    with pytest.raises(RagDataError):
        encoder([item], []).encode_query("x")


def test_remote_embedding_distinguishes_empty_query_sparse_and_document_failure():
    remote = encoder([{"index": 0, "embedding": DENSE, "sparse_embedding": {}}], [])
    assert remote.encode_query("x")[1] == {}
    with pytest.raises(EmptyDocumentSparse):
        remote.encode_documents(
            [EmbeddingItem("chunk", "physical", sha256(b"x").hexdigest(), "x", 3)]
        )


def test_remote_reranker_returns_raw_logit_and_never_substitutes_probability():
    calls = []

    def handle(request):
        calls.append(json.loads(request.content))
        return httpx.Response(200, json={"data": [{"index": 0, "logit": -2.0}]})

    budget = RerankBudget(32, 8)
    remote = RemoteReranker(
        ENDPOINT, Tokenizer(), budget, transport=httpx.MockTransport(handle)
    )
    row = PairInput("p", "q", "x", sha256(b"x").hexdigest(), 6)
    value = remote.score([row])[0]
    assert value.value == -2.0 and sigmoid_once(value.value) < 0.15
    assert calls == [{"model": "fixture", "pairs": [{"query": "q", "text": "x"}]}]
    remote.transport = httpx.MockTransport(
        lambda request: httpx.Response(200, json={"data": [{"index": 0, "score": 0.8}]})
    )
    with pytest.raises(RagDataError):
        remote.score([row])
    remote.transport = httpx.MockTransport(lambda request: httpx.Response(503))
    with pytest.raises(RagUnavailable):
        remote.score([row])
