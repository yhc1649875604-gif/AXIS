"""P1 模型调用。业务输出与实际用量经台账提交后才可消费。"""

import json
import re
import time
from dataclasses import replace
from contextlib import aclosing

from httpx import TimeoutException, TransportError
from langchain_core.messages import AIMessage, message_chunk_to_message
from langsmith import tracing_context
from openai import APIConnectionError, APITimeoutError, BadRequestError, LengthFinishReasonError, RateLimitError

from app.core.exceptions import ChatRunError
from app.harness.runtime.reply_channels import ANSWER, COMPOSE, PROGRESS, answer_prefix, progress_sentence, public_answer
from app.core.chat_context_policy import compression_trigger
from app.harness.runtime.harness_model_request import (
    known_model_secrets,
    prepare_model_request,
    sanitize_reference,
)
from app.conversation.services.agent_output_mapper import (
    OUTPUT_BYTES_LIMIT,
    output_was_truncated,
    raw_public_text,
    visible_text,
)
from app.harness.services.harness_events import note_observation_failure
from app.harness.services.harness_preview import PREVIEW_BYTES, PREVIEW_POLL
from app.harness.services.run_execution_service import (
    ExecutionOutcome,
    ExecutionRequest,
    RunExecutionService,
)


def model_usage(reply):
    counts = reply.usage_metadata or {}
    usage = counts.get('input_tokens'), counts.get('output_tokens')
    return usage if all(type(n) is int and 0 <= n <= 2**31 - 1 for n in usage) else None


async def invoke_prepared(entry, prepared, timeout):
    if entry.model.max_retries != 0:
        raise ChatRunError('sdk_retry_not_disabled', '必须关闭客户端自动重试')
    with tracing_context(enabled=False):
        return await entry.model.ainvoke(prepared.messages, **prepared.options, timeout=timeout)


