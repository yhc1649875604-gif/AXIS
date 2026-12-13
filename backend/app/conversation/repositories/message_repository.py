from typing import Any
from uuid import UUID

from sqlalchemy import and_, case, func, or_, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.conversation.models.conversation import Conversation
from app.conversation.models.message import Message
from app.core.agent_run_state import AgentRunStatus, RunProtocol
from app.harness.models.agent_run import AgentRun
from app.harness.models.approval import Approval
from app.harness.models.run_request import RunRequest


async def create_message(
    db: AsyncSession,
    *,
    user_id: int,
    conversation_id: int,
    role: str,
    content_blocks: list[dict[str, Any]],
    origin_device_id: UUID | None = None,
) -> Message | None:
    """创建消息，并检查会话归属。"""

    # 校验当前用户是否拥有目标会话。
    # 使用共享行锁，降低消息写入期间会话被并发删除的风险。
    stmt = (
        select(Conversation.id)
        .where(
            Conversation.id == conversation_id,
            Conversation.user_id == user_id,
        )
        .with_for_update(read=True)
    )

    result = await db.execute(stmt)

    if result.scalar_one_or_none() is None:
        return None

    # 业务消息统一使用 Content Blocks JSONB 结构。
    message = Message(
        conversation_id=conversation_id,
        role=role,
        content_blocks=content_blocks,
        origin_device_id=origin_device_id if role == "user" else None,
    )

    db.add(message)
    await db.flush()

    # 事务提交交给 Service 层统一管理。
    return message


async def list_recent_messages(
    db: AsyncSession,
    *,
    user_id: int,
    conversation_id: int,
    before_id: int | None = None,
    limit: int = 10,
    harness: bool = False,
) -> tuple[list[Message], bool]:
    """根据消息ID游标，分页查询指定会话的历史消息。"""

    if not 1 <= limit <= 100:
        raise ValueError("limit 必须在 1 到 100 之间")

    if before_id is not None and before_id <= 0:
        raise ValueError("before_id 必须大于 0")

    if harness:
        return await list_harness_messages(db, user_id, conversation_id, before_id, limit)

    # 联合会话表，确保只查询当前用户拥有的会话。
    stmt = (
        select(Message)
        .join(
            Conversation,
            Message.conversation_id == Conversation.id,
        )
        .where(
            Conversation.user_id == user_id,
            Message.conversation_id == conversation_id,
        )
    )

    # 首次加载不传游标；上滑时查询指定ID之前的消息。
    if before_id is not None:
        stmt = stmt.where(Message.id < before_id)

    # 多查询一条，用来判断是否还存在更早的历史消息。
    stmt = stmt.order_by(Message.id.desc()).limit(limit + 1)

    result = await db.execute(stmt)
    rows = list(result.scalars().all())

    has_more = len(rows) > limit

    # 只返回要求的数量，并恢复为从旧到新的展示顺序。
    messages = rows[:limit]
    messages.reverse()

    return messages, has_more


