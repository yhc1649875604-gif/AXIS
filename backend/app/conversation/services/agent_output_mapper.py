import re

from langchain_core.messages import AIMessage

# 丢弃供应商的推理段、内部字段和未登记的媒体。流式模式暂存不完整的标签。
_PRIVATE = re.compile(
    r"<(think|reasoning)\b[^>]*(?:>[\s\S]*?(?:</\1\s*>|$)|$)", re.IGNORECASE
)
_TAGS = ("<think", "<reasoning")
OUTPUT_BYTES_LIMIT = 32 * 1024**2
REPLY_PAGE_BYTES = 64 * 1024


def visible_text(text: str, *, final: bool = True) -> str:
    public = _PRIVATE.sub("", text)
    if not final:
        marker = public.rfind("<")
        if marker >= 0 and any(
            tag.startswith(public[marker:].lower()) for tag in _TAGS
        ):
            return public[:marker]
    return public


def raw_public_text(message: AIMessage) -> str:
    return "".join(
        block["text"]
        for block in message.content_blocks
        if block["type"] == "text" and isinstance(block.get("text"), str)
    )


def normalize_assistant_content_blocks(message: AIMessage) -> list[dict[str, str]]:
    if any(
        block["type"] in {"image", "audio", "video", "file"}
        for block in message.content_blocks
    ):
        raise ValueError("模型输出了未经启用的媒体")
    text = visible_text(raw_public_text(message))
    if not text.strip() or len(text.encode("utf-8")) > OUTPUT_BYTES_LIMIT:
        raise ValueError("Agent 输出为空或超出长度限制")
    return [{"type": "text", "text": text}]


def output_was_truncated(message: AIMessage) -> bool:
    # Chat Completions 的 LangChain 聚合消息保留 finish_reason。
    metadata = message.response_metadata
    return metadata.get("finish_reason") in {
        "length",
        "max_tokens",
        "max_output_tokens",
    } or (metadata.get("stop_reason") in {"max_tokens", "max_output_tokens"})
