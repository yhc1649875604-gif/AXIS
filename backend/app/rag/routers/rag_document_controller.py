from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Response

from app.assets.routers.asset_controller import asset_upload_response, get_asset_service
from app.assets.schemas.upload_request import AssetUploadInitRequest
from app.assets.schemas.upload_response import AssetUploadInitResponse
from app.assets.services.asset_service import (
    AssetService,
    AssetSizeLimitError,
    UnsupportedAssetTypeError,
    UploadAuthorizationError,
)
from app.core.asset_policy import RAG_UPLOAD_RULES
from app.core.config import settings
from app.rag.routers.knowledge_base_controller import (
    CurrentUser,
    Database,
    require_knowledge_bases,
    unavailable,
)
from app.rag.runtime.deployment import document_import_configured
from app.rag.schemas.document_import import ImportRequest
from app.rag.services import import_admission as service

router = APIRouter(
    prefix="/knowledge-bases/{kb_id}/documents",
    tags=["知识库文档"],
    dependencies=[Depends(require_knowledge_bases)],
)


@router.post("/upload-init", response_model=AssetUploadInitResponse, status_code=201)
async def initialize_original_upload(
    kb_id: UUID,
    body: AssetUploadInitRequest,
    response: Response,
    user: CurrentUser,
    db: Database,
    assets: Annotated[AssetService, Depends(get_asset_service)],
):
    if not document_import_configured(settings.rag):
        raise HTTPException(503, "文档受理暂不可用")
    try:
        await service.authorize_original_upload(db, kb_id, user.id)
        result = await assets.initialize_upload(
            user_id=user.id,
            mime_type=body.mime_type,
            size_bytes=body.size_bytes,
            rag_document=True,
        )
        await service.authorize_original_upload(db, kb_id, user.id)
    except service.ImportUnavailable:
        raise unavailable() from None
    except UnsupportedAssetTypeError:
        raise HTTPException(415, "知识库暂不支持此文件类型") from None
    except AssetSizeLimitError:
        raise HTTPException(413, "文件超出此类型的容量上限") from None
    except UploadAuthorizationError:
        raise HTTPException(503, "上传授权服务暂时不可用") from None
    return asset_upload_response(result, response)


@router.post("", response_model=service.ImportResult, status_code=202)
async def import_document(
    kb_id: UUID, body: ImportRequest, user: CurrentUser, db: Database
):
    if not document_import_configured(settings.rag):
        raise HTTPException(503, "文档受理暂不可用")
    try:
        return await service.accept_document(
            db,
            kb_id,
            user.id,
            body.name,
            body.source_asset_id,
            allowed_types=RAG_UPLOAD_RULES.keys(),
        )
    except service.ImportUnavailable:
        raise unavailable() from None
    except service.ImportRequestConflict as error:
        raise HTTPException(409, str(error)) from None
    except ValueError:
        raise HTTPException(422, "文档名称非法") from None


@router.get("", response_model=list[service.ImportResult])
async def list_documents(
    kb_id: UUID,
    user: CurrentUser,
    db: Database,
    page: int = Query(default=1, ge=1, le=1_000_000),
    page_size: int = Query(default=20, ge=1, le=100),
):
    try:
        return await service.list_documents(db, kb_id, user.id, page, page_size)
    except service.ImportUnavailable:
        raise unavailable() from None


@router.get("/{document_id}", response_model=service.ImportResult)
async def read_status(
    kb_id: UUID, document_id: UUID, user: CurrentUser, db: Database, response: Response
):
    response.headers["Cache-Control"] = "no-store"
    try:
        return await service.document_status(db, kb_id, document_id, user.id)
    except service.ImportUnavailable:
        raise unavailable() from None


@router.delete("/{document_id}", response_model=service.ImportResult, status_code=202)
async def delete_document(
    kb_id: UUID, document_id: UUID, user: CurrentUser, db: Database
):
    try:
        return await service.request_document_deletion(db, kb_id, document_id, user.id)
    except service.ImportUnavailable:
        raise unavailable() from None


@router.post(
    "/{document_id}/cancel", response_model=service.ImportResult, status_code=202
)
async def cancel_document_import(
    kb_id: UUID, document_id: UUID, user: CurrentUser, db: Database
):
    try:
        return await service.request_document_cancellation(
            db, kb_id, document_id, user.id
        )
    except service.ImportUnavailable:
        raise unavailable() from None
    except service.ImportRequestConflict as error:
        raise HTTPException(409, str(error)) from None
