from datetime import timedelta

from app.conversation.services.agent_output_mapper import REPLY_PAGE_BYTES, visible_text
from typing import TYPE_CHECKING, Literal
from uuid import UUID

from sqlalchemy import func, select, tuple_, union_all
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.conversation.models.message import Message
from app.conversation.repositories.conversation_repository import require_owner
from app.conversation.repositories.message_repository import create_message
from app.core.agent_run_state import AgentRunStatus as Status
from app.core.agent_run_state import RunProtocol
from app.core.exceptions import ChatRunError
from app.harness.models.agent_run import AgentRun
from app.harness.models.approval import Approval
from app.harness.models.run_request import RunRequest
from app.harness.models.run_execution import RunExecution
from app.harness.repositories import agent_run_repository as repo
from app.harness.repositories.agent_run_repository import RunScope
from app.harness.schemas.chat_response import AgentChatResponse
from app.harness.services.chat_request_fingerprint import build_chat_request_fingerprint, with_default_rag_scope
from app.harness.services.run_execution_service import RECEIPT_WINDOW, tree_executions
from app.rag.services.rag_citation_service import (
    allowed_citation_targets,
    project_citations,
    public_content_blocks,
    stored_citations,
)

if TYPE_CHECKING:
    from app.harness.services.harness_events import HarnessEvents


async def latest_public_reply(db: AsyncSession, run: AgentRun) -> tuple[str, str] | None:
    # A sealed provider response can be recovered independently of tool side effects.
    row = await db.scalar(select(RunExecution).where(
        RunExecution.run_id == run.id, RunExecution.kind == "model",
        RunExecution.operation == run.model_id, RunExecution.run_generation == run.generation,
    ).order_by(RunExecution.created_at.desc(), RunExecution.attempt.desc()).limit(1))
    result = row.result if row is not None and row.status == "succeeded" else None
    if not result or result.get("tool_calls") or not isinstance(result.get("content"), str):
        return None
    from app.harness.runtime.harness_model_request import known_model_secrets, sanitize_reference

    from app.harness.runtime.reply_channels import public_answer

    text = sanitize_reference(public_answer(visible_text(result["content"])), known_model_secrets())
    return (str(row.execution_id), text) if text.strip() else None


async def view(db: AsyncSession, run: AgentRun, *, page_long_reply: bool = False) -> AgentChatResponse:
    blocks = []
    if run.assistant_message_id is not None:
        blocks = await db.scalar(
            select(Message.content_blocks).where(
                Message.id == run.assistant_message_id,
                Message.conversation_id == run.conversation_id,
                Message.role == "assistant",
            )
        )
        if blocks is None:
            raise RuntimeError("已提交 Run 缺少对应的 Assistant 消息")
    citations = stored_citations(blocks)
    allowed = await allowed_citation_targets(db, run.user_id, citations)
    active = run.status in repo.ACTIVE_STATES
    blocked = active and run.error_code == "execution_reconciliation_required"
    desktop_check, seconds = False, 0
    if blocked:
        desktop, last, now = (await db.execute(tree_executions(run.id).with_only_columns(
            func.bool_or((RunExecution.operation == 'project_file') & (RunExecution.status == 'unknown')),
            func.max(func.coalesce(RunExecution.finished_at, RunExecution.started_at)), func.clock_timestamp(),
        ))).one()
        desktop_check = bool(desktop)
        # Bound status reads by the actual execution timestamp, not page load or heartbeat.
        if last:
            seconds = max(0, int((last + RECEIPT_WINDOW - now).total_seconds()))
        else:
            # The receipt was settled between polls. Allow the next Worker pass
            # to finish the control or re-enter the existing checkpoint.
            seconds = 8
    cancellation_pending = active and bool(await db.scalar(select(
        select(RunRequest.id).where(RunRequest.run_id == run.id, RunRequest.kind == "cancel",
                                    RunRequest.status == "pending").exists()
    )))
    public = public_content_blocks(blocks)
    paged = (page_long_reply and all(block.get("type") == "text" for block in public)
             and sum(len(block["text"].encode()) for block in public) > REPLY_PAGE_BYTES)
    return AgentChatResponse(
        conversation_id=run.conversation_id,
        run_id=run.id,
        client_request_id=run.client_request_id,
        user_message_id=run.user_message_id,
        assistant_message_id=run.assistant_message_id,
        status=Status(run.status),
        result_completeness=run.result_completeness,
        error_code=run.error_code,
        cancellation_pending=cancellation_pending,
        desktop_check=desktop_check,
        check_window_seconds=seconds,
        recoverable_reply=blocked and run.assistant_message_id is None,
        content_blocks=[] if paged else public,
        reply_paged=paged,
        citations=project_citations(citations, allowed),
    )


