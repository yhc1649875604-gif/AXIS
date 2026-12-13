from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Literal

from langchain_core.language_models.chat_models import BaseChatModel

from app.core.asset_policy import MODEL_MEDIA_RULES
from app.core.chat_context_policy import SUMMARY_MODEL_ID, ModelBudget
from app.core.exceptions import ChatRunError
from app.conversation.schemas.chat_summary import SummaryDocument

OMNI_MODEL_ID = "qwen3.8-omni-flash"


@dataclass(frozen=True)
class ModelEntry:
    model_id: str
    display_name: str
    model: BaseChatModel | None
    media: frozenset[str] = frozenset()
    unavailable_reason: str | None = None
    media_unavailable_reason: str | None = None
    budget: ModelBudget = ModelBudget()
    supports_tools: bool = False
    supports_rag_context: bool = False
    rag_model_settings: dict | None = None
    provider: Literal["dashscope", "deepseek"] | None = None
    supports_structured_output: bool = False
    count_tokens: Callable[[str], int] | None = None
    maintenance_budget: ModelBudget | None = None
    provider_context_tokens: int | None = None
    provider_input_tokens: int | None = None
    provider_output_tokens: int | None = None

    def with_purpose_output(self, requested: int | None = None):
        upper = self.provider_output_tokens or self.budget.output_tokens
        feasible = self.budget.context_tokens - self.budget.safety_tokens - 257
        output = min(requested if requested is not None else upper, upper, feasible)
        return replace(self, budget=self.budget.model_copy(update={"output_tokens": output}))

    def estimate_tokens(self, text: str) -> int:
        if self.count_tokens is not None:
            return self.count_tokens(text)
        # Upper bound for the registered byte-level models without a local vocabulary.
        return len(text.encode("utf-8"))


class ModelRegistry:
    def __init__(self, entries: list[ModelEntry], *, summary_json_schema: bool = False, summary_model_id: str = SUMMARY_MODEL_ID):
        self._models = {entry.model_id: entry for entry in entries}
        self._summary_json_schema = summary_json_schema
        self.summary_model_id = summary_model_id

        if len(self._models) != len(entries):
            raise ValueError("存在重复的模型标识")

    def list_models(self) -> list[dict]:
        return [
            {
                "id": entry.model_id,
                "name": entry.display_name,
                "media": sorted(entry.media),
                "media_mime_types": {
                    kind: sorted(MODEL_MEDIA_RULES[kind][0])
                    for kind in sorted(entry.media)
                },
                "provider": entry.provider,
                "context_sent_to_provider": entry.provider is not None,
                "harness_available": entry.model is not None
                and entry.provider is not None,
                "input_modalities": ["text", *sorted(entry.media)]
                if entry.model is not None
                else [],
                "output_modalities": ["text"] if entry.model is not None else [],
                "available": entry.model is not None,
                "supports_tools": entry.supports_tools and entry.model is not None,
                "supports_rag_context": entry.supports_rag_context
                and entry.model is not None,
                "unavailable_reason": entry.unavailable_reason,
                "media_unavailable_reason": entry.media_unavailable_reason,
            }
            for entry in self._models.values()
        ]

    @property
    def has_media_models(self) -> bool:
        return any(
            entry.model is not None and entry.media for entry in self._models.values()
        )

    def get_entry(self, model_id: str) -> ModelEntry:
        entry = self._models.get(model_id)

        if entry is None:
            raise ValueError("不支持的模型")

        return entry

    def get_budget(self, model_id: str) -> ModelBudget:
        return self.get_entry(model_id).budget

    def get_model(self, model_id: str) -> BaseChatModel:
        entry = self.get_entry(model_id)
        if entry.model is None:
            raise ChatRunError(
                "model_unavailable", entry.unavailable_reason or "当前模型不可用", 422
            )
        return entry.model

    def get_summary_model(self):
        entry = self.get_entry(self.summary_model_id)
        model = self.get_model(entry.model_id)
        if self._summary_json_schema:
            return model.bind(
                response_format={
                    "type": "json_schema",
                    "json_schema": {
                        "name": "shared_chat_summary",
                        "strict": True,
                        "schema": SummaryDocument.model_json_schema(),
                    },
                },
                extra_body={"enable_thinking": False},
            )
        return model
