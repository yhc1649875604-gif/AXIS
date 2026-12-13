from contextlib import AsyncExitStack
from pathlib import Path
from typing import Annotated
from uuid import UUID

import anyio
from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    Query,
    Request,
    Response,
    status,
)

from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from app.assets.clients.asset_oss_reader import AssetObjectUnsupported
from app.assets.clients.sts_service import StsService
from app.assets.services.asset_verification_service import (
    AssetVerificationBusy, AssetVerificationUnavailable,
)
from app.assets.schemas.upload_request import (
    AssetUploadInitRequest,
)
from app.assets.schemas.upload_response import (
    AssetStatusResponse,
    AssetUploadCompleteResponse,
    AssetUploadInitResponse,
    StsCredentialsResponse,
)
from app.assets.services.asset_service import (
    AssetNotFoundError,
    AssetNotUploadedError,
    AssetService,
    AssetSizeLimitError,
    AssetStateConflictError,
    AssetStorageUnavailableError,
    AssetVerificationError,
    UnsupportedAssetTypeError,
    UploadAuthorizationError,
)
from app.auth.dependencies.current_user import get_current_user
from app.auth.models.user import User
from app.db.session import Async_session
from app.harness.repositories.agent_run_repository import RunScope
from app.harness.runtime.harness_model_request import known_model_secrets
from app.workspace.services.files import WorkspaceError, relative_parts

router = APIRouter(
    prefix="/api/assets",
    tags=["OSS 资源管理"],
)


async def get_asset_service(request: Request) -> AssetService:
    # 复用 Lifespan 内创建的 OSS AsyncClient
    return AssetService(
        session_factory=Async_session,
        sts_service=StsService(),
        oss_client=request.app.state.oss_client,
    )


@router.post(
    "/upload-init",
    response_model=AssetUploadInitResponse,
    status_code=status.HTTP_201_CREATED,
)
async def initialize_asset_upload(
    data: AssetUploadInitRequest,
    response: Response,
    current_user: Annotated[
        User,
        Depends(get_current_user),
    ],
    asset_service: Annotated[
        AssetService,
        Depends(get_asset_service),
    ],
):
    try:
        result = await asset_service.initialize_upload(
            user_id=current_user.id,
            mime_type=data.mime_type,
            size_bytes=data.size_bytes,
        )

    except UnsupportedAssetTypeError as exc:
        raise HTTPException(
            status_code=415,
            detail=str(exc),
        ) from exc

    except AssetSizeLimitError as exc:
        raise HTTPException(
            status_code=413,
            detail=str(exc),
        ) from exc

    except UploadAuthorizationError as exc:
        # 不向前端暴露阿里云 SDK 内部异常
        raise HTTPException(
            status_code=503,
            detail="上传授权服务暂时不可用",
        ) from exc

    return asset_upload_response(result, response)


def asset_upload_response(result, response: Response) -> AssetUploadInitResponse:
    # 临时凭证响应不得被浏览器或代理缓存
    response.headers["Cache-Control"] = "no-store"

    return AssetUploadInitResponse(
        asset_id=result.asset_id,
        bucket=result.bucket,
        region=result.region,
        object_key=result.object_key,
        upload_expires_at=result.upload_expires_at,
        credentials=StsCredentialsResponse(
            access_key_id=result.credentials.access_key_id,
            access_key_secret=result.credentials.access_key_secret,
            security_token=result.credentials.security_token,
            expiration=result.credentials.expiration,
        ),
    )


