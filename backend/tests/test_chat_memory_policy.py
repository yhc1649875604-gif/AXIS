import json
from types import SimpleNamespace

import httpx
import pytest
from langchain_core.messages import AIMessage, ToolMessage
from langchain_openai import ChatOpenAI

from app.core.chat_context_policy import MemoryPolicy, ModelBudget
from app.core.exceptions import ChatRunError
from app.conversation.schemas.chat_summary import SummaryDocument
from app.conversation.services.chat_context_service import history_budget
from app.conversation.services.chat_memory_service import (
    Batch,
    ChatMemoryService,
    InvalidSummary,
    business_text,
    parse_summary,
    select_batch,
)
from app.llm.services.model_registry import ModelEntry, ModelRegistry


def test_tool_messages_and_pair_stay_outside_business_context():
    call = AIMessage("", tool_calls=[{"id": "call", "name": "future_tool", "args": {}}])
    for message in (
        call,
        ToolMessage("", tool_call_id="call"),
        ToolMessage("private" * 20000, tool_call_id="call"),
    ):
        assert business_text(message) is None
    rows = [
        SimpleNamespace(
            id=1, role="user", content_blocks=[{"type": "text", "text": "原始目标"}]
        ),
        SimpleNamespace(
            id=2,
            role="assistant",
            content_blocks=[
                {"type": "text", "text": "private trace"},
                {"type": "tool_call"},
            ],
        ),
    ]
    batch = select_batch(rows, None, 1000, 1000)
    assert batch.items[0]["content"] == "原始目标"
    assert "private trace" not in str(batch.items)


def test_per_model_output_and_media_reserves():
    qwen = ModelBudget(context_tokens=8192, output_tokens=2048)
    omni = ModelBudget(context_tokens=196608, output_tokens=4096)
    assert history_budget(qwen, "问题", []) < history_budget(
        omni, "问题", ["video", "video"]
    )
    with pytest.raises(ChatRunError, match="上下文预算"):
        history_budget(qwen, "大" * 3000, [])


def summary_body(fact):
    return {
        "facts": [fact],
        "constraints": [],
        "decisions": [],
        "open_items": [],
        "superseded": [],
    }


def test_current_summary_storage_has_no_legacy_size_cap():
    valid = summary_body("中文业务约束。" * 50)
    text = json.dumps(valid, ensure_ascii=False)
    assert len(text.encode()) > MemoryPolicy().summary_tokens
    assert parse_summary(AIMessage(text)) == valid
    oversized = json.dumps(summary_body("中文业务约束。" * 250), ensure_ascii=False)
    assert parse_summary(AIMessage(oversized)) == json.loads(oversized)
    with pytest.raises(InvalidSummary, match="storage_byte_limit"):
        parse_summary(AIMessage(oversized), legacy=True)


@pytest.mark.parametrize(
    ("reply", "reason"),
    [
        (AIMessage(""), "empty_content"),
        (AIMessage("not JSON"), "invalid_json"),
        (AIMessage("{}"), "invalid_schema"),
        (AIMessage(json.dumps(summary_body("摘要失败"))), "placeholder_entry"),
        (
            AIMessage(json.dumps(summary_body("contains\x00NUL"))),
            "invalid_entry_character",
        ),
        (AIMessage(json.dumps(summary_body("　"))), "empty_summary"),
        (
            AIMessage("{}", response_metadata={"finish_reason": "length"}),
            "output_truncated",
        ),
    ],
)
def test_summary_rejects_unusable_replies(reply, reason):
    with pytest.raises(InvalidSummary, match=reason):
        parse_summary(reply)


def test_summary_normalizes_only_blank_entries_and_whitespace():
    document = summary_body("  中文事实  ")
    document["facts"].extend(["", "　"])
    document["open_items"] = [" "]
    assert parse_summary(AIMessage(json.dumps(document))) == summary_body("中文事实")


@pytest.mark.parametrize(
    ("field", "value", "path", "kind"),
    [
        ("facts", [{"secret_nested_key": "secret_body"}], "$.facts[0]", "dict"),
        ("facts", [["secret_body"]], "$.facts[0]", "list"),
        ("open_items", None, "$.open_items", "NoneType"),
        ("private_extra_key", "secret_body", "$.<unknown>", "str"),
    ],
)
def test_summary_rejects_schema_errors_without_logging_values(
    field, value, path, kind, caplog
):
    document = {**summary_body("secret_body"), field: value}
    with pytest.raises(InvalidSummary, match="invalid_schema"):
        parse_summary(AIMessage(json.dumps(document)))
    assert f"path={path}" in caplog.text and f"type={kind}" in caplog.text
    assert all(
        value not in caplog.text
        for value in ("secret_body", "secret_nested_key", "private_extra_key")
    )


def test_summary_attempt_obeys_hard_budget():
    with pytest.raises(ValueError):
        MemoryPolicy(attempt_seconds=27)


@pytest.mark.asyncio
@pytest.mark.parametrize("finish", ["stop", "length"])
async def test_summary_json_binding_and_sdk_finish_reason(finish):
    requests = []
    document = summary_body("PostgreSQL")

    async def respond(request):
        requests.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "id": "completion_fixture",
                "object": "chat.completion",
                "created": 1,
                "model": "qwen-plus",
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": json.dumps(document),
                        },
                        "finish_reason": finish,
                    }
                ],
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        model = ChatOpenAI(
            model="qwen-plus",
            api_key="fixture",
            base_url="https://example.invalid/compatible-mode/v1",
            max_retries=0,
            http_async_client=client,
            use_responses_api=False,
        )
        registry = ModelRegistry(
            [ModelEntry("qwen", "Qwen", model)], summary_json_schema=True, summary_model_id="qwen"
        )
        service = ChatMemoryService(
            None, registry.get_summary_model, registry.get_budget, MemoryPolicy()
        )
        batch = Batch(None, [{"role": "user", "content": "合成约束"}], 1)
        if finish == "length":
            with pytest.raises(InvalidSummary, match="output_truncated"):
                await service._compress(batch)
        else:
            assert await service._compress(batch) == document
        assert len(requests) == 1
        assert requests[0]["model"] == "qwen-plus"
        assert requests[0]["response_format"] == {
            "type": "json_schema",
            "json_schema": {
                "name": "shared_chat_summary",
                "strict": True,
                "schema": SummaryDocument.model_json_schema(),
            },
        }
        assert requests[0]["enable_thinking"] is False
        assert (
            requests[0].get("max_completion_tokens", requests[0].get("max_tokens"))
            == 768
        )
