from urllib.parse import urlparse

from langchain_openai import ChatOpenAI

from app.core.chat_context_policy import ModelBudget
from app.core.config import settings
from app.llm.services.deepseek_tokenizer import deepseek_token_counter
from app.llm.services.model_registry import ModelEntry, ModelRegistry


class DeepSeekChatCompletions(ChatOpenAI):
    def _get_request_payload(self, input_, *, stop=None, **kwargs):
        payload = super()._get_request_payload(input_, stop=stop, **kwargs)
        if "max_completion_tokens" in payload:
            payload["max_tokens"] = payload.pop("max_completion_tokens")
        return payload


def _effective_budget(budget: ModelBudget, *, context: int, output: int, input_limit: int | None = None) -> ModelBudget:
    effective_context = min(budget.context_tokens, context)
    return ModelBudget(
        context_tokens=effective_context,
        input_tokens=min(budget.input_tokens or effective_context, effective_context, input_limit or effective_context),
        output_tokens=min(budget.output_tokens, output),
        safety_tokens=budget.safety_tokens,
    )


def build_model_registry() -> ModelRegistry:
    endpoint = urlparse(settings.dp_llm_base_url)
    key = settings.dp_llm_api_key.strip()
    approved = (
        endpoint.scheme == "https"
        and endpoint.netloc == "api.deepseek.com"
        and not endpoint.query
        and not endpoint.fragment
        and endpoint.path.rstrip("/") in {"", "/v1"}
        and settings.dp_llm_model == "deepseek-v4-pro"
    )
    reason = None
    if not approved:
        reason = "DeepSeek 的服务地址或模型未通过配置核验。"
    elif not key or key == "your_deepseek_key":
        reason = "请在服务端配置 DeepSeek 密钥。"
    if reason:
        entry = ModelEntry("deepseek", "DeepSeek", None, unavailable_reason=reason)
    else:
        budget = _effective_budget(settings.chat_deepseek_budget, context=1_048_576, output=393_216)
        counter = maintenance = None
        if settings.deepseek_tokenizer_path is not None:
            counter = deepseek_token_counter(settings.deepseek_tokenizer_path)
            maintenance = _effective_budget(settings.memory_deepseek_budget, context=1_048_576, output=393_216)
        entry = ModelEntry(
            "deepseek", "DeepSeek",
            DeepSeekChatCompletions(
                model=settings.dp_llm_model, api_key=key, base_url=settings.dp_llm_base_url,
                timeout=90, max_retries=0, max_tokens=budget.output_tokens, use_responses_api=False,
            ),
            frozenset({"file"}) if settings.chat_media_enabled else frozenset(),
            media_unavailable_reason=None if settings.chat_media_enabled else (
                "当前服务未启用媒体输入，请在后端配置 CHAT_MEDIA_ENABLED=true。"
            ),
            budget=budget, supports_tools=True, provider="deepseek",
            supports_structured_output=True, count_tokens=counter, maintenance_budget=maintenance,
            provider_context_tokens=1_048_576, provider_output_tokens=393_216,
            supports_rag_context=True,
            # 工具链不回传私有思考状态。
            rag_model_settings={"extra_body": {"thinking": {"type": "disabled"}}},
        )
    return ModelRegistry([entry], summary_model_id=settings.summary_model_id)
