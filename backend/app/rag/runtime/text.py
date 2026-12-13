from dataclasses import dataclass

TEXT_TEMPLATE = "context-lf-lf-chunk-v1"
QUERY_TEMPLATE = "raw-query-v1"
PAIR_TEMPLATE = "xlmr-bos-query-eos-eos-text-eos-v1"
ARCH_MAX_TOKENS = 8192
QUERY_MAX_TOKENS = 512
QUERY_MAX_BYTES = 16 * 1024


def make_embedding_text(chunk_content: str, context_text: str | None) -> str:
    if not chunk_content.strip():
        raise ValueError("Chunk 正文为空白")
    if context_text is None:
        return chunk_content
    if not context_text.strip():
        raise ValueError("补全文本未按分块契约归一化")
    # 分块、向量化和精排使用同一份正文，保留表格、缩进和原始换行。
    return context_text + "\n\n" + chunk_content


def bge_token_ids(tokenizer, text: str) -> list[int]:
    return tokenizer.encode(
        text, add_special_tokens=True, truncation=False, verbose=False
    )


def count_tokens(tokenizer, text: str) -> int:
    return len(bge_token_ids(tokenizer, text))


@dataclass(frozen=True)
class RerankBudget:
    pair_limit: int
    query_limit: int = QUERY_MAX_TOKENS
    special_tokens = 4

    def __post_init__(self):
        if (
            not self.special_tokens + self.query_limit
            < self.pair_limit
            <= ARCH_MAX_TOKENS
        ):
            raise ValueError("精排配对正文预算必须为正且不得超过架构上限")
        if not 1 <= self.query_limit <= QUERY_MAX_TOKENS:
            raise ValueError("精排查询单边上限非法")

    @property
    def text_limit(self) -> int:
        return self.pair_limit - self.query_limit - self.special_tokens

    def text_token_count(self, tokenizer, text: str) -> int:
        return len(_single_side(tokenizer, text))

    def validate_text(self, tokenizer, text: str) -> int:
        length = self.text_token_count(tokenizer, text)
        if length > self.text_limit:
            raise ValueError("精排正文超出固定查询预留后的预算")
        return length

    def pair_ids(self, tokenizer, query: str, text: str) -> list[int]:
        validate_query(query)
        text_ids = _single_side(tokenizer, text)
        if len(text_ids) > self.text_limit:
            raise ValueError("精排正文超出固定查询预留后的预算")
        query_ids = _single_side(tokenizer, query)
        if len(query_ids) > self.query_limit:
            raise ValueError("精排查询超限")
        return _assemble_pair(tokenizer, query_ids, text_ids)


def validate_query(query: str) -> None:
    if not query.strip() or len(query.encode("utf-8")) > QUERY_MAX_BYTES:
        raise ValueError("查询为空白或超出 UTF-8 字节上限")


def _single_side(tokenizer, text: str) -> list[int]:
    return tokenizer.encode(
        text, add_special_tokens=False, truncation=False, verbose=False
    )


def _assemble_pair(tokenizer, query_ids: list[int], text_ids: list[int]) -> list[int]:
    # 显式组装 XLM-R 配对模板，每个单边 ID 仅出现一次，长度恒等于 Q实际 + 正文 + 4。
    bos, eos = tokenizer.bos_token_id, tokenizer.eos_token_id
    if (bos, eos) != (0, 2):
        raise ValueError("精排 Tokenizer 特殊符与已验 XLM-R 模板不符")
    return [bos, *query_ids, eos, eos, *text_ids, eos]
