import math
from dataclasses import dataclass
from hashlib import sha256

from app.rag.runtime.identity import (
    RagDataError,
    RagUnavailable,
    digest,
    local_tokenizer,
    tokenizer_identity,
)
from app.rag.runtime.model_inputs import checked_bge_ids


class ResourceExhausted(RuntimeError):
    """经适配器分类的推理内存不足。"""


class TransientInference(RuntimeError):
    """可明确重试且已经返回的模型调用故障。"""


class EmptyDocumentSparse(ValueError):
    """合法输入无正权重，整份文档待复核。"""


@dataclass(frozen=True)
class EmbeddingItem:
    chunk_id: str
    physical_id: str
    input_sha256: str
    text: str
    token_count: int


@dataclass(frozen=True)
class EmbeddingResult:
    chunk_id: str
    physical_id: str
    input_sha256: str
    dense_vector: tuple[float, ...]
    sparse_vector: dict[int, float]


def convert_dense(raw):
    import numpy as np

    with np.errstate(over="ignore", invalid="ignore"):
        vector = np.asarray(raw, dtype=np.float32)
    if vector.shape != (1024,) or not np.isfinite(vector).all():
        raise RagDataError("Dense 向量维度或数值非法")
    norm = float(np.linalg.norm(vector.astype(np.float64)))
    if abs(norm - 1.0) > 1e-3:
        raise RagDataError("Dense 向量未通过 Float32 L2 校验")
    return tuple(vector.tolist())


def convert_sparse(raw_weights, ids, valid_ids, ignored_ids):
    import numpy as np

    if len(raw_weights) != len(ids):
        raise RagDataError("Sparse 权重与实际 Token 序列长度不一致")
    result = {}
    with np.errstate(over="ignore", invalid="ignore", under="ignore"):
        for raw_weight, token_id in zip(raw_weights, ids, strict=True):
            weight = float(raw_weight)
            if token_id not in valid_ids or not math.isfinite(weight) or weight < 0:
                raise RagDataError("Sparse Token ID 或权重非法")
            cast = float(np.float32(weight))
            if not math.isfinite(cast) or (weight > 0 and cast == 0):
                raise RagDataError("Sparse FLOAT32 溢出或正权重下溢")
            if token_id not in ignored_ids and cast > 0:
                # 官方原生权重对同一词项取最大值。保留实际出现的词项，不做 L2 或裁剪。
                result[token_id] = max(result.get(token_id, 0.0), cast)
    return dict(sorted(result.items()))


def document_token_rows(items, tokenizer, document_limit):
    if len({item.chunk_id for item in items}) != len(items):
        raise RagDataError("改动或重复的检索块 ID")
    rows = []
    for item in items:
        if sha256(item.text.encode("utf-8")).hexdigest() != item.input_sha256:
            raise RagDataError("实际向量输入字节摘要不匹配")
        ids = checked_bge_ids(tokenizer, item.text, document_limit)
        if len(ids) != item.token_count:
            raise RagDataError("实际有效 Token 数与固定候选不一致")
        rows.append(ids)
    return rows


