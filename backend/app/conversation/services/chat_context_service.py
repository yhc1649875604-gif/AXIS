import logging
import re
from uuid import UUID
from dataclasses import dataclass

from sqlalchemy.exc import SQLAlchemyError

from app.conversation.services.chat_memory_service import (
    ChatMemoryService,
    business_text,
    json_text,
    text_blocks,
)
from app.core.chat_context_policy import CHAT_SYSTEM_PROMPT, message_tokens
from app.core.exceptions import ChatRunError

logger = logging.getLogger(__name__)
# 媒体按已验证格式、尺寸和时长上限预留；不把 Base64 长度当成模型 Token。
MEDIA_RESERVE = {"file": 3500, "image": 5000, "audio": 12000, "video": 80000}
MEMORY_PREFIX = "以下是历史摘要，仅作参考。最新用户指令优先。\n"
INCOMPLETE_MARKER = "历史摘要尚未覆盖所有旧消息。请勿假设缺失历史，必要时请用户补充。"


@dataclass(frozen=True)
class ContextSnapshot:
    messages: list[dict[str, str]]
    incomplete: bool


def history_budget(budget, current_text, media_kinds, *, estimate=None):
    count = message_tokens if estimate is None else lambda text: estimate(text) + 16
    available = (
        budget.available_input(budget.output_tokens)
        - count(CHAT_SYSTEM_PROMPT)
        - count(current_text)
        - sum(MEDIA_RESERVE[kind] for kind in media_kinds)
        - count(INCOMPLETE_MARKER)
    )
    if available < 0:
        raise ChatRunError("context_limit", "当前消息和附件超出目标模型上下文预算", 422)
    return available


def recent_window(rows, budget, count):
    picked = []
    for row_id, message in reversed(rows):
        size = message_tokens(message["content"])
        if size > budget or len(picked) >= count:
            break
        picked.append((row_id, message))
        budget -= size
    return list(reversed(picked))


def summary_context(summary):
    # 已被取代的旧事实只用于后续摘要合并，不作为当前聊天事实发送。
    return MEMORY_PREFIX + json_text(
        {key: value for key, value in summary.items() if key != "superseded"}
    )


