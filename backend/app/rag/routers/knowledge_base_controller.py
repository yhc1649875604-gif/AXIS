from contextlib import AsyncExitStack
from typing import Annotated, Literal
from uuid import UUID

import anyio
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import FileResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.assets.services.asset_verification_service import AssetVerificationUnavailable
from app.auth.dependencies.current_user import get_current_user
from app.auth.models.user import User
from app.core.asset_errors import AssetNotFoundError
from app.core.asset_policy import RAG_UPLOAD_RULES
from app.core.config import settings
from app.db.session import get_session
from app.rag.runtime.deployment import development_target
from app.rag.schemas.knowledge_base import (
    KnowledgeBaseCreate,
    KnowledgeBaseResponse,
    KnowledgeBaseStatusUpdate,
    KnowledgeBaseUpdate,
)
from app.rag.services import knowledge_base_service as service

CurrentUser = Annotated[User, Depends(get_current_user)]
Database = Annotated[AsyncSession, Depends(get_session)]


def require_knowledge_bases():
    if not development_target(settings):
        raise HTTPException(503, "知识库暂不可用")


router = APIRouter(
    prefix="/knowledge-bases",
    tags=["知识库"],
    dependencies=[Depends(require_knowledge_bases)],
)


def unavailable():
    return HTTPException(404, "知识库或文档不可访问")


@router.post("", response_model=KnowledgeBaseResponse, status_code=201)
async def create_knowledge_base(
    data: KnowledgeBaseCreate, user: CurrentUser, db: Database
):
    try:
        return await service.create_knowledge_base(db, user.id, data)
    except service.KnowledgeBaseUnavailable:
        raise unavailable() from None


@router.get("", response_model=list[KnowledgeBaseResponse])
async def list_knowledge_bases(
    user: CurrentUser,
    db: Database,
    status: Literal["active", "disabled", "all"] = "all",
    page: int = Query(default=1, ge=1, le=1_000_000),
    page_size: int = Query(default=20, ge=1, le=100),
):
    return await service.list_knowledge_bases(db, user.id, status, page, page_size)


@router.get("/{kb_id}", response_model=KnowledgeBaseResponse)
async def read_knowledge_base(kb_id: UUID, user: CurrentUser, db: Database):
    try:
        return await service.read_knowledge_base(db, user.id, kb_id)
    except service.KnowledgeBaseUnavailable:
        raise unavailable() from None


@router.patch("/{kb_id}", response_model=KnowledgeBaseResponse)
async def update_knowledge_base(
    kb_id: UUID, data: KnowledgeBaseUpdate, user: CurrentUser, db: Database
):
    try:
        return await service.update_knowledge_base(db, user.id, kb_id, data)
    except service.KnowledgeBaseUnavailable:
        raise unavailable() from None


@router.patch("/{kb_id}/status", response_model=KnowledgeBaseResponse)
async def update_status(
    kb_id: UUID, data: KnowledgeBaseStatusUpdate, user: CurrentUser, db: Database
):
    try:
        return await service.update_status(db, user.id, kb_id, data)
    except service.KnowledgeBaseUnavailable:
        raise unavailable() from None


@router.delete("/{kb_id}", status_code=204)
async def delete_knowledge_base(kb_id: UUID, user: CurrentUser, db: Database):
    try:
        await service.delete_knowledge_base(db, user.id, kb_id)
    except service.KnowledgeBaseUnavailable:
        raise unavailable() from None


@router.get("/{kb_id}/documents/{document_id}/original", response_class=FileResponse)
async def read_original(
    kb_id: UUID,
    document_id: UUID,
    request: Request,
    user: CurrentUser,
    db: Database,
    expected_document_version_id: UUID | None = None,
):
    async def resolve():
        return await service.resolve_original(
            db,
            user.id,
            kb_id,
            document_id,
            expected_document_version_id,
        )

    return await verified_original_response(request, resolve)


async def verified_original_response(request: Request, resolve):
    stack = AsyncExitStack()

    class VerifiedFileResponse(FileResponse):
        async def __call__(self, scope, receive, send):
            try:
                await super().__call__(scope, receive, send)
            finally:
                with anyio.CancelScope(shield=True):
                    await stack.aclose()

    try:
        scope = await resolve()
        # 只把数据库查回的 Asset 所有者送到内部只读验证服务，客户端无法传入身份或 Key。
        path = await stack.enter_async_context(
            getattr(
                request.app.state,
                "rag_verified_assets",
                request.app.state.verified_assets,
            ).open_verified(
                user_id=scope.asset_owner_id,
                asset_id=scope.asset_id,
            )
        )
        # 网络读取结束后用新事务复核当前主体、库、文档版本和原件映射。
        latest = await resolve()
        if latest != scope:
            raise service.KnowledgeBaseUnavailable
        filename = scope.document_name
        suffix = RAG_UPLOAD_RULES.get(scope.mime_type, ("", 0))[0]
        alternate = {".jpg": ".jpeg", ".tiff": ".tif"}.get(suffix, suffix)
        if suffix and not filename.lower().endswith((suffix, alternate)):
            filename += suffix
        return VerifiedFileResponse(
            path,
            media_type="application/octet-stream",
            filename=filename,
            headers={
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": "default-src 'none'; sandbox",
            },
        )
    except (
        service.KnowledgeBaseUnavailable,
        AssetNotFoundError,
        AssetVerificationUnavailable,
    ):
        with anyio.CancelScope(shield=True):
            await stack.aclose()
        raise unavailable() from None
    except BaseException:
        with anyio.CancelScope(shield=True):
            await stack.aclose()
        raise