@router.post(
    "/{asset_id}/complete",
    response_model=AssetUploadCompleteResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def complete_asset_upload(
    asset_id: UUID,
    current_user: Annotated[
        User,
        Depends(get_current_user),
    ],
    asset_service: Annotated[
        AssetService,
        Depends(get_asset_service),
    ],
):
    try:
        result = await asset_service.complete_upload(
            user_id=current_user.id,
            asset_id=asset_id,
        )

    except AssetNotFoundError as exc:
        raise HTTPException(
            status_code=404,
            detail=str(exc),
        ) from exc

    except (
        AssetNotUploadedError,
        AssetStateConflictError,
    ) as exc:
        raise HTTPException(
            status_code=409,
            detail=str(exc),
        ) from exc

    except AssetVerificationError as exc:
        raise HTTPException(
            status_code=422,
            detail=str(exc),
        ) from exc

    except AssetStorageUnavailableError as exc:
        raise HTTPException(
            status_code=503,
            detail="文件存储服务暂时不可用",
        ) from exc

    return AssetUploadCompleteResponse(
        asset_id=asset_id,
        status=result,
    )


ArtifactUser = Annotated[User, Depends(get_current_user)]


def artifact_delivery(request: Request):
    if not getattr(request.app.state, "artifact_delivery_enabled", False):
        raise HTTPException(503, "正式产物交付未启用")
    return request.app.state.verified_assets


class VerifiedFileResponse(FileResponse):
    def __init__(self, path, stack, *, transfer_timeout=None, **kwargs):
        super().__init__(path, **kwargs)
        self.stack = stack
        self.transfer_timeout = transfer_timeout

    async def __call__(self, scope, receive, send):
        try:
            with anyio.fail_after(self.transfer_timeout):
                await super().__call__(scope, receive, send)
        finally:
            with anyio.CancelScope(shield=True):
                await self.stack.aclose()


@router.get("/artifacts")
async def list_artifacts(request: Request, response: Response, current_user: ArtifactUser,
                         before: UUID | None = None, limit: Annotated[int, Query(ge=1, le=50)] = 20):
    response.headers["Cache-Control"] = "no-store"
    return await artifact_delivery(request).list_artifacts(current_user.id, before=before, limit=limit)


@router.get("/artifacts/{asset_id}")
async def get_artifact(asset_id: UUID, request: Request, response: Response, current_user: ArtifactUser):
    response.headers["Cache-Control"] = "no-store"
    try:
        return await artifact_delivery(request).artifact_info(current_user.id, asset_id)
    except AssetNotFoundError:
        raise HTTPException(404, "正式产物不存在或不可访问") from None


@router.delete("/artifacts/{asset_id}")
async def remove_artifact(asset_id: UUID, request: Request, response: Response, current_user: ArtifactUser):
    response.headers["Cache-Control"] = "no-store"
    try:
        result = await artifact_delivery(request).delete_artifact(current_user.id, asset_id)
    except AssetNotFoundError:
        raise HTTPException(404, "正式产物不存在或不可访问") from None
    except AssetVerificationBusy:
        raise HTTPException(409, "正式产物正在使用，请稍后重试") from None
    if result == "cleanup_pending":
        response.status_code = 202
    return {"status": result}


@router.get("/artifacts/{asset_id}/table")
async def read_artifact_table(asset_id: UUID, request: Request, response: Response, current_user: ArtifactUser):
    from app.assets.services.asset_validator import AssetValidatorUnavailable, InvalidAssetContent, preview_table

    try:
        async with artifact_delivery(request).open_artifact(current_user.id, asset_id, preview=True) as (path, artifact):
            mime = artifact["mime_type"]
            if mime not in {"text/csv", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"}:
                raise HTTPException(415, "该文件不支持表格预览")
            table = await preview_table(path, mime)
    except AssetNotFoundError:
        raise HTTPException(404, "正式产物不存在或不可访问") from None
    except (AssetObjectUnsupported, InvalidAssetContent):
        raise HTTPException(413, "表格超出预览限制或格式无效，可下载原件") from None
    except AssetVerificationBusy:
        raise HTTPException(409, "正式产物正在使用，请稍后重试") from None
    except (AssetVerificationUnavailable, AssetValidatorUnavailable):
        raise HTTPException(503, "表格预览暂时不可用，可下载原件") from None
    response.headers["Cache-Control"] = "no-store"
    return table


@router.get("/artifacts/{asset_id}/content")
async def read_artifact(asset_id: UUID, request: Request, current_user: ArtifactUser, preview: bool = False):
    stack = AsyncExitStack()
    response = None
    try:
        path, artifact = await stack.enter_async_context(
            artifact_delivery(request).open_artifact(current_user.id, asset_id, preview=preview)
        )
        response = VerifiedFileResponse(
            path, stack, transfer_timeout=300, media_type="application/octet-stream",
            filename=artifact["filename"],
            headers={
                "Cache-Control": "no-store",
                "X-Artifact-SHA256": artifact["sha256"],
                "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": "default-src 'none'; sandbox",
            },
        )
        return response
    except AssetNotFoundError:
        raise HTTPException(404, "正式产物不存在或不可访问") from None
    except AssetObjectUnsupported:
        raise HTTPException(413, "正式产物超出预览大小限制，可下载查看") from None
    except AssetVerificationBusy:
        raise HTTPException(409, "正式产物正在使用，请稍后重试") from None
    except AssetVerificationUnavailable:
        raise HTTPException(503, "正式产物内容无法核实") from None
    finally:
        # The response takes ownership only after a successful return.
        if response is None:
            with anyio.CancelScope(shield=True):
                await stack.aclose()


class ArtifactImportRequest(BaseModel):
    conversation_id: int = Field(gt=0, le=2**63 - 1)
    run_id: int = Field(gt=0, le=2**63 - 1)


@router.post("/artifacts/{asset_id}/import")
async def import_artifact(asset_id: UUID, data: ArtifactImportRequest, request: Request,
                          response: Response, current_user: ArtifactUser):
    from app.core.exceptions import ConversationNotFoundError

    workspace = terminal_workspace(request)
    response.headers["Cache-Control"] = "no-store"
    scope = RunScope(current_user.id, data.conversation_id)
    try:
        async with artifact_delivery(request).open_artifact(current_user.id, asset_id, preview=False) as (local, artifact):
            # The name is independent of model-provided paths. Keep the extension for existing file tools.
            extension = Path(artifact["filename"]).suffix.lower()
            if not extension.isascii() or not extension[1:].isalnum() or len(extension) > 14:
                extension = ""
            path = f"inputs/artifact-{asset_id}{extension}"
            with local.open("rb") as source:
                await workspace.import_artifact(scope, data.run_id, path, source, artifact["size_bytes"], artifact["sha256"])
        return {"path": path}
    except (AssetNotFoundError, ConversationNotFoundError):
        raise HTTPException(404, "产物或目标任务不可访问") from None
    except AssetVerificationBusy:
        raise HTTPException(409, "正式产物正在使用") from None
    except AssetVerificationUnavailable:
        raise HTTPException(503, "正式产物内容无法核实") from None
    except WorkspaceError as exc:
        raise public_workspace_error(exc) from None


class TemporaryFileRequest(BaseModel):
    path: str = Field(min_length=1, max_length=4096)


class TemporaryPublishRequest(TemporaryFileRequest):
    request_id: UUID
    title: str = Field(min_length=1, max_length=255)


def terminal_workspace(request: Request):
    artifact_delivery(request)
    workspace = getattr(request.app.state, "terminal_workspace", None)
    if workspace is None:
        raise HTTPException(503, "临时成果存储未启用")
    return workspace


def public_workspace_error(exc):
    if exc.code in {"workspace_expired", "not_found", "artifact_not_authorized", "workspace_not_authorized"}:
        return HTTPException(404, "成果已过期或不可访问")
    if exc.code in {"workspace_in_use", "artifact_publication_in_progress", "artifact_content_changed", "file_exists", "source_changed"}:
        return HTTPException(409, "成果正在使用或内容已变更")
    if exc.code in {"invalid_path", "invalid_output_path", "invalid_artifact_title", "artifact_sensitive_content", "artifact_invalid_content"}:
        return HTTPException(422, "成果的路径、格式或内容未通过检查")
    if exc.code in {"artifact_size_limit", "artifact_capacity_exceeded"}:
        return HTTPException(413, "超出正式产物大小或容量限制")
    return HTTPException(503, "成果存储暂时不可用")


@router.get("/artifacts/temporary/runs")
async def list_temporary_runs(request: Request, response: Response, current_user: ArtifactUser,
                              before: Annotated[int | None, Query(ge=1, le=2**63 - 1)] = None,
                              limit: Annotated[int, Query(ge=1, le=50)] = 20):
    response.headers["Cache-Control"] = "no-store"
    return await terminal_workspace(request).retained_runs(current_user.id, before=before, limit=limit)


@router.get("/artifacts/temporary/runs/{run_id:int}/files")
async def list_temporary_files(run_id: int, request: Request, response: Response, current_user: ArtifactUser):
    response.headers["Cache-Control"] = "no-store"
    try:
        listing = await terminal_workspace(request).retained_files(current_user.id, run_id)
    except WorkspaceError as exc:
        raise public_workspace_error(exc) from None
    secrets = known_model_secrets()
    listing["entries"] = [row for row in listing["entries"] if not any(secret in row["path"] for secret in secrets)]
    return listing


@router.get("/artifacts/temporary/runs/{run_id:int}/content")
async def read_temporary_file(run_id: int, request: Request, current_user: ArtifactUser,
                              path: Annotated[str, Query(min_length=1, max_length=4096)]):
    stack = AsyncExitStack()
    response = None
    try:
        target, filename, digest = await stack.enter_async_context(
            artifact_delivery(request).open_temporary(
                terminal_workspace(request), current_user.id, run_id, path,
                sensitive_values=known_model_secrets(),
            )
        )
        response = VerifiedFileResponse(
            target, stack, transfer_timeout=300, filename=filename, media_type="application/octet-stream",
            headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
                     "X-Artifact-SHA256": digest, "Content-Security-Policy": "default-src 'none'; sandbox"},
        )
        return response
    except AssetVerificationBusy:
        raise HTTPException(409, "成果正在使用，请稍后重试") from None
    except WorkspaceError as exc:
        raise public_workspace_error(exc) from None
    except OSError:
        raise HTTPException(503, "成果下载暂时不可用") from None
    finally:
        if response is None:
            with anyio.CancelScope(shield=True):
                await stack.aclose()


@router.post("/artifacts/temporary/runs/{run_id:int}/publish")
async def publish_temporary_file(run_id: int, data: TemporaryPublishRequest, request: Request,
                                 response: Response, current_user: ArtifactUser):
    response.headers["Cache-Control"] = "no-store"
    artifact_delivery(request)
    publication = getattr(request.app.state, "user_artifact_publication", None)
    if publication is None:
        raise HTTPException(503, "主动发布未启用")
    try:
        return await publication.publish_retained(current_user.id, run_id, data.request_id, data.path, data.title,
                                                  sensitive_values=known_model_secrets())
    except WorkspaceError as exc:
        raise public_workspace_error(exc) from None


@router.post("/artifacts/temporary/runs/{run_id:int}/discard", status_code=204)
async def discard_temporary_file(run_id: int, data: TemporaryFileRequest, request: Request, current_user: ArtifactUser):
    workspace = terminal_workspace(request)
    try:
        parts = relative_parts(data.path)
        if len(parts) < 2 or parts[0] != "outputs":
            raise WorkspaceError("invalid_output_path")
        async with workspace.retained_output(current_user.id, run_id) as backend:
            await backend.request("discard_output", current_user.id, run_id, path=data.path)
    except WorkspaceError as exc:
        raise public_workspace_error(exc) from None
    return Response(status_code=204, headers={"Cache-Control": "no-store"})


@router.get("/{asset_id}", response_model=AssetStatusResponse)
async def get_asset_status(
    asset_id: UUID,
    response: Response,
    current_user: Annotated[User, Depends(get_current_user)],
    asset_service: Annotated[AssetService, Depends(get_asset_service)],
):
    try:
        asset = await asset_service.get_status(current_user.id, asset_id)
    except AssetNotFoundError:
        raise HTTPException(status_code=404, detail="资源不存在") from None
    response.headers["Cache-Control"] = "no-store"
    reason = asset.verification_error
    return AssetStatusResponse(
        asset_id=asset.id,
        status=asset.status,
        verification_pending=asset.status == "verifying"
        and asset.verification_due_at is not None,
        reason=reason
        if reason
        in (
            "invalid_content",
            "object_changed",
            "unsupported_object",
            "verification_failed",
            "verification_interrupted",
        )
        else None,
    )


@router.get("/{asset_id}/content")
async def read_asset_content(
    asset_id: UUID,
    request: Request,
    current_user: Annotated[User, Depends(get_current_user)],
    asset_service: Annotated[AssetService, Depends(get_asset_service)],
):
    try:
        mime = await asset_service.preview_mime(current_user.id, asset_id)
    except AssetNotFoundError:
        raise HTTPException(404, "附件不存在或不可访问") from None
    except AssetSizeLimitError:
        raise HTTPException(413, "附件超出此预览接口的大小限制") from None

    stack = AsyncExitStack()
    try:
        path = await stack.enter_async_context(
            request.app.state.verified_assets.open_verified(
                user_id=current_user.id, asset_id=asset_id
            )
        )
        return VerifiedFileResponse(
            path, stack,
            media_type=mime,
            headers={
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": "default-src 'none'; sandbox",
            },
            filename="attachment.pdf" if mime == "application/pdf" else None,
        )
    except (AssetNotFoundError, AssetVerificationUnavailable):
        await stack.aclose()
        raise HTTPException(404, "附件不存在或不可访问") from None
    except BaseException:
        await stack.aclose()
        raise