async def invoke_harness_model(
    ledger: RunExecutionService,
    scope,
    run_id: int,
    generation: int,
    turn_id: str,
    entry,
    messages,
    *,
    tools=(),
    response_format=None,
    max_output=None,
    check_access=None,
    record_tool_budget=False,
    auxiliary=False,
    timeout_seconds=None,
    stream_preview=True,
    withhold_answer=False,
    private_refs=(),
    media_snapshots=(),
    compact_at_capacity=False,
    summary_output_needed=None,
    compose_source=None,
) -> AIMessage:
    secrets = known_model_secrets()
    request = ExecutionRequest(scope, run_id, generation, "model", turn_id,
                               entry.model.model_name if auxiliary else entry.model_id,
                               auxiliary_model=auxiliary, reserved_tokens=1, local_model_delivery=True)
    if summary_output_needed is not None:
        allowance, replay = await ledger.remaining_summary_tokens(request)
        max_output = min(summary_output_needed, entry.budget.output_tokens, allowance)
        while max_output > 0:
            prepared = prepare_model_request(entry, messages, response_format=response_format,
                                             max_output=max_output, secrets=secrets, measure_only=True)
            excess = max(-prepared.remaining_input, prepared.estimated_input + max_output - allowance)
            if excess <= 0:
                break
            if prepared.estimated_input > entry.budget.available_input(1):
                raise ChatRunError("context_limit", "摘要模型无法容纳这一批完整内容")
            # The serialized numeric provider parameter can alter the exact input
            # estimate. Recheck after lowering the request's output budget.
            max_output -= excess
        else:
            raise ChatRunError("execution_budget_exhausted", "摘要输入后无剩余模型预算")
    elif max_output is None and response_format is None and not auxiliary and entry.provider_output_tokens is not None:
        allowance, replay = await ledger.remaining_summary_tokens(request)
        entry = entry.with_purpose_output()
        max_output = entry.budget.output_tokens
        while max_output > 0:
            prepared = prepare_model_request(entry, messages, tools=tools, max_output=max_output,
                                             secrets=secrets, measure_only=True)
            excess = max(-prepared.remaining_input, prepared.estimated_input + max_output - allowance)
            if excess <= 0:
                break
            if prepared.estimated_input > entry.budget.available_input(1):
                raise ChatRunError("context_limit", "所选模型无法容纳完整输入")
            max_output -= excess
        else:
            raise ChatRunError("execution_budget_exhausted", "本轮输入后无剩余模型额度")
    else:
        replay = False
        prepared = prepare_model_request(entry, messages, tools=tools, response_format=response_format,
                                         max_output=max_output, secrets=secrets)
    if compact_at_capacity and prepared.estimated_input >= compression_trigger(prepared.input_limit):
        raise ChatRunError("context_pressure", "完整请求已达到 90% 主动压缩阈值")
    request = replace(request, reserved_tokens=(allowance if replay else prepared.estimated_input + prepared.max_output))

    async def invoke(execution):
        if check_access is not None:
            try:
                await check_access()
            except ChatRunError as exc:
                return ExecutionOutcome("not_started", code=exc.code)
        if entry.model.max_retries != 0:
            return ExecutionOutcome("not_started", code="sdk_retry_not_disabled")
        try:
            with tracing_context(enabled=False):
                preview = (
                    ledger.events.preview
                    if stream_preview and not withhold_answer and ledger.events is not None and ledger.require_worker
                    else None
                )
                if preview is None or response_format is not None:
                    reply = await invoke_prepared(entry, prepared, timeout_seconds or ledger.limits.model_seconds)
                else:
                    reply = await _stream_reply(entry, prepared, ledger, execution, preview, secrets, private_refs)
        except LengthFinishReasonError:
            return ExecutionOutcome("failed", code="model_output_truncated")
        except (APITimeoutError, TimeoutException):
            return ExecutionOutcome('failed', code='model_delivery_timeout')
        except (APIConnectionError, TransportError, EmptyModelStream):
            # The local response iterator has unwound. No tool calls from this
            # unfinished answer can be dispatched. Usage remains reserved.
            return ExecutionOutcome('failed', code='model_delivery_interrupted')
        except OutputTooLarge:
            return ExecutionOutcome("failed", code="model_stream_limit")
        except BadRequestError as exc:
            if exc.code in {"context_length_exceeded", "context_length_error"}:
                return ExecutionOutcome("failed", code="context_limit")
            return ExecutionOutcome("failed", code="model_request_rejected")
        except RateLimitError:
            # 已收到明确拒绝。没有可信 usage 时，保守结算已发送请求。
            return ExecutionOutcome("failed", code="model_rate_limited" if compose_source else "safe_retry")
        usage = model_usage(reply)
        if summary_output_needed is not None and reply.response_metadata.get("finish_reason") != "stop":
            return ExecutionOutcome("failed", code="model_completion_unconfirmed", usage=usage)
        # 只保留供下一个模型/工具节点消费的必要内容，供应商附带信息与推理正文不进入 State。
        if output_was_truncated(reply):
            # Incomplete structured calls cannot cause side effects. Keep the
            # provider's unambiguously public text for partial finalization.
            reply = reply.model_copy(update={"tool_calls": [], "invalid_tool_calls": []})
        ids = [call.get("id") for call in reply.tool_calls]
        if (
            reply.invalid_tool_calls
            or any(not key or len(key) > 256 for key in ids)
            or len(set(ids)) != len(ids)
        ):
            return ExecutionOutcome(
                "failed", code="invalid_model_tool_calls", usage=usage
            )
        if any(
            block["type"] in {"image", "audio", "video", "file"}
            for block in reply.content_blocks
        ):
            return ExecutionOutcome(
                "failed", code="unsupported_model_output", usage=usage
            )
        content = visible_text(raw_public_text(reply))
        display = {}
        if stream_preview and not auxiliary and response_format is None:
            value = content.lstrip()
            if reply.tool_calls:
                # Once the answer channel is chosen, later tool chunks must never dispatch.
                if compose_source or not tools or value.startswith((ANSWER, COMPOSE)):
                    return ExecutionOutcome('failed', code='mixed_answer_and_tools', usage=usage)
                sentence = progress_sentence(value)
                if sentence:
                    display['progress'] = sentence
                content = ''
            elif withhold_answer:
                # No preview or recoverable partial reply before the folder is verified.
                content = ''
            elif value.strip() == COMPOSE and tools and not compose_source:
                display['compose'] = True
                content = ''
            elif value.startswith(PROGRESS):
                return ExecutionOutcome('failed', code='model_completion_unconfirmed', usage=usage)
            else:
                content = value[len(ANSWER):].lstrip() if value.startswith(ANSWER) else content
                content = _hide_route_ids(public_answer(content), private_refs)
                display['phase'] = 'answer'
            if compose_source:
                display['compose_source'] = compose_source
        result = {
            **display,
            "content": sanitize_reference(content, secrets),
            "tool_calls": reply.tool_calls,
            "finish_reason": reply.response_metadata.get("finish_reason"),
            **({"media_snapshots": media_snapshots} if media_snapshots else {}),
        }
        encoded = json.dumps(result, ensure_ascii=False, allow_nan=False)
        if any(
            json.dumps(secret, ensure_ascii=False)[1:-1] in encoded
            for secret in secrets
        ):
            return ExecutionOutcome("failed", code="unsafe_model_result", usage=usage)
        if summary_output_needed is None:
            text = result["content"].encode()
            if len(text) > OUTPUT_BYTES_LIMIT or len(json.dumps(result["tool_calls"], ensure_ascii=False).encode()) > OUTPUT_BYTES_LIMIT:
                result.update(content=text[:OUTPUT_BYTES_LIMIT].decode(errors="ignore"), tool_calls=[], finish_reason="length")
        return ExecutionOutcome("succeeded", result=result, usage=usage)

    row = await ledger.execute(request, invoke, **({"timeout_seconds": timeout_seconds} if timeout_seconds else {}))
    if row.status != "succeeded":
        raise ChatRunError(
            row.error_code or "execution_in_flight", "模型调用没有可确认的结果"
        )
    if check_access is not None:
        await check_access()
    response_metadata = {"finish_reason": row.result["finish_reason"]}
    if compose_source and row.result.get('compose_source') != compose_source:
        raise ChatRunError('model_completion_unconfirmed', '答复依据发生变化，不能复用旧回复')
    if row.result.get('compose'):
        response_metadata['compose'] = True
    if record_tool_budget and row.result["tool_calls"]:
        # Charge the actual assistant tool call group and reserve space for tool message framing.
        group = json.dumps({"content": row.result["content"], "tool_calls": row.result["tool_calls"]}, ensure_ascii=False)
        count = len(row.result["tool_calls"])
        billed_input = getattr(row, "actual_input_tokens", None)
        unaccounted = max(0, billed_input - prepared.estimated_input) if type(billed_input) is int else 0
        remaining = prepared.remaining_input - unaccounted - entry.estimate_tokens(group) - 64 * (count + 1)
        response_metadata["tool_result_budget"] = max(0, remaining // count)
    return AIMessage(
        id=str(row.execution_id),
        content=row.result["content"],
        tool_calls=row.result["tool_calls"],
        response_metadata=response_metadata,
    )


class OutputTooLarge(Exception):
    pass


class EmptyModelStream(Exception):
    pass


def _hide_route_ids(text, private_refs, *, streaming=False):
    if not private_refs:
        return text
    for ref in private_refs:
        text = re.sub(re.escape(ref), '[内部编号]', text, flags=re.I)

    # The model sometimes abbreviates a grant as the first UUID group + “-…”.
    def redact(match):
        if not any(ref.startswith(match[1].lower()) for ref in private_refs):
            return match[0]
        if match[2] in ('.', '..'):
            return '' if streaming else match[0]  # A split ellipsis or a filename.
        return '[内部编号]'

    return re.sub(r'([0-9a-f]{8}(?:-[0-9a-f-]{0,26})?)(…|\.{3}|\.{1,2}\Z)', redact, text, flags=re.I)


def public_preview(text, secrets, private_refs=()):
    # Hold back a possible split secret before exposing any prefix of it.
    public = _hide_route_ids(sanitize_reference(visible_text(text, final=False), secrets), private_refs, streaming=True)
    minimum = len(public)
    for secret in (*secrets, *private_refs):
        tail = public[-len(secret):].lower() if secret in private_refs else public
        for length in range(min(len(secret) - 1, len(public)), 0, -1):
            if tail.endswith(secret[:length]):
                minimum = min(minimum, len(public) - length)
                break
    return public[:minimum].encode()[:PREVIEW_BYTES].decode(errors="ignore")


async def _stream_reply(entry, prepared, ledger, execution, preview, secrets, private_refs=()):
    combined = None
    public = ""
    draft = ""
    next_batch = 0.0
    size = 0
    try:
        async with aclosing(
            entry.model.astream(
                prepared.messages,
                **prepared.options,
                stream_usage=True,
                timeout=ledger.limits.model_seconds,
            )
        ) as stream:
            async for chunk in stream:
                text = raw_public_text(chunk)
                size += len(json.dumps(chunk.content, ensure_ascii=False).encode())
                size += len(
                    json.dumps(chunk.tool_call_chunks, ensure_ascii=False).encode()
                )
                if size > OUTPUT_BYTES_LIMIT * 2:
                    return AIMessage(content=visible_text(public), response_metadata={"finish_reason": "length"})
                combined = chunk if combined is None else combined + chunk
                if text and len(public) < OUTPUT_BYTES_LIMIT:
                    public += text
                now = time.monotonic()
                if not text or now < next_batch:
                    continue
                value = answer_prefix(public_preview(public, secrets, private_refs), bool(prepared.options.get('tools')))
                next_batch = now + PREVIEW_POLL
                if value and value != draft:
                    try:
                        preview.publish(execution, value)
                    except OSError:
                        note_observation_failure()
                        # Continue the same provider operation without preview.
                        next_batch = float("inf")
                    draft = value
        if combined is None:
            raise EmptyModelStream
        return message_chunk_to_message(combined)
    finally:
        try:
            preview.clear(execution.run_id)
        except OSError:
            note_observation_failure()
