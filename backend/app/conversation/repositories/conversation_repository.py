from sqlalchemy import delete, func, or_, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.agent_run_state import RunProtocol
from app.core.exceptions import ChatRunError, ConversationNotFoundError
from app.auth.models.user import User
from app.harness.models.agent_run import AgentRun
from app.harness.models.approval import Approval
from app.conversation.models.chat_memory import SharedChatMemory
from app.harness.models.run_execution import RECLAIMABLE_TOOL_OPERATIONS, RunExecution
from app.conversation.models.conversation import Conversation
from app.conversation.models.message import Message
from app.harness.models.run_request import RunRequest
from app.harness.repositories.agent_run_repository import ACTIVE_STATES, RunScope
from app.conversation.schemas.conversation_request import ConversationUpdate


async def require_owner(
    db: AsyncSession, scope: RunScope, *, lock: bool = False
) -> Conversation:
    user = select(User.id).where(User.id == scope.user_id, User.is_active)
    if lock:
        user = user.with_for_update(read=True)
    if await db.scalar(user) is None:
        raise ConversationNotFoundError("会话不存在")
    query = select(Conversation).where(
        Conversation.id == scope.conversation_id,
        Conversation.user_id == scope.user_id,
    )
    if lock:
        query = query.with_for_update()
    conversation = await db.scalar(query)
    if conversation is None:
        raise ConversationNotFoundError("会话不存在")
    return conversation


async def get_conversations_by_user(
    db: AsyncSession,
    user_id: int,
    page: int,
    page_size: int,
) -> list[Conversation]:
    from app.core.config import settings

    stmt = select(Conversation).where(Conversation.user_id == user_id)
    if settings.harness_enabled:
        from app.conversation.repositories.chat_library import last_activity
        from app.conversation.repositories.message_repository import visible_timeline

        active = last_activity(visible_timeline(user_id))
        stmt = stmt.outerjoin(active, active.c.conversation_id == Conversation.id).order_by(active.c.at.desc().nulls_last())
    stmt = stmt.order_by(Conversation.id.desc()).offset((page - 1) * page_size).limit(page_size)
    result = await db.execute(stmt)
    return list(result.scalars().all())


async def add_conversations_r(
    db: AsyncSession,
    user_id: int,
    title: str,
    project_id=None,
    model_id: str = "deepseek",
) -> Conversation:
    conversation = Conversation(
        user_id=user_id,
        title=title,
        project_id=project_id,
        model_id=model_id,
    )
    db.add(conversation)
    await db.flush()
    return conversation


async def update_conversations_r(
    id: int,
    user_id: int,
    data: ConversationUpdate,
    db: AsyncSession,
) -> Conversation | None:
    stmt = select(Conversation).where(
        Conversation.id == id,
        Conversation.user_id == user_id,
    )
    result = await db.execute(stmt)
    conversation = result.scalar_one_or_none()
    if conversation is None:
        return None
    conversation.title = data.title
    await db.flush()
    return conversation


