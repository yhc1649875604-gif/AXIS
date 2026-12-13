"""按已注册端点即将发送的实际消息和 Schema 复算单次容量。"""

import json
from dataclasses import dataclass

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.utils.function_calling import convert_to_openai_tool
from langchain_openai import ChatOpenAI
from pydantic import SecretStr

from app.core.config import settings
from app.core.exceptions import ChatRunError
from app.conversation.services.chat_context_service import MEDIA_RESERVE
from app.llm.services.model_registry import ModelEntry


@dataclass(frozen=True)
class PreparedModelRequest:
    messages: list
    options: dict
    estimated_input: int
    max_output: int
    remaining_input: int

    @property
    def input_limit(self) -> int:
        return self.estimated_input + self.remaining_input


def known_model_secrets() -> tuple[str, ...]:
    source = settings.rag.source_credentials
    values = [
        settings.db_password,
        settings.dp_llm_api_key,
        settings.qw_llm_api_key,
        settings.jwt_secret_key,
        settings.remote_mcp_key,
        settings.oss_access_key_id,
        settings.oss_access_key_secret,
        settings.TAVILY_KEY,
        settings.rag.milvus_token,
    ]
    if source:
        values.extend((source.access_key_id, source.access_key_secret))
    for endpoint in (settings.rag.embedding_api, settings.rag.reranker_api):
        if endpoint is not None:
            values.append(endpoint.api_key)
    plaintext = {
        value.get_secret_value() if isinstance(value, SecretStr) else value
        for value in values
        if value
    }
    return tuple(sorted(plaintext - {""}, key=len, reverse=True))


def redact_model_text(value: str, secrets: tuple[str, ...]) -> str:
    for secret in secrets:
        value = value.replace(secret, "[凭证已隐藏]")
    return value


def sanitize_reference(value, secrets: tuple[str, ...]):
    if isinstance(value, str):
        return redact_model_text(value, secrets)
    if isinstance(value, list):
        return [sanitize_reference(item, secrets) for item in value]
    if isinstance(value, dict):
        return {key: sanitize_reference(item, secrets) for key, item in value.items()}
    return value


def sanitize_model_messages(messages, secrets):
    pending: set[str] = set()
    result = []
    for index, message in enumerate(messages):
        if isinstance(message, SystemMessage) and index != 0:
            raise ChatRunError("invalid_model_context", "参考内容不得作为系统消息发送")
        if isinstance(message, ToolMessage):
            if message.tool_call_id not in pending:
                raise ChatRunError("invalid_model_context", "工具结果没有对应调用")
            pending.remove(message.tool_call_id)
        elif pending:
            raise ChatRunError("invalid_model_context", "工具消息组尚未配对完成")
        if isinstance(message, AIMessage) and message.tool_calls:
            pending = {call["id"] for call in message.tool_calls if call["id"]}
            if len(pending) != len(message.tool_calls):
                raise ChatRunError("invalid_model_context", "工具调用标识缺失或重复")
        if not isinstance(
            message, (SystemMessage, HumanMessage, AIMessage, ToolMessage)
        ):
            raise ChatRunError("invalid_model_context", "消息角色不受当前模型支持")
        if isinstance(message.content, str):
            content = redact_model_text(message.content, secrets)
        else:
            content = [
                sanitize_reference(block, secrets)
                if isinstance(block, str) or block.get("type") == "text"
                else block
                for block in message.content
            ]
        result.append(message.model_copy(update={"content": content}))
    if pending:
        raise ChatRunError("invalid_model_context", "工具消息组尚未配对完成")
    return result


