import asyncio
import hmac
import logging
from contextlib import ExitStack, asynccontextmanager
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.assets.models.artifact import Artifact
from app.assets.models.asset import Asset
from app.assets.repositories.artifact_repository import (
    ARTIFACT_IDENTITY_CHANGED, artifact_metadata, lock_artifact_capacity, published_artifacts,
)
from app.assets.clients.asset_oss_reader import (
    AssetObjectChanged,
    AssetObjectUnsupported,
    AssetTransferError,
    ObjectSnapshot,
    OssAssetReader,
    object_version,
    run_asset_io,
)
from app.core.asset_errors import AssetNotFoundError, AssetStateConflictError
from app.core.asset_policy import RAG_UPLOAD_RULES, UPLOAD_RULES
from app.assets.repositories.asset_repository import (
    asset_verification_lock,
    claim_asset_job,
    finish_verifying_asset,
    get_asset_by_id,
    get_ready_asset,
)
from app.assets.services.asset_validator import InvalidAssetContent, validate_local_file
from app.workspace.services.files import ARTIFACT_BYTES

logger = logging.getLogger(__name__)
VerificationStatus = Literal["ready", "rejected"]
DELETE_VERIFIED = "artifact_delete_verified"


class AssetVerificationUnavailable(Exception):
    """资源仍待验证或暂时不可读取。"""


class AssetVerificationBusy(AssetVerificationUnavailable):
    pass