async def delete_conversation_r(
    db: AsyncSession,
    conversation_id: int,
    user_id: int,
) -> bool:
    stmt = (
        select(Conversation.id)
        .where(
            Conversation.id == conversation_id,
            Conversation.user_id == user_id,
        )
        .with_for_update()
    )
    result = await db.execute(stmt)
    if result.scalar_one_or_none() is None:
        return False
    # 与事务 A/B 使用同一会话锁。活跃 Run 拒删，终态先删引用方。
    run_scope = (
        AgentRun.conversation_id == conversation_id,
        AgentRun.user_id == user_id,
    )
    if await db.scalar(
        select(AgentRun.id)
        .where(*run_scope, AgentRun.status.in_(ACTIVE_STATES))
        .limit(1)
    ):
        raise ChatRunError("conversation_busy", "请先结束当前执行再删除会话")
    harness_runs = select(AgentRun.id).where(
        *run_scope, AgentRun.protocol_version == RunProtocol.HARNESS
    )
    if (
        await db.scalar(harness_runs.limit(1)) is not None
        or await db.scalar(text("SELECT to_regclass('agent.run_requests')")) is not None
    ):
        # Ordinary supplemental chat input is not a security authorization.
        # Its message FK requires removing the resolved input with the chat.
        # Keep plan/operation audit records and protect unresolved dependencies.
        input_scope = (
            Approval.run_id.in_(harness_runs),
            Approval.request_kind == "input",
            Approval.decision == "provide_input",
            Approval.input_message_id.is_not(None),
        )
        inputs = (await db.execute(select(
            Approval.id, Approval.status, Approval.consumed_at,
        ).where(*input_scope))).all()
        if inputs:
            effective_input = any(
                row.consumed_at is None and row.status != "invalidated"
                for row in inputs
            )
            uncertain_execution = await db.scalar(select(RunExecution.execution_id).where(
                RunExecution.run_id.in_(harness_runs),
                or_(
                    RunExecution.status.in_(("waiting", "running", "unknown")),
                    (RunExecution.background_request.is_not(None)
                     & RunExecution.background_consumed_at.is_(None)),
                    ((RunExecution.kind == "tool")
                     & (RunExecution.operation.not_in(RECLAIMABLE_TOOL_OPERATIONS))),
                ),
            ).limit(1))
            effective_approval = await db.scalar(select(Approval.id).where(
                Approval.run_id.in_(harness_runs),
                Approval.request_kind != "input",
                or_(Approval.status == "pending",
                    ((Approval.status == "approved") & Approval.consumed_at.is_(None)),
                    ((Approval.request_kind == "operation") & (Approval.status == "approved"))),
            ).limit(1))
            if effective_input or uncertain_execution is not None or effective_approval is not None:
                raise ChatRunError("conversation_cleanup_protected", "补充输入仍有有效执行或核查依赖")
            await db.execute(delete(Approval).where(*input_scope))
        request_scope = (RunRequest.conversation_id == conversation_id, RunRequest.user_id == user_id)
        # Cancel before removing references, in the same transaction and under
        # the same lock as Queue submission and promotion.
        await db.execute(update(RunRequest).where(
            *request_scope, RunRequest.status == "pending",
        ).values(status="cancelled", resolved_at=func.clock_timestamp()))
        await db.execute(delete(RunRequest).where(*request_scope))
        await db.execute(update(AgentRun).where(
            *run_scope, AgentRun.protocol_version == RunProtocol.HARNESS,
        ).values(conversation_id=None, user_message_id=None,
                 assistant_message_id=None, result_completeness=None, lease_expires_at=None))
    if await db.scalar(text("SELECT to_regclass('agent.shared_chat_memories')")) is not None:
        await db.execute(delete(SharedChatMemory).where(
            SharedChatMemory.conversation_id == conversation_id,
            SharedChatMemory.user_id == user_id,
        ))
    await db.execute(
        delete(AgentRun).where(
            *run_scope, AgentRun.protocol_version == RunProtocol.LEGACY
        )
    )
    # 删除当前会话下的全部消息
    await db.execute(delete(Message).where(Message.conversation_id == conversation_id))
    # 删除当前用户所属的会话
    await db.execute(
        delete(Conversation).where(
            Conversation.id == conversation_id,
            Conversation.user_id == user_id,
        )
    )
    return True


async def update_conversation_model_r(
    db: AsyncSession,
    conversation_id: int,
    user_id: int,
    model_id: str,
) -> Conversation | None:

    # 同时验证会话 ID 和用户 ID，防止跨用户修改模型配置
    stmt = (
        update(Conversation)
        .where(
            Conversation.id == conversation_id,
            Conversation.user_id == user_id,
        )
        .values(model_id=model_id)
        .returning(Conversation)
    )

    # 执行更新，并返回更新后的会话对象
    result = await db.execute(stmt)

    return result.scalar_one_or_none()


async def get_conversation_model_id(
    db: AsyncSession,
    conversation_id: int,
    user_id: int,
) -> str | None:
    # 同时校验会话 ID 与所属用户，防止跨用户读取会话配置
    stmt = select(Conversation.model_id).where(
        Conversation.id == conversation_id,
        Conversation.user_id == user_id,
    )

    # 只查询 model_id，不加载完整 ORM 对象
    return await db.scalar(stmt)
