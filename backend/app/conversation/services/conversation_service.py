from sqlalchemy.ext.asyncio import AsyncSession

from app.conversation.models.conversation import Conversation
from app.conversation.repositories.chat_library import (
    EMPTY_TIME,
    PLACEHOLDERS,
    first_tasks,
    library_page,
    naming_available,
    naming_states,
)
from app.conversation.repositories.conversation_projects import owned_project
from app.conversation.repositories.conversation_repository import (
    add_conversations_r,
    delete_conversation_r,
    get_conversations_by_user,
    update_conversation_model_r,
    update_conversations_r,
)
from app.conversation.schemas.conversation_request import (
    ConversationCreate,
    ConversationResponse,
    ConversationUpdate,
)
from app.conversation.services.conversation_titles import mark_title
from app.core.config import settings
from app.core.exceptions import ConversationNotFoundError


async def get_user_conversations(
    db: AsyncSession,
    user_id: int,
    page: int,
    page_size: int,
) -> list[Conversation]:
    return await get_conversations_by_user(
        db=db,
        user_id=user_id,
        page=page,
        page_size=page_size,
    )


async def add_conversations_s(
    data: ConversationCreate,
    user_id: int,
    db: AsyncSession,
) -> ConversationResponse:

    try:
        if data.project_id is not None and await owned_project(db, user_id, data.project_id, lock=True) is None:
            raise ConversationNotFoundError('项目不存在')
        conver = await add_conversations_r(
            db=db,
            user_id=user_id,
            title=data.title,
            project_id=data.project_id,
            model_id=settings.chat_default_model_id,
        )

        await mark_title(db, conver, manual=conver.title not in PLACEHOLDERS)
        response = ConversationResponse.model_validate(conver)

        await db.commit()

        return response

    except Exception:
        await db.rollback()
        raise


async def update_conversations(
    id: int,
    user_id: int,
    conversation: ConversationUpdate,
    db: AsyncSession,
) -> ConversationResponse:
    try:
        result = await update_conversations_r(
            id=id,
            user_id=user_id,
            data=conversation,
            db=db,
        )
        if result is None:
            raise ConversationNotFoundError("会话不存在")
        await mark_title(db, result, manual=True)
        response = ConversationResponse.model_validate(result)
        await db.commit()
        return response
    except Exception:
        await db.rollback()
        raise


async def delete_conversation(
    db: AsyncSession,
    conversation_id: int,
    user_id: int,
) -> None:
    try:
        deleted = await delete_conversation_r(
            db=db,
            conversation_id=conversation_id,
            user_id=user_id,
        )

        if not deleted:
            raise ConversationNotFoundError("会话不存在")

        await db.commit()

    except Exception:
        await db.rollback()
        raise


async def update_conversation_model(
    db: AsyncSession,
    conversation_id: int,
    user_id: int,
    model_id: str,
) -> ConversationResponse:

    try:
        result = await update_conversation_model_r(
            db=db,
            conversation_id=conversation_id,
            user_id=user_id,
            model_id=model_id,
        )

        # 会话不存在或不属于当前用户，统一返回 404
        if result is None:
            raise ConversationNotFoundError("会话不存在")

        # 提交事务前构造响应，避免提交后访问可能过期的 ORM 属性
        response = ConversationResponse.model_validate(result)

        await db.commit()
        return response

    except Exception:
        # 任意执行环节失败，回滚本次事务中的未提交操作
        await db.rollback()
        raise


async def browse_library(db, user_id, params):
    from app.conversation.schemas.conversation_request import (
        ActivityCursor,
        LibraryEntry,
        LibraryPage,
    )
    rows = await library_page(db, user_id, params)
    page = rows[:params.limit]
    tasks = await first_tasks(db, user_id, [row[0].id for row in page if row[0].title in PLACEHOLDERS])
    enabled = await naming_available(db)
    states = await naming_states(db, [row[0].id for row in page]) if enabled else {}
    items = []
    for row in page:
        chat = row[0]
        meta = states.get(chat.id)
        source = meta.source if meta else 'legacy' if chat.title in PLACEHOLDERS else 'custom'
        task = tasks.get(chat.id)
        if params.candidates and (source not in ('new', 'legacy') or not task):
            continue
        title = chat.title if source not in ('new','legacy') else task.task[:30] if task else '新聊天'
        items.append(LibraryEntry(id=chat.id, user_id=user_id, model_id=chat.model_id, project_id=chat.project_id,
            title=title, last_activity_at=row.at, project_name=row.project_name, title_source=source,
            task_id=task.id if task and source in ('legacy', 'new') else None,
            title_status=meta.status if meta else 'candidate' if task else 'empty' if source == 'legacy' else 'ready',
            match_id=getattr(row, 'message_id', None), snippet=getattr(row, 'snippet', None)))
    cursor = ActivityCursor(at=page[-1].at or EMPTY_TIME, id=page[-1][0].id) if len(rows) > params.limit else None
    return LibraryPage(items=items, next=cursor, naming_enabled=enabled)