class AgentRunService:
    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        events: "HarnessEvents | None" = None,
    ):
        self.sessions = sessions
        self.events = events

    async def query(
        self,
        scope: RunScope,
        *,
        run_id: int | None = None,
        request_id: UUID | None = None,
        page_long_reply: bool = False,
    ) -> AgentChatResponse:
        async with self.sessions.begin() as db:
            await require_owner(db, scope, lock=True)
            run = await repo.get_run(db, scope, run_id=run_id, request_id=request_id)
            if run is None:
                raise ChatRunError("run_not_found", "执行记录不存在", 404)
            return await view(db, run, page_long_reply=page_long_reply)

    async def reply_page(self, scope: RunScope, run_id: int, offset: int, version: str | None):
        async with self.sessions.begin() as db:
            await require_owner(db, scope, lock=True)
            run = await repo.get_run(db, scope, run_id=run_id)
            if run is None:
                raise ChatRunError("run_not_found", "执行记录不存在", 404)
            if run.assistant_message_id is not None or run.error_code != "execution_reconciliation_required":
                return {"text": "", "next_offset": None, "version": None}
            saved = await latest_public_reply(db, run)
            if saved is None:
                return {"text": "", "next_offset": None, "version": None}
            identity, text = saved
            if version is not None and version != identity:
                raise ChatRunError("reply_changed", "回复已更新，请重新读取", 409)
            raw = text.encode()
            if offset > len(raw) or (offset < len(raw) and raw[offset] & 0xC0 == 0x80):
                raise ChatRunError("invalid_reply_cursor", "回复读取位置无效", 422)
            text = raw[offset:offset + REPLY_PAGE_BYTES].decode(errors="ignore")
            end = offset + len(text.encode())
            return {"text": text, "next_offset": end if end < len(raw) else None, "version": identity}

    async def active_harness_run(self, scope: RunScope) -> AgentChatResponse | None:
        async with self.sessions.begin() as db:
            await require_owner(db, scope, lock=True)
            run = await db.scalar(select(AgentRun).where(
                *scope.predicates(), AgentRun.parent_run_id.is_(None),
                AgentRun.protocol_version == RunProtocol.HARNESS,
                AgentRun.status.in_(repo.ACTIVE_STATES),
            ))
            return await view(db, run) if run is not None else None

    async def _replay(self, db, run, request):
        if run.rag_scope is not None:
            if run.rag_scope.get("mode") != "auto":
                raise ChatRunError(
                    "legacy_rag_scope_not_resumable",
                    "旧版知识库范围 Run 不能续跑，请发起新任务。",
                    409,
                )
            request = with_default_rag_scope(request)
        fingerprint = build_chat_request_fingerprint(request, model_id=run.model_id)
        if (
            (request.model_id is not None and request.model_id != run.model_id)
            or run.fingerprint_version != (2 if hasattr(request, "rag_scope") else 1)
            or run.request_fingerprint != fingerprint
        ):
            raise ChatRunError("request_conflict", "同一请求 ID 已用于其他内容或模型")
        return await view(db, run), None

    async def claim(
        self,
        scope: RunScope,
        run_id: int,
        lease: timedelta,
        *,
        protocol: RunProtocol = RunProtocol.LEGACY,
    ) -> AgentRun | None:
        async with self.sessions.begin() as db:
            await require_owner(db, scope, lock=True)
            run = await repo.claim_run(db, scope, run_id, lease, protocol=protocol)
            if self.events and run is not None and protocol == RunProtocol.HARNESS:
                await self.events.observe(db, scope, run.id, run.generation)
            return run

    async def complete(
        self,
        scope: RunScope,
        run_id: int,
        generation: int,
        blocks: list[dict],
        *,
        protocol: RunProtocol = RunProtocol.LEGACY,
        target: Status = Status.COMPLETED,
        result_completeness: Literal["complete", "partial"] | None = None,
        error_code: str | None = None,
        guard=None,
    ):
        if protocol == RunProtocol.HARNESS and result_completeness not in (
            "complete",
            "partial",
        ):
            raise ValueError("Harness 回复必须显式指定结果完整性")
        if target != Status.COMPLETED and (
            protocol != RunProtocol.HARNESS
            or target not in (Status.FAILED, Status.CANCELLED, Status.TIMED_OUT)
            or result_completeness != "partial"
        ):
            raise ValueError("非成功回复只能保存真实的 Harness 部分结果")
        # 事务 B。完成、停止和回收只能有一个胜者。
        async with self.sessions.begin() as db:
            await require_owner(db, scope, lock=True)
            run = await repo.get_run(db, scope, run_id=run_id, lock=True)
            if run is None:
                raise ChatRunError("run_not_found", "执行记录不存在", 404)
            if (
                run.protocol_version != protocol
                or run.status != Status.RUNNING
                or run.generation != generation
            ):
                return await view(db, run)
            if guard is not None:
                await guard(db, run)
            citations = stored_citations(blocks)
            if citations:
                authorized = await allowed_citation_targets(
                    db, scope.user_id, citations
                )
                if any(item.identity not in authorized for item in citations):
                    raise ChatRunError(
                        "tool_access_revoked", "知识库引用所属权限已失效"
                    )
            message = await create_message(
                db,
                user_id=scope.user_id,
                conversation_id=scope.conversation_id,
                role="assistant",
                content_blocks=blocks,
            )
            saved = await repo.finish_run(
                db,
                scope,
                run_id,
                current=Status.RUNNING,
                generation=generation,
                target=target,
                assistant_message_id=message.id,
                error_code=error_code,
                protocol=protocol,
                result_completeness=result_completeness,
                require_lease=True,
            )
            if saved is None:
                raise ChatRunError("lease_expired", "执行资格已失效")
            if self.events and protocol == RunProtocol.HARNESS:
                await self.events.observe(db, scope, saved.id, generation)
            return await view(db, saved)

    @staticmethod
    async def check_history_citations(db, user_id, messages):
        from app.rag.schemas.citation import CITATION_BLOCK_TYPE

        citations = []
        for message in messages:
            if message.role != "assistant" or not any(
                block.get("type") == CITATION_BLOCK_TYPE for block in message.content_blocks
            ):
                continue
            proof = stored_citations(message.content_blocks)
            if not proof:
                raise ChatRunError("history_source_unavailable", "历史引用无法核验，请开启新会话", 422)
            citations.extend(proof)
        if citations:
            allowed = await allowed_citation_targets(db, user_id, citations)
            if any(item.identity not in allowed for item in citations):
                raise ChatRunError("history_source_unavailable", "历史引用已失效，请开启新会话", 422)

    @staticmethod
    def settled_rounds(scope, current):
        return select(AgentRun).where(
            *scope.predicates(),
            AgentRun.parent_run_id.is_(None),
            AgentRun.id != current.id,
            AgentRun.generation > 0,
            AgentRun.finished_at <= current.created_at,
        )

    async def verify_history_citations(self, scope, run_id):
        from app.rag.schemas.citation import CITATION_BLOCK_TYPE

        cursor = 0
        while True:
            async with self.sessions.begin() as db:
                await require_owner(db, scope)
                current = await repo.get_run(db, scope, run_id=run_id)
                if current is None:
                    raise ChatRunError("run_not_found", "执行记录不存在", 404)
                ids = self.settled_rounds(scope, current).with_only_columns(AgentRun.assistant_message_id)
                # Message ID is only a pagination key for authorization checks, not a round order.
                messages = (await db.scalars(select(Message).where(
                    Message.conversation_id == scope.conversation_id,
                    Message.id.in_(ids), Message.role == "assistant", Message.id > cursor,
                    Message.content_blocks.contains([{"type": CITATION_BLOCK_TYPE}]),
                ).order_by(Message.id).limit(32))).all()
                if not messages:
                    return
                await self.check_history_citations(db, scope.user_id, messages)
                cursor = messages[-1].id

    async def history_anchor(self, scope, current, covered, *, scheduled=False):
        """Resolve a v4 anchor and ensure it precedes the five protected rounds."""
        async with self.sessions.begin() as db:
            await require_owner(db, scope)
            authorized = await repo.get_run(db, scope, run_id=current.id)
            if authorized is None:
                raise ChatRunError("run_not_found", "执行记录不存在", 404)
            eligible = self.settled_rounds(scope, authorized)
            if not scheduled:
                eligible = eligible.where(AgentRun.assistant_message_id.is_not(None))
            protected = (await db.scalars(eligible.order_by(
                AgentRun.finished_at.desc(), AgentRun.id.desc()
            ).limit(5))).all()
            anchor = await db.scalar(eligible.where(AgentRun.user_message_id == covered))
            if anchor is None or len(protected) < 5:
                return None
            cursor = (anchor.finished_at, anchor.id)
            boundary = (protected[-1].finished_at, protected[-1].id)
            return cursor if cursor < boundary else None

    async def history_attachment_references(self, scope, run_id, selectors, *, scheduled=False):
        """Find requested source blocks from consumed history, including summarized rounds."""
        async with self.sessions.begin() as db:
            await require_owner(db, scope)
            current = await repo.get_run(db, scope, run_id=run_id)
            if current is None:
                raise ChatRunError("run_not_found", "执行记录不存在", 404)
            eligible = self.settled_rounds(scope, current)
            if not scheduled:
                eligible = eligible.where(AgentRun.assistant_message_id.is_not(None))
            settled = eligible.subquery()
            history = select(
                settled.c.user_message_id.label("message_id"),
                settled.c.finished_at, settled.c.id.label("run_id"),
                settled.c.created_at.label("consumed_at"),
            )
            if scheduled:
                history = union_all(history, select(
                    RunRequest.message_id, settled.c.finished_at, settled.c.id,
                    RunRequest.resolved_at,
                ).join(settled, settled.c.id == RunRequest.run_id).where(
                    RunRequest.user_id == scope.user_id,
                    RunRequest.conversation_id == scope.conversation_id,
                    RunRequest.kind == "steer", RunRequest.status == "applied",
                ), select(
                    Approval.input_message_id, settled.c.finished_at, settled.c.id,
                    Approval.consumed_at,
                ).join(settled, settled.c.id == Approval.run_id).where(
                    Approval.user_id == scope.user_id,
                    Approval.source_conversation_id == scope.conversation_id,
                    Approval.status == "provided", Approval.consumed_at.is_not(None),
                    Approval.input_message_id.is_not(None),
                ))
            history = history.subquery()
            selected = []
            for selector in selectors:
                blocks = (await db.scalars(
                    select(Message.content_blocks).join(history, history.c.message_id == Message.id)
                    .where(Message.conversation_id == scope.conversation_id,
                           Message.role == "user", Message.content_blocks.contains([selector]))
                    .order_by(history.c.finished_at.desc(), history.c.run_id.desc(),
                              history.c.consumed_at.desc(), history.c.message_id.desc()).limit(2)
                )).all()
                for block in (item for row in blocks for item in row):
                    if (block.get("type") in {"image", "audio", "video", "file"}
                        and all(block.get(key) == value for key, value in selector.items())
                        and block not in selected):
                        selected.append(block)
                        break
                if len(selected) == 2:
                    break
            return selected

    async def consumed_history(self, scope, current: AgentRun, *, scheduled=False, after=None):
        """Read bounded batches in execution order, closing each read transaction before yielding."""
        cursor = after
        while True:
            async with self.sessions.begin() as db:
                await require_owner(db, scope)
                authorized = await repo.get_run(db, scope, run_id=current.id)
                if authorized is None:
                    raise ChatRunError("run_not_found", "执行记录不存在", 404)
                ordering = tuple_(AgentRun.finished_at, AgentRun.id)
                eligible = self.settled_rounds(scope, authorized)
                if not scheduled:
                    eligible = eligible.where(AgentRun.assistant_message_id.is_not(None))
                if cursor is not None:
                    eligible = eligible.where(ordering > cursor)
                runs = (await db.scalars(eligible.order_by(
                    AgentRun.finished_at, AgentRun.id
                ).limit(32))).all()
                if not runs:
                    return
                ids = {
                    key
                    for run in runs
                    for key in (run.user_message_id, run.assistant_message_id)
                }
                steer_by_run = {}
                if scheduled:
                    steers = await db.execute(select(RunRequest.run_id, RunRequest.message_id, RunRequest.resolved_at, RunRequest.id).where(
                        RunRequest.user_id == scope.user_id, RunRequest.conversation_id == scope.conversation_id,
                        RunRequest.run_id.in_([run.id for run in runs]), RunRequest.kind == "steer",
                        RunRequest.status == "applied",
                    ).order_by(RunRequest.id))
                    supplements = await db.execute(select(Approval.run_id, Approval.input_message_id,
                        Approval.consumed_at, Approval.id).where(
                            Approval.user_id == scope.user_id, Approval.source_conversation_id == scope.conversation_id,
                            Approval.run_id.in_([run.id for run in runs]), Approval.status == "provided",
                            Approval.consumed_at.is_not(None), Approval.input_message_id.is_not(None)))
                    for run_id, message_id, _, _ in sorted([*steers, *supplements], key=lambda item: (item[2], item[3])):
                        steer_by_run.setdefault(run_id, []).append(message_id)
                        ids.add(message_id)
                messages = (
                    await db.scalars(
                        select(Message).where(
                            Message.conversation_id == scope.conversation_id,
                            Message.id.in_(ids),
                        )
                    )
                ).all()
                await self.check_history_citations(db, scope.user_id, messages)
                by_id = {message.id: message for message in messages}
                rows = []
                for previous in runs:
                    user = by_id.get(previous.user_message_id)
                    assistant = by_id.get(previous.assistant_message_id)
                    steers = [by_id.get(key) for key in steer_by_run.get(previous.id, ())]
                    if (
                        user is None or user.role != "user"
                        or (previous.assistant_message_id is not None and (assistant is None or assistant.role != "assistant"))
                        or any(row is None or row.role != "user" for row in steers)
                    ):
                        raise ChatRunError(
                            "history_incomplete", "已收口历史缺少可核验的业务消息", 422
                        )
                    rows.append((previous, user, steers, assistant))
                cursor = (runs[-1].finished_at, runs[-1].id)
            for row in rows:
                yield row

    def _committed_history(self, scope, before_id):
        unfinished = (
            select(AgentRun.id)
            .where(
                *scope.predicates(),
                AgentRun.user_message_id == Message.id,
                AgentRun.status != Status.COMPLETED,
            )
            .exists()
        )
        return select(Message).where(
            Message.conversation_id == scope.conversation_id,
            Message.id < before_id,
            Message.role.in_(("user", "assistant")),
            ~unfinished,
        )

    async def history(
        self, scope: RunScope, before_id: int, limit: int = 80
    ) -> list[Message]:
        async with self.sessions.begin() as db:
            await require_owner(db, scope)
            rows = await db.scalars(
                self._committed_history(scope, before_id)
                .order_by(Message.id.desc())
                .limit(limit)
            )
            return list(reversed(rows.all()))

    async def history_range(self, db, scope, after_id, before_id, *, limit=200):
        rows = await db.scalars(
            self._committed_history(scope, before_id)
            .where(Message.id > after_id)
            .order_by(Message.id)
            .limit(limit)
        )
        return rows.all()
