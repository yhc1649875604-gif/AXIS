from uuid import UUID

from sqlalchemy import func, or_, select
from sqlalchemy.orm import aliased
from sqlalchemy.ext.asyncio import AsyncSession

from app.conversation.repositories.conversation_repository import (
    get_conversation_model_id,
    require_owner,
)
from app.conversation.repositories.message_repository import (
    get_completed_assistant_blocks,
    list_recent_messages,
)
from app.conversation.schemas.message_response import (
    MessagePageResponse,
    MessageResponse,
)
from app.core.agent_run_state import AgentRunStatus, RunProtocol
from app.core.exceptions import ConversationNotFoundError
from app.harness.models.agent_run import AgentRun
from app.harness.repositories.agent_run_repository import RunScope
from app.rag.repositories.knowledge_base_repository import get_original_asset_scope
from app.rag.services.knowledge_base_service import KnowledgeBaseUnavailable
from app.rag.services.rag_citation_service import (
    allowed_citation_targets,
    project_citations,
    public_content_blocks,
    stored_citations,
)


async def get_conversation_message_page(
    db: AsyncSession,
    *,
    user_id: int,
    conversation_id: int,
    before_id: int | None = None,
    limit: int = 10,
    harness: bool = False,
    artifact_bucket: str | None = None,
    page_long_replies: bool = False,
) -> MessagePageResponse:
    """查询当前用户指定会话的历史消息，支持游标分页。"""

    # 1. 校验会话归属。
    # 复用现有查询方法，避免用户越权读取其他人的聊天记录。
    # 当前 Conversation.model_id 是 NOT NULL，因此可以用 None 判断会话不存在。
    model_id = await get_conversation_model_id(
        db=db,
        conversation_id=conversation_id,
        user_id=user_id,
    )

    if model_id is None:
        raise ConversationNotFoundError("会话不存在")

    # 2. 从 PostgreSQL 按游标查询历史消息。
    messages, has_more = await list_recent_messages(
        db=db,
        user_id=user_id,
        conversation_id=conversation_id,
        before_id=before_id,
        limit=limit,
        harness=harness,
    )

    # 保留块只允许来自当前用户的已提交 assistant 消息。
    preparsed = {
        message.id: stored_citations(message.content_blocks)
        for message in messages
        if message.role == "assistant"
    }
    assistant_ids = [message_id for message_id, items in preparsed.items() if items]
    scoped = set()
    if assistant_ids:
        scoped = set(
            await db.scalars(
                select(AgentRun.assistant_message_id).where(
                    AgentRun.user_id == user_id,
                    AgentRun.conversation_id == conversation_id,
                    AgentRun.status == AgentRunStatus.COMPLETED,
                    AgentRun.assistant_message_id.in_(assistant_ids),
                )
            )
        )
    per_message = {
        message_id: items
        for message_id, items in preparsed.items()
        if message_id in scoped
    }
    allowed = (
        await allowed_citation_targets(
            db, user_id, (item for group in per_message.values() for item in group)
        )
        if any(per_message.values())
        else {}
    )
    message_responses = [
        MessageResponse(
            id=message.id,
            conversation_id=message.conversation_id,
            role=message.role,
            created_at=message.created_at,
            content_blocks=public_content_blocks(message.content_blocks),
            citations=project_citations(per_message.get(message.id, ()), allowed),
        )
        for message in messages
    ]

    if page_long_replies:
        from app.conversation.services.agent_output_mapper import REPLY_PAGE_BYTES

        for reply in message_responses:
            if reply.role == "assistant" and reply.content_blocks and all(
                item.get("type") == "text" for item in reply.content_blocks
            ) and sum(len(item["text"].encode()) for item in reply.content_blocks) > REPLY_PAGE_BYTES:
                reply.content_blocks = []
                reply.reply_paged = True

    if message_responses:
        from app.conversation.repositories.message_repository import tool_counts
        from app.harness.services.harness_events import HISTORY_AGE

        ids = [item.id for item in message_responses]
        runs = (await db.execute(select(
            AgentRun.user_message_id, AgentRun.assistant_message_id, AgentRun.status, AgentRun.error_code,
            AgentRun.id, AgentRun.protocol_version, AgentRun.result_completeness, AgentRun.created_at,
            AgentRun.finished_at, (AgentRun.finished_at > func.clock_timestamp() - HISTORY_AGE).label('recent'),
        ).where(AgentRun.user_id == user_id, AgentRun.conversation_id == conversation_id,
                AgentRun.parent_run_id.is_(None), or_(AgentRun.user_message_id.in_(ids),
                                                      AgentRun.assistant_message_id.in_(ids))))).all()
        questions = {run.user_message_id: run for run in runs}
        replies = {run.assistant_message_id: run for run in runs if run.assistant_message_id}
        recent = [run.id for run in runs if run.recent and harness and run.protocol_version == RunProtocol.HARNESS]
        counts = await tool_counts(db, user_id, conversation_id, recent)
        for message in message_responses:
            run = questions.get(message.id) or replies.get(message.id)
            if not run:
                continue
            if message.id in questions:
                message.run_status = AgentRunStatus(run.status)
                message.error_code = run.error_code
                message.result_completeness = run.result_completeness
                if harness and run.protocol_version == RunProtocol.HARNESS:
                    message.harness_run_id = run.id
            elif harness and run.protocol_version == RunProtocol.HARNESS:
                message.reply_run_id = run.id
            if run.id in recent:
                message.tool_count = counts.get(run.id, 0)
                message.elapsed_seconds = max(0, round((run.finished_at - run.created_at).total_seconds()))
        by_run = {message.harness_run_id: message for message in message_responses if message.harness_run_id is not None}
        if by_run:
            from app.harness.models.approval import Approval
            from app.harness.services.harness_approvals import approval_view

            # Delegated approvals use the root Run identity, even when the child has already ended.
            rows = (await db.scalars(select(Approval).join(AgentRun, AgentRun.id == Approval.run_id).where(
                Approval.run_id.in_(by_run), Approval.user_id == user_id,
                Approval.source_conversation_id == conversation_id,
                AgentRun.parent_run_id.is_(None),
                or_(AgentRun.finished_at.is_(None), AgentRun.finished_at > func.clock_timestamp() - HISTORY_AGE),
            ).order_by(Approval.id))).all()
            for row in rows:
                by_run[row.run_id].approvals.append(approval_view(row))

    if artifact_bucket:
        from app.assets.models.artifact import Artifact
        from app.assets.repositories.artifact_repository import artifact_metadata, published_artifacts

        by_reply = {message.id: message for message in message_responses if message.role == "assistant"}
        if by_reply:
            root = aliased(AgentRun)
            rows = await db.execute(
                published_artifacts(user_id, artifact_bucket, include_deleted=True)
                .join(root, root.id == func.coalesce(AgentRun.parent_run_id, AgentRun.id))
                .add_columns(root.assistant_message_id)
                .where(root.parent_run_id.is_(None), root.user_id == user_id,
                       root.conversation_id == conversation_id, AgentRun.conversation_id == conversation_id,
                       root.assistant_message_id.in_(by_reply))
                .order_by(Artifact.published_at, Artifact.asset_id)
            )
            for artifact, asset, message_id in rows:
                item = artifact_metadata(artifact, asset)
                item["artifact_id"] = str(item["artifact_id"])
                item["published_at"] = item["published_at"].isoformat()
                by_reply[message_id].artifacts.append(item)

    # 4. 只有存在更早消息时才返回下一页游标。
    # Repository 已按时间顺序返回，第一条就是本页最旧消息。
    next_cursor = messages[0].id if has_more and messages else None

    return MessagePageResponse(
        messages=message_responses,
        has_more=has_more,
        next_cursor=next_cursor,
    )


async def resolve_message_citation(
    db: AsyncSession, user_id: int, conversation_id: int, assistant_message_id: int,
    citation_id: UUID,
):
    async with db.begin():
        try:
            await require_owner(db, RunScope(user_id, conversation_id))
        except ConversationNotFoundError:
            raise KnowledgeBaseUnavailable from None
        blocks = await get_completed_assistant_blocks(db, user_id, conversation_id, assistant_message_id)
        proof = next((item for item in stored_citations(blocks or [])
                      if item.citation_id == citation_id), None)
        if proof is None:
            raise KnowledgeBaseUnavailable
        result = await get_original_asset_scope(
            db, user_id, proof.knowledge_base_id, proof.document_id, proof.document_version_id,
            require_active=True,
        )
        if result is None:
            raise KnowledgeBaseUnavailable
        return result
