from functools import lru_cache
from hashlib import sha256
from urllib.parse import urlparse

from langchain.chat_models import init_chat_model
from langchain_openai import ChatOpenAI

from app.core.chat_context_policy import ModelBudget
from app.core.config import settings
from app.llm.services.model_registry import OMNI_MODEL_ID, ModelEntry, ModelRegistry


class DeepSeekChatCompletions(ChatOpenAI):
    def _get_request_payload(self, input_, *, stop=None, **kwargs):
        payload = super()._get_request_payload(input_, stop=stop, **kwargs)
        if "max_completion_tokens" in payload:
            payload["max_tokens"] = payload.pop("max_completion_tokens")
        return payload


@lru_cache(maxsize=1)
def _deepseek_token_counter(path):
    from tokenizers import Tokenizer

    raw = path.read_bytes()
    if sha256(raw).hexdigest() != "8f9f37ca37fdc4f5fd36d5cf4d3b0e8392edb4e894fd10cc0d70b4957c8633cf":
        raise ValueError("DeepSeek V4 Pro 词表与已登记版本不一致")
    vocab = Tokenizer.from_str(raw.decode())
    return lambda text: len(vocab.encode(text, add_special_tokens=False).ids)


def _model(name, key, url, *, output_tokens, deepseek=False, **options):
    if deepseek:
        return DeepSeekChatCompletions(model=name, api_key=key, base_url=url, timeout=90,
                                      max_retries=0, max_tokens=output_tokens, use_responses_api=False,
                                      **options)
    return init_chat_model(
        model=name,
        api_key=key,
        base_url=url,
        model_provider="openai",
        timeout=90,
        max_retries=0,
        max_tokens=output_tokens,
        use_responses_api=False,
        **options,
    )


@lru_cache(maxsize=2)
def _dashscope_tokenizer(name):
    from dashscope.tokenizers.tokenizer import get_tokenizer

    return get_tokenizer(name)


def dashscope_count(name, text):
    return len(_dashscope_tokenizer(name).encode(text, allowed_special=set(), disallowed_special=()))


def _effective_budget(budget: ModelBudget, *, context: int, output: int, input_limit: int | None = None) -> ModelBudget:
    effective_context = min(budget.context_tokens, context)
    return ModelBudget(
        context_tokens=effective_context,
        input_tokens=min(budget.input_tokens or effective_context, effective_context, input_limit or effective_context),
        output_tokens=min(budget.output_tokens, output),
        safety_tokens=budget.safety_tokens,
    )


