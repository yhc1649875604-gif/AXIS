import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Literal
from uuid import UUID, uuid4

import alibabacloud_oss_v2 as oss
import alibabacloud_oss_v2.aio as oss_aio
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
)

from app.assets.clients.asset_oss_reader import AssetObjectUnsupported, inspect_metadata
from app.assets.clients.sts_service import (
    StsService,
    StsUploadCredentials,
)
from app.assets.repositories.asset_repository import (
    create_pending_asset,
    finish_pending_asset,
    get_asset_by_id,
    get_ready_asset,
)
from app.core.asset_errors import AssetNotFoundError, AssetStateConflictError
from app.core.asset_policy import RAG_UPLOAD_RULES, UPLOAD_RULES
from app.core.config import settings
from app.rag.runtime.deployment import rag_source_prefix

logger = logging.getLogger(__name__)


class AssetNotUploadedError(Exception):
    pass


class AssetVerificationError(Exception):
    pass


class AssetStorageUnavailableError(Exception):
    pass


class UnsupportedAssetTypeError(Exception):
    pass


class AssetSizeLimitError(Exception):
    pass


class UploadAuthorizationError(Exception):
    pass


@dataclass(frozen=True)
class UploadInitResult:
    asset_id: UUID
    bucket: str
    region: str
    object_key: str
    upload_expires_at: datetime
    credentials: StsUploadCredentials


class AssetService:
    """OSS 资源业务服务。"""

    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        sts_service: StsService,
        oss_client: oss_aio.AsyncClient,
    ):
        self._session_factory = session_factory
        self._sts_service = sts_service
        self._oss_client = oss_client

    async def get_status(self, user_id: int, asset_id: UUID):
        async with self._session_factory() as db:
            asset = await get_asset_by_id(db, asset_id=asset_id, user_id=user_id)
        if asset is None:
            raise AssetNotFoundError
        return asset

    async def preview_mime(self, user_id: int, asset_id: UUID) -> str:
        async with self._session_factory() as db:
            asset = await get_ready_asset(db, asset_id=asset_id, user_id=user_id)
        if asset is None:
            raise AssetNotFoundError
        if not asset.size_bytes or asset.size_bytes > 10 * 1024**2:
            raise AssetSizeLimitError
        return asset.mime_type

    async def initialize_upload(
        self,
        *,
        user_id: int,
        mime_type: str,
        size_bytes: int,
        rag_document: bool = False,
    ) -> UploadInitResult:
        """创建待上传资源并签发对象级 STS 凭证。"""

        mime_type = mime_type.strip().lower()

        rule = (RAG_UPLOAD_RULES if rag_document else UPLOAD_RULES).get(mime_type)
        if rule is None:
            raise UnsupportedAssetTypeError("不支持该文件类型")

        extension, max_size = rule

        if not 0 < size_bytes <= max_size:
            raise AssetSizeLimitError("文件大小超出该类型的上传限制")

        # 资源 ID 和 OSS 路径由服务端生成
        # 用户不能自行指定 Bucket、目录或对象名称
        asset_id = uuid4()
        prefix = rag_source_prefix(user_id) if rag_document else f"assets/{user_id}/"
        object_key = f"{prefix}{asset_id.hex}{extension}"

        # 先调用 STS，避免在网络请求期间持有数据库事务
        try:
            credentials = await self._sts_service.issue_upload_credentials(
                object_key=object_key,
            )
        except Exception as exc:
            # SDK 异常内容可能含敏感请求信息，只记录异常类别。
            logger.warning("STS 临时上传凭证签发失败 kind=%s", type(exc).__name__)

            # 对外仍返回统一业务异常，不暴露 SDK 内部细节
            raise UploadAuthorizationError("OSS 上传授权暂时不可用") from exc

        # 资源有效期使用 STS 实际返回的过期时间
        upload_expires_at = datetime.fromisoformat(
            credentials.expiration.replace("Z", "+00:00")
        )

        # 事务成功提交后，才允许向前端返回临时凭证
        # STS 失败时不会产生 pending 记录
        async with self._session_factory.begin() as db:
            await create_pending_asset(
                db,
                asset_id=asset_id,
                user_id=user_id,
                bucket=settings.oss_bucket,
                object_key=object_key,
                declared_mime_type=mime_type,
                declared_size_bytes=size_bytes,
                upload_expires_at=upload_expires_at,
            )

        return UploadInitResult(
            asset_id=asset_id,
            bucket=settings.oss_bucket,
            region=settings.oss_region,
            object_key=object_key,
            upload_expires_at=upload_expires_at,
            credentials=credentials,
        )

    async def complete_upload(
        self,
        *,
        user_id: int,
        asset_id: UUID,
    ) -> Literal["verifying", "ready", "rejected"]:
        """核验 OSS 对象基础信息，进入内容验证阶段。"""

        # 第一阶段：查询资源归属和业务状态
        async with self._session_factory() as db:
            asset = await get_asset_by_id(
                db,
                asset_id=asset_id,
                user_id=user_id,
            )

            if asset is None:
                raise AssetNotFoundError("资源不存在")

            # 重复确认不应重复执行状态变更
            if asset.status in ("verifying", "ready", "rejected"):
                return asset.status

            if asset.status != "pending":
                raise AssetStateConflictError("当前资源状态不允许确认上传")

            bucket = asset.bucket
            object_key = asset.object_key
            declared_size = asset.declared_size_bytes
            declared_type = asset.declared_mime_type

        # 第二阶段：查询 OSS，不在网络请求期间持有数据库事务
        try:
            metadata = await self._oss_client.head_object(
                oss.HeadObjectRequest(
                    bucket=bucket,
                    key=object_key,
                )
            )

        except oss.exceptions.OperationError as exc:
            detail = exc.unwrap()

            if (
                isinstance(detail, oss.exceptions.ServiceError)
                and detail.code == "NoSuchKey"
            ):
                raise AssetNotUploadedError("OSS 中尚未找到该文件") from exc

            raise AssetStorageUnavailableError("OSS 元数据查询失败") from exc

        except Exception as exc:
            raise AssetStorageUnavailableError("OSS 服务暂时不可用") from exc

        # 第三阶段：校验实际文件大小和声明值
        try:
            snapshot = inspect_metadata(metadata)
        except AssetObjectUnsupported:
            snapshot = None
        valid = (
            snapshot is not None
            and snapshot.size == declared_size
            and snapshot.mime == declared_type
        )

        # 数据不一致，拒绝该资源
        # Content-Type 仅是元数据，不代表真实内容已经安全
        if not valid:
            async with self._session_factory.begin() as db:
                changed = await finish_pending_asset(
                    db,
                    asset_id=asset_id,
                    user_id=user_id,
                    status="rejected",
                )

            if not changed:
                raise AssetStateConflictError("资源状态已被其他请求修改")

            raise AssetVerificationError("OSS 文件大小或声明类型与上传申请不一致")

        # 在同一事务保存确认基线并入队，HTTP 返回后由独立 Worker 验证。
        assert snapshot is not None
        async with self._session_factory.begin() as db:
            changed = await finish_pending_asset(
                db,
                asset_id=asset_id,
                user_id=user_id,
                status="verifying",
                mime_type=snapshot.mime,
                size_bytes=snapshot.size,
                object_version_id=snapshot.version,
                oss_etag=snapshot.etag,
            )

        if not changed:
            async with self._session_factory() as db:
                latest = await get_asset_by_id(db, asset_id=asset_id, user_id=user_id)
            if latest and latest.status in ("verifying", "ready", "rejected"):
                return latest.status
            raise AssetStateConflictError("资源状态已被其他请求修改")

        return "verifying"