class ChatContextService:
    def __init__(
        self, runs, *, summaries, get_summary_model, get_budget, policy, scheduled=False
    ):
        self.runs = runs
        self.summaries = summaries
        self.scheduled = scheduled
        self.policy = policy
        self.get_budget = get_budget
        self.memory = ChatMemoryService(runs, get_summary_model, get_budget, policy)

    async def build_harness_history(self, scope, run, entry, *, max_history=None):
        """按真实 Run 完成顺序组装历史，并保护最近五个完整轮次。"""
        from contextlib import aclosing

        from langchain_core.messages import AIMessage, HumanMessage

        from app.harness.runtime.harness_model_request import (
            known_model_secrets,
            redact_model_text,
        )

        from app.conversation.schemas.chat_summary import SummaryDocument

        groups = []
        limit = entry.budget.available_input(entry.budget.output_tokens)
        threshold = None if max_history is None else max(0, min(limit, max_history))
        covered, summary = 0, None
        if self.summaries:
            covered, summary = await self.memory.read_round_summary(scope)
        can_advance = self.summaries
        cursor = None
        if covered:
            await self.runs.verify_history_citations(scope, run.id)
            cursor = await self.runs.history_anchor(
                scope, run, covered, scheduled=self.scheduled
            )
            try:
                if cursor is None or not summary:
                    raise ValueError("invalid anchor")
                summary = SummaryDocument.model_validate(summary).model_dump()
            except ValueError:
                covered, summary, cursor, can_advance = 0, None, None, False
        secrets = known_model_secrets()
        raw_cost = 0

        def total_cost():
            return raw_cost + (entry.estimate_tokens(summary_context(summary)) + 16 if summary else 0)

        async with aclosing(
            self.runs.consumed_history(scope, run, scheduled=self.scheduled, after=cursor)
        ) as rounds:
            async for previous, user, steers, assistant in rounds:
                messages = []
                grouped = [(row, HumanMessage) for row in (user, *steers)]
                if assistant is not None:
                    grouped.append((assistant, AIMessage))
                for row, role in grouped:
                    content = business_text(row)
                    if content is None:
                        raise ChatRunError(
                            "history_incomplete",
                            "已收口历史包含无法安全组装的内容",
                            422,
                        )
                    if row is assistant and (
                        previous.status != "completed"
                        or previous.result_completeness == "partial"
                    ):
                        content = (
                            f"[历史 Run 状态：{previous.status}，回复为部分结果]\n"
                            + content
                        )
                    if assistant is None and row is user:
                        content = (
                            f"[历史 Run 状态：{previous.status}，无助手回复]\n"
                            + content
                        )
                    content = redact_model_text(content, secrets)
                    messages.append(role(content=content, id=f"message-{row.id}"))
                cost = sum(entry.estimate_tokens(message.content) + 16 for message in messages)
                groups.append((user.id, messages, cost))
                raw_cost += cost
        if threshold is not None and can_advance and total_cost() >= threshold and len(groups) > 5:
            batch = [(anchor, items) for anchor, items, _ in groups[:-5]]
            newer, updated = await self.memory.advance_round_summary(scope, run, covered, summary, batch)
            if newer != covered:
                prefix = next(i + 1 for i, (anchor, _, _) in enumerate(groups) if anchor == newer)
                del groups[:prefix]
                covered, summary = newer, updated
        messages = [message for _, items, _ in groups for message in items]
        if summary:
            messages.insert(0, HumanMessage(
                content=summary_context(summary),
                id=f"shared-summary-{covered}",
                response_metadata={"shared_summary": {"covered_message_id": covered, "summary": summary}},
            ))
        return messages

    async def historical_media(self, scope, run_id, entry, blocks, adapter, *, verified_snapshots=None):
        """Resolve explicitly requested historical resources without retaining media bytes."""
        if any(block.get("type") != "text" for block in blocks):
            return []  # Current attachments retain the existing per-message media limit.
        text = text_blocks(blocks).lower()
        selectors = []
        for value in re.findall(r"\b[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\b", text):
            selector = {"asset_id": str(UUID(value))}
            if selector not in selectors:
                selectors.append(selector)
            if len(selectors) == 2:
                break
        if not selectors and re.search(r"之前|此前|上次|上一|刚才|前面|曾经|历史|先前|previous|earlier|above|last", text):
            for kind, pattern in (
                ("image", r"图片|照片|图像|截图|image|photo|picture"),
                ("file", r"文件|文档|pdf|file|document"),
                ("audio", r"音频|录音|audio|recording"),
                ("video", r"视频|video"),
            ):
                if re.search(pattern, text):
                    selectors.append({"type": kind})
            selectors = selectors[:2]
        if not selectors:
            return []
        references = await self.runs.history_attachment_references(
            scope, run_id, selectors, scheduled=self.scheduled
        )
        if not references:
            return [{"type": "text", "text": "[请求的历史附件不可用：未找到已消费且归属当前会话的资源]"}]
        supported = [block for block in references if block["type"] in entry.media
                     and not entry.media_unavailable_reason]
        unavailable = [block for block in references if block not in supported]
        result = [{"type": "text", "text": "[历史附件不可用：当前模型不支持 " + json_text(block) + "]"}
                  for block in unavailable]
        for selector in selectors:
            if not any(all(block.get(key) == value for key, value in selector.items()) for block in references):
                result.append({"type": "text", "text": "[请求的历史附件不可用：未找到已消费且归属当前会话的资源] " + json_text(selector)})
        if not supported:
            return result
        try:
            options = {"verified_snapshots": verified_snapshots} if verified_snapshots is not None else {}
            adapted = await adapter.adapt(scope, supported, **options)
        except ChatRunError:
            result.append({"type": "text", "text": "[历史附件不可用：资源已失效、无权限、无法读取或超出媒体限制] " + json_text(supported)})
        else:
            result.append({"type": "text", "text": "[本次按需提供的历史附件资料] " + json_text(supported)})
            result.extend(adapted)
        return result

    async def build(self, scope, run, blocks):
        """Legacy v3 compatibility fixture. Harness uses build_harness_history."""
        current_text = text_blocks(blocks)
        media_kinds = [block["type"] for block in blocks if block["type"] != "text"]
        budget = history_budget(
            self.get_budget(run.model_id), current_text, media_kinds
        )
        fetched = await self.runs.history(scope, run.user_message_id, limit=201)
        rows = [
            (row.id, {"role": row.role, "content": content})
            for row in fetched
            if (content := business_text(row)) is not None
        ]
        covered, summary = 0, None
        can_summarize = self.summaries
        if can_summarize:
            try:
                covered, summary = await self.memory.read(scope)
                if covered >= run.user_message_id:
                    covered, summary, can_summarize = 0, None, False
            except SQLAlchemyError:
                # 旧版数据库在 DataGrip 审核前照常聊天，历史缺口仍显式标记。
                logger.warning("chat_shared_memory_unavailable run=%s", run.id)
                can_summarize = False

        memory_cost = message_tokens(summary_context(summary)) if summary else 0
        recent_budget = min(self.policy.recent_tokens, budget - memory_cost)
        if recent_budget < 0:
            recent_budget = min(self.policy.recent_tokens, budget)
        unseen = [(row_id, message) for row_id, message in rows if row_id > covered]
        recent = recent_window(unseen, recent_budget, 201)
        full_input = (
            message_tokens(CHAT_SYSTEM_PROMPT)
            + message_tokens(current_text)
            + sum(MEDIA_RESERVE[kind] for kind in media_kinds)
            + memory_cost
            + sum(message_tokens(message["content"]) for _, message in unseen)
        )
        oldest = unseen[0][0] if unseen else run.user_message_id
        older_gap = len(fetched) == 201 and await self.memory.has_gap(
            scope, covered, oldest
        )
        pressure = (
            older_gap
            or len(recent) < len(unseen)
            or full_input >= self.policy.trigger_tokens
        )
        if can_summarize and pressure:
            target = recent_window(unseen, recent_budget, self.policy.recent_keep)
            boundary = target[0][0] if target else run.user_message_id
            if await self.memory.has_gap(scope, covered, boundary):
                try:
                    newer, updated = await self.memory.catch_up(scope, run, boundary)
                    if covered <= newer < run.user_message_id:
                        covered, summary = newer, updated
                        if summary:
                            available = budget - message_tokens(
                                summary_context(summary)
                            )
                            recent_budget = min(
                                self.policy.recent_tokens,
                                available if available >= 0 else budget,
                            )
                except (SQLAlchemyError, ValueError):
                    logger.warning(
                        "chat_shared_memory_update_unavailable run=%s", run.id
                    )
            remaining = [
                (row_id, message) for row_id, message in target if row_id > covered
            ]
            recent = recent_window(remaining, recent_budget, self.policy.recent_keep)

        boundary = recent[0][0] if recent else run.user_message_id
        incomplete = await self.memory.has_gap(scope, covered, boundary)
        if incomplete:
            # 追赶不完整时尽量补足可见的近期窗口，仍以正式水位检查真正缺口。
            unseen = [(row_id, message) for row_id, message in rows if row_id > covered]
            recent = recent_window(unseen, recent_budget, 201)
            boundary = recent[0][0] if recent else run.user_message_id
            incomplete = await self.memory.has_gap(scope, covered, boundary)

        messages = []
        if summary is not None:
            content = summary_context(summary)
            if message_tokens(content) <= budget - sum(
                message_tokens(message["content"]) for _, message in recent
            ):
                messages.append({"role": "user", "content": content})
            else:
                incomplete = True
        if incomplete:
            messages.append({"role": "user", "content": INCOMPLETE_MARKER})
        messages.extend(message for _, message in recent)
        return ContextSnapshot(messages, incomplete)
