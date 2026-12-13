from datetime import datetime, timedelta
from typing import Literal
from uuid import UUID

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from app.assets.models.artifact import ARTIFACT_PREFIX
from app.assets.models.asset import Asset
from app.db.advisory_lock import session_advisory_lock


async def create_pending_asset(
    db: AsyncSession,
    *,
    asset_id: UUID,
    user_id: int,
    bucket: str,
    object_key: str,
    declared_mime_type: str,
    declared_size_bytes: int,
    upload_expires_at: datetime,
) -> Asset:
    """创建待上传的资源记录。"""

    asset = Asset(
        id=asset_id,
        user_id=user_id,
        bucket=bucket,
        object_key=object_key,
        declared_mime_type=declared_mime_type,
        declared_size_bytes=declared_size_bytes,
        upload_expires_at=upload_expires_at,
        status="pending",
    )

    db.add(asset)

    # 执行 INSERT，但不提交事务
    await db.flush()

    return asset


async def get_asset_by_id(
    db: AsyncSession,
    *,
    asset_id: UUID,
    user_id: int,
) -> Asset | None:
    """按资源ID和当前用户ID查询，防止越权访问。"""

    stmt = select(Asset).where(
        Asset.id == asset_id,
        Asset.user_id == user_id,
        ~Asset.object_key.startswith("rag/"),
        ~Asset.object_key.startswith(ARTIFACT_PREFIX),
    )

    result = await db.execute(stmt)
    return result.scalar_one_or_none()


async def get_ready_asset(
    db: AsyncSession,
    *,
    asset_id: UUID,
    user_id: int,
) -> Asset | None:
    """只获取当前用户已通过验证的资源。"""

    stmt = select(Asset).where(
        Asset.id == asset_id,
        Asset.user_id == user_id,
        ~Asset.object_key.startswith("rag/"),
        ~Asset.object_key.startswith(ARTIFACT_PREFIX),
        Asset.status == "ready",
        Asset.oss_etag.is_not(None),
        Asset.verified_sha256.is_not(None),
    )

    result = await db.execute(stmt)
    return result.scalar_one_or_none()


async def finish_pending_asset(
    db: AsyncSession,
    *,
    asset_id: UUID,
    user_id: int,
    status: Literal["verifying", "rejected"],
    mime_type: str | None = None,
    size_bytes: int | None = None,
    object_version_id: str | None = None,
    oss_etag: str | None = None,
) -> bool:
    """仅允许将当前用户的 pending 资源更新为验证结果。"""

    values = {
        "status": status,
        "updated_at": func.now(),
    }

    if status == "verifying":
        if not oss_etag:
            raise ValueError("上传确认必须保存 ETag")
        # 只有校验通过的元数据才进入正式资源记录
        values.update(
            mime_type=mime_type,
            size_bytes=size_bytes,
            object_version_id=object_version_id,
            oss_etag=oss_etag,
            verification_due_at=func.now(),
        )

    stmt = (
        update(Asset)
        .where(
            Asset.id == asset_id,
            Asset.user_id == user_id,
            ~Asset.object_key.startswith("rag/"),
            ~Asset.object_key.startswith(ARTIFACT_PREFIX),
            Asset.status == "pending",
        )
        .values(**values)
        .returning(Asset.id)
    )

    result = await db.execute(stmt)

    # 如果返回 None，可能已经被其他并发请求更新
    return result.scalar_one_or_none() is not None


def asset_verification_lock(engine: AsyncEngine, asset_id: UUID):
    # 极少数低位碰撞只会暂时串行化两个资产。
    return session_advisory_lock(engine, int.from_bytes(asset_id.bytes[-8:], "big", signed=True))


async def finish_verifying_asset(
    db: AsyncSession,
    *,
    asset: Asset,
    status: Literal["ready", "rejected"],
    sha256: bytes | None = None,
    reason: str | None = None,
) -> bool:
    if status == "ready" and (
        not asset.oss_etag or sha256 is None or len(sha256) != 32
    ):
        raise ValueError("ready 必须包含完整验证证据")
    # 状态、验证证据和任务结案在同一条 UPDATE 中提交。
    stmt = (
        update(Asset)
        .where(*verification_identity(asset))
        .values(
            status=status,
            verified_sha256=sha256,
            verification_due_at=None,
            verification_error=reason,
            updated_at=func.now(),
        )
        .returning(Asset.id)
    )
    return (await db.execute(stmt)).scalar_one_or_none() is not None


def verification_identity(asset: Asset):
    return (
        Asset.id == asset.id,
        Asset.user_id == asset.user_id,
        Asset.status == "verifying",
        Asset.bucket == asset.bucket,
        Asset.object_key == asset.object_key,
        Asset.object_version_id == asset.object_version_id,
        Asset.oss_etag == asset.oss_etag,
        Asset.mime_type == asset.mime_type,
        Asset.size_bytes == asset.size_bytes,
        Asset.verification_attempts == asset.verification_attempts,
    )


async def due_asset_jobs(db: AsyncSession, bucket: str, limit: int, *, rag_originals=False):
    rag_path = Asset.object_key.regexp_match(r"^assets/[0-9]+/rag/")
    stmt = (
        select(Asset.id, Asset.user_id)
        .where(
            Asset.bucket == bucket,
            rag_path if rag_originals else ~rag_path,
            ~Asset.object_key.startswith("rag/"),
            ~Asset.object_key.startswith(ARTIFACT_PREFIX),
            Asset.status == "verifying",
            Asset.verification_due_at <= func.now(),
        )
        .order_by(Asset.verification_due_at, Asset.id)
        .limit(limit)
    )
    return (await db.execute(stmt)).all()


async def claim_asset_job(
    db: AsyncSession, asset: Asset, deadline: timedelta
) -> Asset | None:
    # 保留一次开始标识与超时点，进程中断后只收敛状态，不重新下载。
    stmt = (
        update(Asset)
        .where(*verification_identity(asset), Asset.verification_due_at <= func.now())
        .values(
            verification_attempts=1,
            verification_due_at=func.now() + deadline,
            updated_at=func.now(),
        )
        .returning(Asset)
    )
    return (await db.execute(stmt)).scalar_one_or_none()
