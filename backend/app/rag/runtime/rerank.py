import math
from dataclasses import dataclass
from hashlib import sha256

from app.rag.runtime.identity import RagDataError, RagUnavailable
from app.rag.runtime.model_inputs import forward_pairs
from app.rag.runtime.text import make_embedding_text


class RerankPairTooLong(ValueError):
    """实际完整精排配对超过允许范围。"""


@dataclass(frozen=True)
class PairInput:
    id: str
    query: str
    text: str
    input_sha256: str
    pair_token_count: int


@dataclass(frozen=True)
class PairLogit:
    id: str
    input_sha256: str
    value: float


def encode_pair_input(candidate, query, tokenizer, budget):
    record = candidate.record
    text = make_embedding_text(record.chunk_content, record.context_text)
    try:
        length = len(budget.pair_ids(tokenizer, query, text))
    except ValueError:
        raise RerankPairTooLong("完整精排配对超限，请缩短问题") from None
    return PairInput(
        record.id, query, text, sha256(text.encode("utf-8")).hexdigest(), length
    )


def sigmoid_once(logit):
    if not isinstance(logit, (int, float)) or not math.isfinite(logit):
        raise RagDataError("精排返回非有限原始 logit")
    if logit >= 0:
        return 1.0 / (1.0 + math.exp(-logit))
    exp = math.exp(logit)
    return exp / (1.0 + exp)


def validate_pairs(rows, tokenizer, budget):
    if not rows or len({item.id for item in rows}) != len(rows):
        raise RagDataError("精排必须提供非空且不重复的有序候选")
    for row in rows:
        try:
            actual = len(budget.pair_ids(tokenizer, row.query, row.text))
        except ValueError:
            raise RerankPairTooLong("完整精排配对超限，请缩短问题") from None
        if (
            actual != row.pair_token_count
            or sha256(row.text.encode("utf-8")).hexdigest() != row.input_sha256
        ):
            raise RagDataError("精排配对摘要或长度不匹配")


class Reranker:
    def __init__(self, model, tokenizer, budget, device):
        import torch

        if any(
            param.dtype != torch.float32 or str(param.device) != device
            for param in model.parameters()
        ):
            raise RagUnavailable("reranker_device_or_dtype_mismatch")
        self._model = model.eval()
        self.tokenizer = tokenizer
        self.budget = budget
        self.device = device
        self._batch_limit = {"cpu": 2, "mps": 4, "cuda": 8}[device.split(":", 1)[0]]

    @classmethod
    def load_local(cls, path, manifest, tokenizer):
        import torch
        from transformers import AutoModelForSequenceClassification

        device = manifest.evidence.device
        model = AutoModelForSequenceClassification.from_pretrained(
            path,
            local_files_only=True,
            trust_remote_code=False,
            dtype=torch.float32,
        ).to(device)
        return cls(model, tokenizer, manifest.budget(), device)

    def _forward(self, batch):
        import torch

        def tensor(values):
            return torch.tensor(values, dtype=torch.long, device=self.device)

        with torch.inference_mode():
            actual = forward_pairs(
                self._model,
                self.tokenizer,
                [(row.query, row.text) for row in batch],
                self.budget,
                tensor,
            ).logits
        if tuple(actual.shape) != (len(batch), 1):
            raise RagDataError("精排模型返回的原始分数数量不匹配")
        values = actual.detach().cpu().reshape(-1).tolist()
        if not all(math.isfinite(value) for value in values):
            raise RagDataError("精排模型的原始输出非有限")
        return tuple(
            PairLogit(row.id, row.input_sha256, value)
            for row, value in zip(batch, values, strict=True)
        )

    def score(self, rows):
        rows = tuple(rows)
        validate_pairs(rows, self.tokenizer, self.budget)
        # 先逐条验证全部配对，再运行模型。不能让前半批成功掩盖后半批超限。
        ordered, batch, max_tokens = [], [], 0
        for row in rows:
            if batch and (
                len(batch) >= self._batch_limit
                or (len(batch) + 1) * max(max_tokens, row.pair_token_count) > 8192
            ):
                ordered.extend(self._forward(batch))
                batch, max_tokens = [], 0
            batch.append(row)
            max_tokens = max(max_tokens, row.pair_token_count)
        if batch:
            ordered.extend(self._forward(batch))
        return tuple(ordered)