def prepare_model_request(
    entry: ModelEntry,
    messages,
    *,
    tools=(),
    response_format=None,
    max_output: int | None = None,
    secrets: tuple[str, ...] | None = None,
    measure_only: bool = False,
) -> PreparedModelRequest:
    if not entry.provider or not isinstance(entry.model, ChatOpenAI):
        raise ChatRunError(
            "model_unverified", "当前模型端点没有可核验的 Harness 能力", 422
        )
    if tools and not entry.supports_tools:
        raise ChatRunError("tools_unsupported", "所选模型未启用工具调用", 422)
    if response_format and not entry.supports_structured_output:
        raise ChatRunError("schema_unsupported", "所选模型未启用结构化输出", 422)
    limit = entry.budget.output_tokens if max_output is None else max_output
    if not 0 < limit <= entry.budget.output_tokens:
        raise ChatRunError("output_limit", "输出预留超出所选模型限制", 422)
    secrets = known_model_secrets() if secrets is None else secrets
    outbound = sanitize_model_messages(messages, secrets)
    if entry.provider == "deepseek":
        # Uploaded PDFs reach the text-only endpoint as verified text. Preserve
        # all text blocks, including the user's actual question, in one string.
        outbound = [message.model_copy(update={"content": "\n".join(block["text"] for block in message.content)})
                    if isinstance(message.content, list) and all(
                        isinstance(block, dict) and block.get("type") == "text" for block in message.content
                    ) else message for message in outbound]
    options: dict = {"max_completion_tokens": limit}
    options.update(entry.rag_model_settings or {})
    if tools:
        options["tools"] = [convert_to_openai_tool(tool) for tool in tools]
    if response_format:
        if entry.provider == "deepseek" and response_format["type"] == "json_schema":
            # The compatible chat endpoint enforces JSON syntax. The caller still
            # validates the complete result against its local schema.
            schema = response_format["json_schema"]["schema"]
            instruction = "输出一个完整 JSON 对象，遵守此 Schema：" + json.dumps(
                schema, ensure_ascii=False, separators=(",", ":"),
            )
            if outbound and isinstance(outbound[0], SystemMessage):
                outbound[0] = outbound[0].model_copy(update={"content": f"{outbound[0].content}\n{instruction}"})
            else:
                outbound.insert(0, SystemMessage(content=instruction))
            options["response_format"] = {"type": "json_object"}
        else:
            options["response_format"] = response_format
    # 项目锁定 langchain-openai 1.7.2，此路径与 Chat Completions 调用的实际序列化一致。
    payload = entry.model._get_request_payload(outbound, **options)
    media_tokens = 0
    media_types = {
        "image_url": ("image", "image_url", "url"),
        "input_audio": ("audio", "input_audio", "data"),
        "video_url": ("video", "video_url", "url"),
    }
    for message in payload["messages"]:
        if not isinstance(message.get("content"), list):
            continue
        content = []
        for block in message["content"]:
            kind = block.get("type") if isinstance(block, dict) else None
            if kind not in media_types:
                if kind != "text":
                    raise ChatRunError(
                        "unsupported_modality", "未核验的模型消息内容块", 422
                    )
                content.append(block)
                continue
            medium, container, data_key = media_types[kind]
            encoded = block.get(container, {}).get(data_key, "")
            if medium not in entry.media or not encoded.startswith("data:"):
                raise ChatRunError(
                    "unsupported_modality", "所选模型未启用该受控媒体类型", 422
                )
            media_tokens += MEDIA_RESERVE[medium]
            content.append(
                {**block, container: {**block[container], data_key: "[verified media]"}}
            )
        message["content"] = content
    text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    # 动态参数、Schema 或稳定工具 ID 中出现已知秘密时整次拒绝，保留正确配对。
    if any(json.dumps(secret, ensure_ascii=False)[1:-1] in text for secret in secrets):
        raise ChatRunError(
            "secret_in_model_request", "模型请求包含受保护的服务端凭证", 422
        )
    # Provider wraps model-visible instructions and function schemas in its own template.
    # A live Qwen tool probe charged 25 tokens more than the serialized estimate.
    framing = 32 + 16 * len(outbound) + 32 * len(tools) + (32 if response_format else 0)
    estimated_input = entry.estimate_tokens(text) + media_tokens + framing
    remaining_input = entry.budget.available_input(limit) - estimated_input
    if remaining_input < 0 and not measure_only:
        raise ChatRunError(
            "context_limit",
            "当前模型无法容纳完整任务及历史，请开启新会话或缩小输入",
            422,
        )
    return PreparedModelRequest(outbound, options, estimated_input, limit, remaining_input)
