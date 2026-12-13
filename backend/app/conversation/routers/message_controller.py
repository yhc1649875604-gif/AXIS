from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from sqlalchemy import select
from fastapi.responses import FileResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.dependencies.current_user import get_current_user
from app.auth.models.user import User
from app.conversation.schemas.message_response import MessagePageResponse
from app.conversation.services.message_service import (
    get_conversation_message_page,
    resolve_message_citation,
)
from app.conversation.models.message import Message
from app.conversation.repositories.conversation_repository import get_conversation_model_id
from app.conversation.services.agent_output_mapper import OUTPUT_BYTES_LIMIT, REPLY_PAGE_BYTES
from app.rag.services.rag_citation_service import public_content_blocks
from app.core.config import settings
from app.db.session import get_session
from app.rag.routers.knowledge_base_controller import (
    require_knowledge_bases,
    verified_original_response,
)

router = APIRouter(
    prefix="/conversations",
    tags=["消息管理"],
)


@router.get(
    "/{conversation_id:int}/messages",
    response_model=MessagePageResponse,
)
async def get_conversation_messages(
    conversation_id: int,
    request: Request,
    response: Response,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_session)],
    before_id: int | None = Query(default=None, ge=1),
    limit: int = Query(default=10, ge=1, le=100),
    page_long_replies: bool = False,
) -> MessagePageResponse:
    """分页查询当前用户指定会话的历史消息。"""

    # JWT 认证已在依赖层完成。
    # Service 进一步检查会话归属，防止读取其他用户的消息。
    result = await get_conversation_message_page(
        db=db,
        user_id=current_user.id,
        conversation_id=conversation_id,
        before_id=before_id,
        limit=limit,
        page_long_replies=page_long_replies,
        harness=settings.harness_enabled,
        artifact_bucket=settings.oss_bucket if getattr(request.app.state, "artifact_delivery_enabled", False) else None,
    )

    # 聊天记录属于用户私有数据，不允许浏览器或共享代理缓存。
    response.headers["Cache-Control"] = "no-store"

    return result


@router.get("/{conversation_id:int}/messages/{assistant_message_id:int}/reply")
async def assistant_reply_page(conversation_id: int, assistant_message_id: int, response: Response,
                               current_user: Annotated[User, Depends(get_current_user)],
                               db: Annotated[AsyncSession, Depends(get_session)],
                               offset: int = Query(default=0, ge=0, le=OUTPUT_BYTES_LIMIT)):
    if await get_conversation_model_id(db=db, conversation_id=conversation_id, user_id=current_user.id) is None:
        raise HTTPException(404, "会话不存在")
    blocks = await db.scalar(select(Message.content_blocks).where(
        Message.conversation_id == conversation_id, Message.id == assistant_message_id, Message.role == "assistant",
    ))
    if blocks is None:
        raise HTTPException(404, "回复不存在")
    public = public_content_blocks(blocks)
    if any(item.get("type") != "text" for item in public):
        raise HTTPException(422, "回复包含媒体，请使用消息接口")
    raw = "".join(item["text"] for item in public).encode()
    if offset > len(raw) or (offset < len(raw) and raw[offset] & 0xC0 == 0x80):
        raise HTTPException(422, "回复读取位置无效")
    text = raw[offset:offset + REPLY_PAGE_BYTES].decode(errors="ignore")
    end = offset + len(text.encode())
    response.headers["Cache-Control"] = "no-store"
    return {"text": text, "next_offset": end if end < len(raw) else None}


@router.get(
    "/{conversation_id:int}/messages/{assistant_message_id:int}/citations/{citation_id}/original",
    dependencies=[Depends(require_knowledge_bases)],
    response_class=FileResponse,
)
async def citation_original(
    conversation_id: int,
    assistant_message_id: int,
    citation_id: UUID,
    request: Request,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_session)],
):
    async def resolve():
        return await resolve_message_citation(
            db, current_user.id, conversation_id, assistant_message_id, citation_id,
        )

    return await verified_original_response(request, resolve)
