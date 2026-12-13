import asyncio
from dataclasses import asdict
from pathlib import Path
from time import monotonic
from uuid import uuid4

from pydantic import Field

from app.rag.runtime.embedding import (
    EmbeddingItem,
    EmbeddingResult,
    EmptyDocumentSparse,
    ResourceExhausted,
    TransientInference,
)
from app.rag.runtime.identity import RagDataError, RagUnavailable
from app.rag.runtime.inference_queue import WorkerBusy, WorkerDeadline
from app.rag.parsing.canonical import Contract, Digest, Positive
from app.rag.runtime.rerank import PairInput, PairLogit
from app.rag.runtime.worker_ipc import WorkerMessage, WorkerProtocolError, call_worker


class QueryInput(Contract):
    manifest_sha256: Digest
    query: str


class CandidateInput(Contract):
    id: Digest
    query: str
    text: str
    input_sha256: Digest
    pair_token_count: Positive


class RerankInput(Contract):
    manifest_sha256: Digest
    pairs: tuple[CandidateInput, ...] = Field(min_length=1, max_length=20)


class DocumentInput(Contract):
    chunk_id: Digest
    physical_id: Digest
    input_sha256: Digest
    text: str
    token_count: Positive


class BatchInput(Contract):
    manifest_sha256: Digest
    items: tuple[DocumentInput, ...] = Field(min_length=1, max_length=16)


def model_runner(encoder, reranker, embedding_sha256, reranker_sha256):
    """在独立模型进程内运行。IPC 入口和本地模型调度共用一套串行队列。"""

    def run(request):
        if request.operation == "query_embedding":
            query = QueryInput.model_validate(request.payload)
            if query.manifest_sha256 != embedding_sha256:
                raise RagDataError("查询模型与当前 Collection 绑定不一致")
            dense, sparse = encoder.encode_query(query.query)
            return {"dense": dense, "sparse": sparse}
        if request.operation == "rerank":
            inputs = RerankInput.model_validate(request.payload)
            if inputs.manifest_sha256 != reranker_sha256:
                raise RagDataError("精排模型与当前批准清单不一致")
            return [
                asdict(result)
                for result in reranker.score(
                    tuple(PairInput(**row.model_dump()) for row in inputs.pairs)
                )
            ]
        inputs = BatchInput.model_validate(request.payload)
        if inputs.manifest_sha256 != embedding_sha256:
            raise RagDataError("导入模型与当前 Collection 绑定不一致")
        try:
            return {
                "items": [
                    asdict(row)
                    for row in encoder.encode_documents(
                        tuple(
                            EmbeddingItem(**item.model_dump()) for item in inputs.items
                        )
                    )
                ]
            }
        except EmptyDocumentSparse:
            return {"error": "document_sparse_empty"}
        except ResourceExhausted:
            return {"error": "model_oom"}

    return run


class OnlineModelCalls:
    def __init__(self, socket: Path, embedding_sha256, reranker_sha256):
        self._socket = socket
        self._embedding_sha256 = embedding_sha256
        self._reranker_sha256 = reranker_sha256

    async def _invoke(self, operation, payload, deadline):
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            raise WorkerDeadline("queue_timeout")
        # uvloop 与 asyncio 的循环时钟基准可能不同，跨进程只传主机单调时钟。
        reply_deadline = monotonic() + remaining
        # 给状态回复留一个很短的窗口。其间没有额外推理时间，旧模型调用仍等真实结束。
        reply_window = min(0.04, remaining * 0.1)
        return await call_worker(
            self._socket,
            WorkerMessage(
                request_id=uuid4(),
                operation=operation,
                deadline_monotonic=reply_deadline - reply_window,
                payload=payload,
            ),
            reply_deadline=reply_deadline,
        )

    async def query(self, text, deadline):
        output = await self._invoke(
            "query_embedding",
            {"manifest_sha256": self._embedding_sha256, "query": text},
            deadline,
        )
        try:
            sparse = output["sparse"]
            if not isinstance(sparse, dict) or any(
                not key.isascii() or not key.isdecimal() or str(int(key)) != key
                for key in sparse
            ):
                raise ValueError
            return output["dense"], {int(key): value for key, value in sparse.items()}
        except (TypeError, ValueError, AttributeError, KeyError):
            raise RagDataError("查询模型 IPC 响应形态非法") from None

    async def embed_documents(self, items, deadline):
        try:
            result = await self._invoke(
                "import_embedding",
                {
                    "manifest_sha256": self._embedding_sha256,
                    "items": [asdict(x) for x in items],
                },
                min(deadline, asyncio.get_running_loop().time() + 29),
            )
        except WorkerDeadline:
            raise
        except WorkerBusy:
            raise TransientInference("导入模型队列暂满") from None
        except (OSError, WorkerProtocolError):
            raise RagUnavailable("import_model_worker_unavailable") from None
        if not isinstance(result, dict):
            raise RagDataError("导入模型 IPC 响应形态非法")
        if result.get("error") == "document_sparse_empty":
            raise EmptyDocumentSparse
        if result.get("error") == "model_oom":
            raise ResourceExhausted
        try:
            return tuple(
                EmbeddingResult(
                    **(
                        row
                        | {
                            "sparse_vector": {
                                int(k): v for k, v in row["sparse_vector"].items()
                            }
                        }
                    )
                )
                for row in result["items"]
            )
        except (TypeError, ValueError, AttributeError, KeyError):
            raise RagDataError("导入模型 IPC 响应形态非法") from None

    async def rerank(self, pairs, deadline):
        rows = tuple(pairs)
        output = []
        # 每帧只带两组完整配对，保留原序，避免大批合法结构块撞 IPC 帧上限。
        for start in range(0, len(rows), 2):
            batch = rows[start : start + 2]
            data = await self._invoke(
                "rerank",
                {
                    "manifest_sha256": self._reranker_sha256,
                    "pairs": [asdict(pair) for pair in batch],
                },
                deadline,
            )
            try:
                results = tuple(PairLogit(**result) for result in data)
            except (TypeError, ValueError, KeyError):
                raise RagDataError("精排模型 IPC 响应形态非法") from None
            if [(item.id, item.input_sha256) for item in results] != [
                (item.id, item.input_sha256) for item in batch
            ]:
                raise RagDataError("精排模型 IPC 响应身份错位")
            output.extend(results)
        return tuple(output)