def visible_timeline(user_id, conversation_id=None):
    """One visibility rule for message history, search, recency and naming."""
    main_run = aliased(AgentRun)
    steer_run = aliased(AgentRun)
    input_run = aliased(AgentRun)
    round_time = func.coalesce(input_run.created_at, steer_run.created_at, main_run.created_at, Message.created_at)
    round_id = func.coalesce(input_run.id, steer_run.id, main_run.id, 0)
    message_kind = case(
        (or_(RunRequest.kind == "steer", Approval.id.is_not(None)), 1), (main_run.assistant_message_id == Message.id, 2), else_=0
    )
    consumed_time = func.coalesce(Approval.consumed_at, RunRequest.resolved_at, Message.created_at)
    message_order = case((RunRequest.kind == "steer", RunRequest.id), (Approval.id.is_not(None), Approval.id), else_=Message.id)
    return (
        select(Message.id.label("message_id"), Message.conversation_id, round_time.label("round_time"), round_id.label("round_id"),
               message_kind.label("message_kind"), consumed_time.label("consumed_time"), message_order.label("message_order"))
        .join(Conversation, Conversation.id == Message.conversation_id)
        .outerjoin(RunRequest, and_(RunRequest.conversation_id == Conversation.id,
                                   RunRequest.user_id == user_id, RunRequest.message_id == Message.id))
        .outerjoin(main_run, and_(main_run.user_id == user_id, main_run.conversation_id == Conversation.id,
                                 main_run.protocol_version == RunProtocol.HARNESS,
                                 main_run.parent_run_id.is_(None), or_(main_run.user_message_id == Message.id,
                                                                      main_run.assistant_message_id == Message.id)))
        .outerjoin(steer_run, and_(RunRequest.kind == "steer", steer_run.id == RunRequest.run_id,
                                  steer_run.user_id == user_id, steer_run.conversation_id == Conversation.id,
                                  steer_run.protocol_version == RunProtocol.HARNESS, steer_run.parent_run_id.is_(None)))
        .outerjoin(Approval, and_(Approval.input_message_id == Message.id, Approval.user_id == user_id,
                                 Approval.source_conversation_id == Conversation.id))
        .outerjoin(input_run, and_(input_run.id == Approval.run_id, input_run.user_id == user_id,
                                  input_run.conversation_id == Conversation.id,
                                  input_run.protocol_version == RunProtocol.HARNESS, input_run.parent_run_id.is_(None)))
        .where(Conversation.user_id == user_id, Conversation.id == conversation_id if conversation_id is not None else True,
               or_(Approval.id.is_(None), and_(Approval.status == "provided", Approval.consumed_at.is_not(None),
                   input_run.finished_at.is_not(None), Message.role == "user")),
               or_(RunRequest.id.is_(None), and_(RunRequest.status == "applied", or_(
                   and_(RunRequest.kind == "queue", main_run.id == RunRequest.run_id, main_run.generation > 0),
                   and_(RunRequest.kind == "steer", steer_run.finished_at.is_not(None)),
               ))))
        .cte("visible_message_timeline")
    )


async def list_harness_messages(db, user_id, conversation_id, before_id, limit):
    """Group consumed messages by actual Run creation, retaining the public message-ID cursor."""
    timeline = visible_timeline(user_id, conversation_id)
    keys = (timeline.c.round_time, timeline.c.round_id, timeline.c.message_kind, timeline.c.consumed_time, timeline.c.message_order)
    query = select(Message).join(timeline, timeline.c.message_id == Message.id)
    if before_id is not None:
        cursor = select(*keys).where(timeline.c.message_id == before_id).scalar_subquery()
        query = query.where(tuple_(*keys) < cursor)
    rows = (await db.scalars(query.order_by(*(key.desc() for key in keys)).limit(limit + 1))).all()
    return list(reversed(rows[:limit])), len(rows) > limit


async def get_completed_assistant_blocks(
    db: AsyncSession, user_id: int, conversation_id: int, assistant_message_id: int,
):
    return await db.scalar(
        select(Message.content_blocks)
        .join(AgentRun, AgentRun.assistant_message_id == Message.id)
        .where(
            Message.id == assistant_message_id,
            Message.conversation_id == conversation_id,
            Message.role == "assistant",
            AgentRun.conversation_id == conversation_id,
            AgentRun.user_id == user_id,
            AgentRun.status == AgentRunStatus.COMPLETED,
        )
    )


async def tool_counts(db, user_id, conversation_id, roots):
    """Count recorded attempts including the current user's delegated tools, not model turns."""
    from app.harness.models.run_execution import RunExecution

    if not roots:
        return {}
    root = func.coalesce(AgentRun.parent_run_id, AgentRun.id)
    query = (select(root, func.count()).select_from(RunExecution)
             .join(AgentRun, RunExecution.run_id == AgentRun.id)
             .where(root.in_(roots), AgentRun.conversation_id == conversation_id,
                    AgentRun.user_id == user_id, RunExecution.kind == 'tool').group_by(root))
    return dict((await db.execute(query)).all())