class BgeEncoder:
    def __init__(self, model, tokenizer, *, document_limit, query_limit, device):
        import torch

        if not 1 <= document_limit <= 8192 or not 1 <= query_limit <= 512:
            raise RagUnavailable("bge_effective_budget_invalid")
        if any(
            param.dtype != torch.float32 or str(param.device) != device
            for param in model.parameters()
        ):
            raise RagUnavailable("bge_device_or_precision_invalid")
        if not model.normalize_embeddings:
            raise RagUnavailable("bge_normalization_disabled")
        self.model = model.eval()
        self.tokenizer = tokenizer
        self.document_limit = document_limit
        self.query_limit = query_limit
        self.device = device
        self.tokenizer_sha256 = digest(tokenizer_identity(tokenizer))
        valid = set(tokenizer.get_vocab().values())
        vocab_size = model.model.config.vocab_size
        if not valid or min(valid) < 0 or max(valid) >= vocab_size:
            raise RagUnavailable("bge_tokenizer_model_vocabulary_mismatch")
        self._valid_ids = valid
        self._ignored_ids = {
            tokenizer.cls_token_id,
            tokenizer.eos_token_id,
            tokenizer.pad_token_id,
            tokenizer.unk_token_id,
        }
        if not self._ignored_ids <= valid or tokenizer.padding_side != "right":
            raise RagUnavailable("bge_required_special_ids_invalid")

    @property
    def ignored_ids(self):
        return frozenset(self._ignored_ids)

    @classmethod
    def load_local(cls, path, *, document_limit, query_limit, device, tokenizer=None):
        from FlagEmbedding import BGEM3FlagModel

        tokenizer = tokenizer or local_tokenizer(path)
        sdk = BGEM3FlagModel(
            str(path),
            devices=[device],
            use_fp16=False,
            use_bf16=False,
            normalize_embeddings=True,
            pooling_method="cls",
            query_instruction_for_retrieval=None,
            trust_remote_code=False,
        )
        if tokenizer_identity(sdk.tokenizer) != tokenizer_identity(tokenizer):
            raise RagUnavailable("bge_sdk_tokenizer_mismatch")
        return cls(
            sdk.model.to(device),
            tokenizer,
            document_limit=document_limit,
            query_limit=query_limit,
            device=device,
        )

    def _encode(self, rows):
        import torch

        if not rows:
            raise RagDataError("禁止空推理调用")
        width = max(map(len, rows))
        row_limit = {"cpu": 4, "mps": 8, "cuda": 16}[self.device.split(":", 1)[0]]
        if len(rows) > row_limit or len(rows) * width > 8192:
            raise RagDataError("调用超过已核验的设备批次起测容量")
        pad_id = self.tokenizer.pad_token_id
        padded = [ids + [pad_id] * (width - len(ids)) for ids in rows]
        masks = [[1] * len(ids) + [0] * (width - len(ids)) for ids in rows]
        try:
            ids = torch.tensor(padded, device=self.device, dtype=torch.long)
            mask = torch.tensor(masks, device=self.device, dtype=torch.long)
            with torch.inference_mode():
                # 直接调用锁定模型输入，绕开 SDK 试跑、截断、长度排序和隐藏缩批。
                result = self.model(
                    {"input_ids": ids, "attention_mask": mask},
                    return_dense=True,
                    return_sparse=True,
                    return_colbert_vecs=False,
                    return_sparse_embedding=False,
                )
            dense = result["dense_vecs"].detach().cpu().numpy()
            sparse = result["sparse_vecs"].detach().cpu().numpy()
        except torch.OutOfMemoryError:
            raise ResourceExhausted("bge_device_memory_exhausted") from None
        if dense.shape != (len(rows), 1024) or sparse.shape != (len(rows), width, 1):
            raise RagDataError("BGE 两路输出大小与有序调用不一致")
        return tuple(
            (
                convert_dense(dense[i]),
                convert_sparse(
                    sparse[i, : len(ids), 0],
                    ids,
                    self._valid_ids,
                    self._ignored_ids,
                ),
            )
            for i, ids in enumerate(rows)
        )

    def encode_documents(self, items):
        items = tuple(items)
        rows = document_token_rows(items, self.tokenizer, self.document_limit)
        converted = self._encode(rows)
        if any(not sparse for _, sparse in converted):
            raise EmptyDocumentSparse("bge_document_sparse_empty")
        return tuple(
            EmbeddingResult(
                item.chunk_id, item.physical_id, item.input_sha256, dense, sparse
            )
            for item, (dense, sparse) in zip(items, converted, strict=True)
        )

    def encode_query(self, query):
        # 查询独立入口原样编码，无指令或截断。仅查询契约允许合法空 Sparse。
        ids = checked_bge_ids(self.tokenizer, query, self.query_limit, query=True)
        return self._encode((ids,))[0]