def build_model_registry() -> ModelRegistry:
    endpoint = urlparse(settings.qw_llm_base_url)
    host = endpoint.hostname or ""
    dashscope = (
        endpoint.scheme == "https"
        and endpoint.username is None
        and endpoint.port in {None, 443}
        and (
            host in {"dashscope.aliyuncs.com", "dashscope-intl.aliyuncs.com"}
            or host.endswith(".maas.aliyuncs.com")
        )
        and endpoint.path.rstrip("/").endswith("/compatible-mode/v1")
        and not endpoint.query
        and not endpoint.fragment
    )
    qwen_media = (
        frozenset({"file"})
        if (
            dashscope
            and settings.chat_media_enabled
            and settings.qw_llm_model == "qwen-plus"
        )
        else frozenset()
    )

    qwen_budget = (
        settings.chat_qwen_budget
        if settings.qw_llm_model == "qwen-plus"
        else ModelBudget()
    )
    deepseek_budget = (
        settings.chat_deepseek_budget
        if settings.dp_llm_model == "deepseek-v4-pro"
        else ModelBudget()
    )
    deepseek_endpoint = urlparse(settings.dp_llm_base_url)
    deepseek = (
        deepseek_endpoint.scheme == "https"
        and deepseek_endpoint.netloc == "api.deepseek.com"
        and not deepseek_endpoint.query
        and not deepseek_endpoint.fragment
        and deepseek_endpoint.path.rstrip("/") in {"", "/v1"}
    )
    deepseek_tools = deepseek and settings.dp_llm_model == "deepseek-v4-pro"
    qwen_verified = dashscope and settings.qw_llm_model == "qwen-plus"
    # 对已识别的端点采用厂商规格外层限制。部署预算可保守下调；普通对话默认不变。
    qwen_maintenance = None
    if qwen_verified:
        qwen_budget = _effective_budget(qwen_budget, context=1_000_000, output=32_768, input_limit=997_952)
        qwen_maintenance = _effective_budget(
            settings.memory_qwen_budget, context=1_000_000, output=32_768, input_limit=997_952,
        )
    deepseek_count = None
    deepseek_maintenance = None
    if deepseek_tools:
        deepseek_budget = _effective_budget(deepseek_budget, context=1_048_576, output=393_216)
        if settings.deepseek_tokenizer_path is not None:
            deepseek_count = _deepseek_token_counter(settings.deepseek_tokenizer_path)
            deepseek_maintenance = _effective_budget(
                settings.memory_deepseek_budget, context=1_048_576, output=393_216,
            )
    omni_budget = _effective_budget(
        settings.chat_omni_budget, context=1_000_000, output=131_072, input_limit=991_808
    )
    entries = [
        ModelEntry(
            "qwen",
            "Qwen",
            _model(
                settings.qw_llm_model,
                settings.qw_llm_api_key,
                settings.qw_llm_base_url,
                output_tokens=qwen_budget.output_tokens,
            ),
            qwen_media,
            budget=qwen_budget,
            supports_tools=qwen_verified,
            provider="dashscope" if qwen_verified else None,
            supports_structured_output=qwen_verified,
            maintenance_budget=qwen_maintenance,
            provider_context_tokens=1_000_000 if qwen_verified else None,
            provider_input_tokens=997_952 if qwen_verified else None,
            provider_output_tokens=32_768 if qwen_verified else None,
            rag_model_settings={"extra_body": {"enable_thinking": False}} if qwen_verified else None,
            count_tokens=(lambda text: dashscope_count("qwen-plus", text)) if qwen_verified else None,
            supports_rag_context=True,
        ),
        ModelEntry(
            "deepseek",
            "DeepSeek",
            _model(
                settings.dp_llm_model,
                settings.dp_llm_api_key,
                settings.dp_llm_base_url,
                output_tokens=deepseek_budget.output_tokens,
                deepseek=deepseek_tools,
            ),
            frozenset({"file"}) if deepseek_tools and settings.chat_media_enabled else frozenset(),
            budget=deepseek_budget,
            supports_tools=deepseek_tools,
            provider="deepseek" if deepseek_tools else None,
            supports_structured_output=deepseek_tools,
            count_tokens=deepseek_count,
            maintenance_budget=deepseek_maintenance,
            provider_context_tokens=1_048_576 if deepseek_tools else None,
            provider_output_tokens=393_216 if deepseek_tools else None,
            supports_rag_context=True,
            # 工具链不回传私有思考状态，因此请求使用 DeepSeek 的非思考协议。
            rag_model_settings={"extra_body": {"thinking": {"type": "disabled"}}}
            if deepseek_tools
            else None,
        ),
    ]
    key = settings.qw_llm_api_key.get_secret_value().strip()
    configured = (
        dashscope
        and bool(key)
        and key != "your_model_studio_key"
        and settings.chat_omni_model == OMNI_MODEL_ID
    )
    entries.append(
        ModelEntry(
            OMNI_MODEL_ID,
            OMNI_MODEL_ID,
            _model(
                OMNI_MODEL_ID,
                settings.qw_llm_api_key,
                settings.qw_llm_base_url,
                output_tokens=omni_budget.output_tokens,
                streaming=True,
                model_kwargs={"modalities": ["text"]},
            )
            if configured
            else None,
            frozenset({"image", "file", "audio", "video"})
            if configured and settings.chat_media_enabled
            else frozenset(),
            None
            if configured
            else "qwen3.8-omni-flash 未配置可用的百炼兼容端点、模型或凭据",
            budget=omni_budget,
            supports_rag_context=configured,
            count_tokens=(lambda text: dashscope_count(OMNI_MODEL_ID, text)) if configured else None,
            provider="dashscope" if configured else None,
            provider_context_tokens=1_000_000 if configured else None,
            provider_input_tokens=991_808 if configured else None,
            provider_output_tokens=131_072 if configured else None,
            # Omni 默认高强度思考会耗尽业务回答预算。仅 RAG 文本链路关闭思考。
            rag_model_settings={"reasoning_effort": "none"} if configured else None,
            media_unavailable_reason=(
                "当前服务未启用媒体输入，请在后端配置 CHAT_MEDIA_ENABLED=true。"
                if configured and not settings.chat_media_enabled
                else None
            ),
        )
    )
    return ModelRegistry(
        entries, summary_json_schema=qwen_verified and settings.summary_model_id == "qwen",
        summary_model_id=settings.summary_model_id
    )