class AssetVerificationService:
    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        lock_engine: AsyncEngine,
        reader: OssAssetReader,
        timeout: float = 105,
    ):
        self._sessions = session_factory
        self._lock_engine = lock_engine
        self._reader = reader
        self._timeout = timeout
        self._artifact_reads = asyncio.Semaphore(4)

    def _check_scope(self, asset):
        is_rag_original = asset.object_key.startswith(f"assets/{asset.user_id}/rag/")
        rule = (RAG_UPLOAD_RULES if is_rag_original else UPLOAD_RULES).get(
            asset.mime_type or ""
        )
        if (
            asset.bucket != self._reader.bucket
            or not asset.object_key.startswith(f"assets/{asset.user_id}/")
            or not rule
            or (is_rag_original and not asset.object_key.endswith(rule[0]))
            or not asset.size_bytes
            or not 0 < asset.size_bytes <= rule[1]
        ):
            raise AssetObjectUnsupported

    @staticmethod
    def _snapshot(asset) -> ObjectSnapshot:
        if not asset.oss_etag:
            raise AssetObjectUnsupported
        return ObjectSnapshot(
            asset.oss_etag,
            asset.size_bytes,
            asset.mime_type,
            object_version(asset.object_version_id),
        )

    async def verify(self, *, user_id: int, asset_id: UUID) -> VerificationStatus:
        async with asset_verification_lock(self._lock_engine, asset_id) as locked:
            if not locked:
                raise AssetVerificationBusy("资源正在验证")
            async with self._sessions.begin() as db:
                asset = await get_asset_by_id(db, asset_id=asset_id, user_id=user_id)
                if asset is None:
                    raise AssetNotFoundError("资源不存在")
                if asset.status in ("ready", "rejected"):
                    return asset.status
                if asset.status != "verifying":
                    raise AssetStateConflictError("资源不在验证状态")
                now = await db.scalar(select(func.now()))
                if asset.verification_due_at is None or asset.verification_due_at > now:
                    raise AssetVerificationBusy("资源不在当前可处理范围")
                if asset.verification_attempts or not asset.oss_etag:
                    reason = (
                        "verification_interrupted"
                        if asset.oss_etag
                        else "unsupported_object"
                    )
                    if not await finish_verifying_asset(
                        db, asset=asset, status="rejected", reason=reason
                    ):
                        raise AssetStateConflictError("验证期间资源已变更")
                    logger.warning(
                        "asset_verification_closed asset_id=%s reason=%s",
                        asset_id,
                        reason,
                    )
                    return "rejected"
                asset = await claim_asset_job(
                    db, asset, timedelta(seconds=self._timeout + 30)
                )
                if asset is None:
                    raise AssetVerificationBusy("验证任务已更新")

            digest = None
            reason = None
            try:
                async with asyncio.timeout(self._timeout):
                    self._check_scope(asset)
                    with TemporaryDirectory(prefix="asset-verify-") as directory:
                        path = Path(directory) / "object"
                        candidate = await self._reader.download(
                            asset.object_key, self._snapshot(asset), path
                        )
                        await validate_local_file(path, asset.mime_type)
                        digest = candidate
            except InvalidAssetContent:
                reason = "invalid_content"
            except AssetObjectChanged:
                reason = "object_changed"
            except AssetObjectUnsupported:
                reason = "unsupported_object"
            except Exception as exc:
                reason = "verification_failed"
                logger.warning(
                    "asset_verification_failed asset_id=%s kind=%s",
                    asset_id,
                    type(exc).__name__,
                )

            verdict: VerificationStatus = "rejected" if reason else "ready"
            async with self._sessions.begin() as db:
                changed = await finish_verifying_asset(
                    db, asset=asset, status=verdict, sha256=digest, reason=reason
                )
            if not changed:
                raise AssetStateConflictError("资源在验证期间已变更")
            logger.info(
                "资源格式验证完成 asset_id=%s status=%s reason=%s",
                asset_id,
                verdict,
                reason,
            )
            return verdict

    async def list_artifacts(self, user_id: int, *, before: UUID | None, limit: int):
        query = published_artifacts(user_id, self._reader.bucket)
        if before is not None:
            query = query.where(Asset.id < before)
        async with self._sessions() as db:
            rows = (await db.execute(query.order_by(Asset.id.desc()).limit(limit + 1))).all()
        return {
            "items": [artifact_metadata(*row) for row in rows[:limit]],
            "next_cursor": rows[limit - 1][1].id if len(rows) > limit else None,
        }

    async def _published_artifact(self, user_id: int, asset_id: UUID):
        async with self._sessions() as db:
            row = (await db.execute(published_artifacts(user_id, self._reader.bucket)
                                    .where(Artifact.asset_id == asset_id))).one_or_none()
        if row is None:
            raise AssetNotFoundError("正式产物不可访问")
        artifact, asset = row
        if not asset.size_bytes or asset.size_bytes > ARTIFACT_BYTES:
            raise AssetNotFoundError("正式产物不可访问")
        return artifact, asset

    async def artifact_info(self, user_id: int, asset_id: UUID) -> dict:
        async with self._sessions() as db:
            row = (await db.execute(published_artifacts(user_id, self._reader.bucket, include_deleted=True)
                                    .where(Artifact.asset_id == asset_id))).one_or_none()
        if row is None:
            raise AssetNotFoundError("正式产物不可访问")
        return artifact_metadata(*row)

    async def delete_artifact(self, user_id: int, asset_id: UUID) -> str:
        query = published_artifacts(user_id, self._reader.bucket, include_deleted=True).where(Artifact.asset_id == asset_id)
        async with asset_verification_lock(self._lock_engine, asset_id) as locked:
            if not locked:
                raise AssetVerificationBusy("正式产物正在使用")
            async with self._sessions.begin() as db:
                row = (await db.execute(query.with_for_update(of=(Artifact, Asset)))).one_or_none()
                if row is None:
                    raise AssetNotFoundError("正式产物不可访问")
                artifact, asset = row
                if asset.status == "expired":
                    return "deleted"
                if artifact.deleted_at is None:
                    artifact.deleted_at = await db.scalar(select(func.clock_timestamp()))
            expected = self._snapshot(asset)
            try:
                async with asyncio.timeout(self._timeout):
                    exists = await self._reader.prepare_artifact_delete(asset.object_key, expected, asset.verified_sha256)
                    if exists:
                        # Persist proof before the externally visible side effect.
                        async with self._sessions.begin() as db:
                            row = (await db.execute(query.with_for_update(of=(Artifact, Asset)))).one_or_none()
                            if row is None:
                                raise AssetNotFoundError("正式产物不可访问")
                            current = row[1]
                            if self._snapshot(current) != expected or current.verified_sha256 != asset.verified_sha256:
                                raise AssetObjectChanged
                            current.verification_error = DELETE_VERIFIED
                        await self._reader.delete_verified_artifact(asset.object_key, expected)
                    elif asset.verification_error != DELETE_VERIFIED:
                        return "cleanup_pending"
            except AssetObjectChanged:
                # A positive identity mismatch invalidates any earlier deletion proof.
                async with self._sessions.begin() as db:
                    current = await db.get(Asset, asset_id, with_for_update=True)
                    current.verification_error = "artifact_delete_identity_changed"
                return "cleanup_pending"
            except (AssetTransferError, AssetObjectUnsupported, TimeoutError, OSError) as exc:
                logger.warning("artifact_delete_pending asset_id=%s reason=%s", asset_id, type(exc).__name__)
                return "cleanup_pending"
            async with self._sessions.begin() as db:
                await lock_artifact_capacity(db)
                current = await db.get(Asset, asset_id, with_for_update=True)
                current.status = "expired"
            return "deleted"

    @asynccontextmanager
    async def _read_slot(self):
        if self._artifact_reads.locked():
            raise AssetVerificationBusy("成果读取繁忙")
        async with self._artifact_reads:
            yield

    @asynccontextmanager
    async def open_temporary(self, workspace, user_id: int, run_id: int, path: str, *, sensitive_values):
        from app.assets.services.artifact_publication import content_digest, preallocate_snapshot, publication_names
        from app.workspace.services.files import WorkspaceError

        filename, _ = publication_names(path, "下载")
        if any(secret in filename for secret in sensitive_values):
            raise WorkspaceError("artifact_sensitive_content")
        async with self._read_slot(), workspace.retained_output(user_id, run_id) as backend:
            with TemporaryDirectory(prefix="axis-download-") as directory:
                target = Path(directory) / "object"
                with ExitStack() as copy:
                    def open_output(size):
                        if not 0 < size <= ARTIFACT_BYTES:
                            raise WorkspaceError("artifact_size_limit")
                        stream = copy.enter_context(target.open("xb"))
                        preallocate_snapshot(stream.fileno(), size)
                        return stream

                    size = await backend.request("export_output", user_id, run_id, path=path, output=open_output)
                if not target.exists() or target.stat().st_size != size:
                    raise WorkspaceError("output_changed")
                with target.open("rb") as stream:
                    digest = await run_asset_io(content_digest, stream, sensitive_values)
                async with workspace.sessions() as db:
                    await workspace.require_retained(db, user_id, run_id)
                yield target, filename, digest.hex()

    @asynccontextmanager
    async def open_artifact(self, user_id: int, asset_id: UUID, *, preview: bool):
        await self._published_artifact(user_id, asset_id)
        async with self._read_slot(), asset_verification_lock(self._lock_engine, asset_id) as locked:
            if not locked:
                raise AssetVerificationBusy("正式产物正在使用")
            artifact, asset = await self._published_artifact(user_id, asset_id)
            if preview and asset.size_bytes > 10 * 1024**2:
                raise AssetObjectUnsupported

            async def current_asset():
                return (await self._published_artifact(user_id, asset_id))[1]

            async with self._verified_copy(asset, current_asset, artifact=True) as path:
                yield path, {**artifact_metadata(artifact, asset), "sha256": asset.verified_sha256.hex()}

    @asynccontextmanager
    async def open_verified(self, *, user_id: int, asset_id: UUID):
        """验证普通上传资产。正式产物始终走专用授权入口。"""
        async def current_asset():
            async with self._sessions() as db:
                return await get_ready_asset(db, asset_id=asset_id, user_id=user_id)

        asset = await current_asset()
        if asset is None:
            raise AssetNotFoundError("资源不存在或未通过验证")
        async with self._verified_copy(asset, current_asset, check_scope=True) as path:
            yield path

    @asynccontextmanager
    async def _verified_copy(self, asset: Asset, current_asset, *, check_scope=False, artifact=False):
        with TemporaryDirectory(prefix="asset-read-") as directory:
            path = Path(directory) / "object"
            try:
                if check_scope:
                    self._check_scope(asset)
                async with asyncio.timeout(self._timeout):
                    digest = await self._reader.download(
                        asset.object_key, self._snapshot(asset), path
                    )
                if not hmac.compare_digest(digest, asset.verified_sha256):
                    raise AssetObjectChanged
            except AssetObjectChanged:
                if artifact:
                    async with self._sessions.begin() as db:
                        current = await db.get(Asset, asset.id, with_for_update=True)
                        if current is not None and current.status == "ready" and current.verified_sha256 == asset.verified_sha256:
                            current.verification_error = ARTIFACT_IDENTITY_CHANGED
                raise AssetVerificationUnavailable("已验资源对象身份已变化") from None
            except Exception as exc:
                logger.warning("已验资源读取受阻 asset_id=%s kind=%s", asset.id, type(exc).__name__)
                raise AssetVerificationUnavailable("已验资源内容无法核实") from None
            try:
                latest = await current_asset()
                if (
                    latest is None
                    or latest.bucket != asset.bucket
                    or latest.object_key != asset.object_key
                    or self._snapshot(latest) != self._snapshot(asset)
                    or not hmac.compare_digest(digest, latest.verified_sha256)
                ):
                    raise AssetObjectChanged
            except Exception as exc:
                logger.warning(
                    "已验资源读取受阻 asset_id=%s kind=%s", asset.id, type(exc).__name__
                )
                raise AssetVerificationUnavailable("已验资源内容无法核实") from None
            yield path
