from collections.abc import Callable

from app.rag.runtime.text import RerankBudget, bge_token_ids, validate_query


def checked_bge_ids(
    tokenizer, text: str, limit: int, *, query: bool = False
) -> list[int]:
    if query:
        validate_query(text)
    ids = bge_token_ids(tokenizer, text)
    if len(ids) > limit:
        raise ValueError("BGE 完整输入超限")
    return ids


def encode_bge(
    model, inputs: list[str], limit: int, *, query: bool = False, batch_size: int = 1
):
    # SDK 内部可能启用截断。完整计数先于任何模型调用，实测探针复核实际 forward。
    for source in inputs:
        checked_bge_ids(model.tokenizer, source, limit, query=query)
    encode = model.encode_queries if query else model.encode_corpus
    return encode(
        inputs,
        max_length=limit,
        batch_size=batch_size,
        return_dense=True,
        return_sparse=True,
        return_colbert_vecs=False,
    )


def forward_pairs(model, tokenizer, pairs, budget: RerankBudget, tensor: Callable):
    # 由应用组装并验证 ID。模型只接收整数序列，不再经过 SDK 的截断或重排。
    ids = [budget.pair_ids(tokenizer, query, text) for query, text in pairs]
    width = max(map(len, ids))
    pad = tokenizer.pad_token_id
    if pad != 1:
        raise ValueError("精排 Tokenizer PAD 与已验 XLM-R 模板不符")
    mask = [[1] * len(row) + [0] * (width - len(row)) for row in ids]
    padded = [row + [pad] * (width - len(row)) for row in ids]
    return model(
        input_ids=tensor(padded), attention_mask=tensor(mask), return_dict=True
    )
