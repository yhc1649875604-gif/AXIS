"""Local evidence tokenization shared by business retrieval and quality replay."""

from importlib.metadata import version
from pathlib import Path

from app.core.rag_settings import RAG_EVIDENCE_BYTES, RAG_EVIDENCE_TOKENS
from app.rag.runtime.identity import file_digest


def qwen_plus_counter():
    from dashscope.tokenizers.tokenizer import get_tokenizer

    tokenizer = get_tokenizer("qwen-plus")

    def count(text):
        return len(tokenizer.encode(text, allowed_special=set(), disallowed_special=()))

    return count, {
        "mode": "local_dashscope_qwen_plus",
        "sdk": version("dashscope"),
        "tokenizer_vocab_sha256": file_digest(Path(tokenizer._vocab_file)),
        "token_limit": RAG_EVIDENCE_TOKENS,
        "serialized_byte_limit": RAG_EVIDENCE_BYTES,
    }
