"""远程推理的最小协议适配。正式服务商的实际模型及数值等价性验收属于 P6。"""

import math

import httpx

from app.rag.runtime.embedding import (
    EmbeddingResult,
    EmptyDocumentSparse,
    convert_dense,
    convert_sparse,
    document_token_rows,
)
from app.rag.runtime.identity import RagDataError, RagUnavailable
from app.rag.runtime.model_inputs import checked_bge_ids
from app.rag.runtime.rerank import PairLogit, validate_pairs


def remote_batch(endpoint, payload, count, *, timeout, transport=None):
    headers = {}
    if endpoint.api_key:
        headers["Authorization"] = "Bearer " + endpoint.api_key.get_secret_value()
    try:
        with httpx.Client(
            timeout=timeout, trust_env=False, transport=transport
        ) as client:
            response = client.post(
                endpoint.url, json={"model": endpoint.model, **payload}, headers=headers
            )
            response.raise_for_status()
            body = response.json()
    except (httpx.HTTPError, ValueError):
        raise RagUnavailable("remote_model_request_failed") from None
    data = body.get("data") if isinstance(body, dict) else None
    if (
        not isinstance(data, list)
        or len(data) != count
        or any(
            not isinstance(row, dict)
            or type(row.get("index")) is not int
            or row["index"] != index
            for index, row in enumerate(data)
        )
    ):
        raise RagDataError("远程模型输出数量或顺序不匹配")
    return data


class RemoteBgeEncoder:
    def __init__(
        self,
        endpoint,
        tokenizer,
        *,
        document_limit,
        query_limit,
        timeout=20,
        transport=None,
    ):
        self.endpoint = endpoint
        self.tokenizer = tokenizer
        self.document_limit = document_limit
        self.query_limit = query_limit
        self.timeout = timeout
        self.transport = transport
        self.valid_ids = set(tokenizer.get_vocab().values())
        self.ignored_ids = {
            tokenizer.cls_token_id,
            tokenizer.eos_token_id,
            tokenizer.pad_token_id,
            tokenizer.unk_token_id,
        }

    def _encode(self, texts, rows):
        data = remote_batch(
            self.endpoint,
            {"input": texts, "return_dense": True, "return_sparse": True},
            len(rows),
            timeout=self.timeout,
            transport=self.transport,
        )
        output = []
        for item, ids in zip(data, rows, strict=True):
            sparse = item.get("sparse_embedding")
            valid_keys = {str(token_id) for token_id in ids}
            if not isinstance(sparse, dict) or any(
                key not in valid_keys or type(value) not in (int, float)
                for key, value in sparse.items()
            ):
                raise RagDataError("远程 Sparse 权重缺失或词项非法")
            try:
                raw_dense = item["embedding"]
                if not isinstance(raw_dense, list) or any(
                    type(value) not in (int, float) for value in raw_dense
                ):
                    raise RagDataError("远程 Dense 向量格式非法")
                dense = convert_dense(raw_dense)
                weights = convert_sparse(
                    [sparse.get(str(token_id), 0) for token_id in ids],
                    ids,
                    self.valid_ids,
                    self.ignored_ids,
                )
            except (KeyError, TypeError, ValueError, OverflowError):
                raise RagDataError("远程向量格式非法") from None
            output.append((dense, weights))
        return tuple(output)

    def encode_documents(self, items):
        items = tuple(items)
        rows = document_token_rows(items, self.tokenizer, self.document_limit)
        converted = self._encode([item.text for item in items], rows)
        if any(not sparse for _, sparse in converted):
            raise EmptyDocumentSparse("bge_document_sparse_empty")
        return tuple(
            EmbeddingResult(
                item.chunk_id, item.physical_id, item.input_sha256, dense, sparse
            )
            for item, (dense, sparse) in zip(items, converted, strict=True)
        )

    def encode_query(self, query):
        ids = checked_bge_ids(self.tokenizer, query, self.query_limit, query=True)
        return self._encode([query], [ids])[0]


class RemoteReranker:
    def __init__(self, endpoint, tokenizer, budget, *, timeout=20, transport=None):
        self.endpoint = endpoint
        self.tokenizer = tokenizer
        self.budget = budget
        self.timeout = timeout
        self.transport = transport

    def score(self, rows):
        rows = tuple(rows)
        validate_pairs(rows, self.tokenizer, self.budget)
        data = remote_batch(
            self.endpoint,
            {"pairs": [{"query": row.query, "text": row.text} for row in rows]},
            len(rows),
            timeout=self.timeout,
            transport=self.transport,
        )
        results = []
        for row, item in zip(rows, data, strict=True):
            logit = item.get("logit")
            try:
                if type(logit) not in (int, float) or not math.isfinite(logit):
                    raise ValueError
                logit = float(logit)
            except (ValueError, OverflowError):
                raise RagDataError("远程精排必须提供有限原始 logit") from None
            results.append(PairLogit(row.id, row.input_sha256, logit))
        return tuple(results)
