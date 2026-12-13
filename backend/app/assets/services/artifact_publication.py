"""Reserve, reconcile and publish a protected Workspace output through Asset/OSS."""

import hashlib
import os
import struct
import sys
import mimetypes
import unicodedata
from contextlib import ExitStack, asynccontextmanager
from errno import ENOSPC
from fcntl import LOCK_EX, fcntl, flock
from tempfile import gettempdir, mkstemp
from uuid import NAMESPACE_URL, uuid5

from sqlalchemy import func, select

from app.assets.clients.asset_oss_reader import (
    AssetAccessDenied,
    AssetObjectChanged,
    AssetObjectUnsupported,
    AssetTransferError,
    AssetTransientReadError,
    run_asset_io,
)
from app.assets.models.artifact import ARTIFACT_PREFIX, PUBLISH_ARTIFACT, Artifact
from app.assets.models.asset import Asset
from app.auth.models.user import User
from app.assets.repositories.artifact_repository import (
    ARTIFACT_RECHECK_BLOCKED,
    ARTIFACT_RECHECK_DELAY,
    ARTIFACT_RECHECK_PENDING,
    artifact_by_execution,
    artifact_usage,
    lock_artifact_capacity,
)
from app.assets.repositories.asset_repository import asset_verification_lock
from app.assets.services.asset_validator import (
    IMAGE_FORMATS,
    MEDIA_FORMATS,
    RAG_OPEN_XML,
    RAG_TEXT,
    AssetValidatorUnavailable,
    InvalidAssetContent,
    validate_snapshot,
)
from app.conversation.repositories.conversation_repository import require_owner
from app.core.agent_run_state import RunProtocol
from app.core.exceptions import ChatRunError
from app.harness.services.harness_approvals import publication_plan
from app.harness.models.run_execution import RunExecution
from app.harness.repositories.agent_run_repository import get_run
from app.harness.services.harness_scheduling import HarnessScheduling
from app.harness.services.run_execution_service import MAX_ATTEMPTS
from app.workspace.services.files import ARTIFACT_BYTES, WorkspaceError, relative_parts

ARTIFACT_COUNT = 50
ARTIFACT_USER_BYTES = 5 * 1024**3
CHECKED_FORMATS = {
    *IMAGE_FORMATS,
    *MEDIA_FORMATS,
    *RAG_OPEN_XML,
    *RAG_TEXT,
    "application/pdf",
    "image/tiff",
}


def asset_id_for(execution_id):
    return uuid5(NAMESPACE_URL, f"axis:artifact:{execution_id}")


def publication_names(path, title):
    parts = relative_parts(path)
    if len(parts) < 2 or parts[0] != "outputs":
        raise WorkspaceError("invalid_output_path")
    title = title.strip()
    if not 0 < len(title) <= 255 or any(
        unicodedata.category(char).startswith("C") for char in title
    ):
        raise WorkspaceError("invalid_artifact_title")
    filename = parts[-1]
    if any(unicodedata.category(char).startswith("C") for char in filename):
        raise WorkspaceError("invalid_output_path")
    return filename, title


def preallocate_snapshot(fd, size):
    if hasattr(os, "posix_fallocate"):
        os.posix_fallocate(fd, 0, size)
    elif sys.platform == "darwin":
        # Darwin sys/fcntl.h: F_PREALLOCATE, F_ALLOCATEALL, F_PEOFPOSMODE, fstore_t.
        allocation = fcntl(fd, 42, struct.pack("@Iiqqq", 4, 3, 0, size, 0))
        if struct.unpack("@Iiqqq", allocation)[-1] < size:
            raise OSError(ENOSPC, "snapshot preallocation incomplete")
    else:
        raise WorkspaceError("artifact_snapshot_storage_unsupported")
    if os.fstat(fd).st_blocks * 512 < size:
        raise WorkspaceError("artifact_snapshot_storage_unsupported")


def reserve_snapshot(stack, size, *, host_disk_reserve_bytes, directory=None):
    if not 0 < size <= ARTIFACT_BYTES:
        raise WorkspaceError("artifact_size_limit")
    directory = gettempdir() if directory is None else directory
    try:
        # Serialize the free-space check and physical allocation on this host.
        # The existing elected Worker and tool slots bound concurrent snapshots;
        # no new durable storage ledger or periodic sweep is needed.
        with ExitStack() as admission:
            directory_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
            admission.callback(os.close, directory_fd)
            flock(directory_fd, LOCK_EX)
            available = os.fstatvfs(directory_fd)
            block = available.f_frsize
            needed = ((size + block - 1) // block) * block
            if available.f_bavail * block < host_disk_reserve_bytes + needed:
                raise WorkspaceError("artifact_snapshot_capacity_exceeded")
            fd, path = mkstemp(prefix="axis-artifact-", dir=directory)
            with ExitStack() as opening:
                opening.callback(os.unlink, path)
                writer = stack.enter_context(os.fdopen(fd, "wb"))
                reader = stack.enter_context(open(path, "rb"))
            # No named file contains data, even if the Worker is killed during copy.
            preallocate_snapshot(writer.fileno(), size)
            available = os.fstatvfs(directory_fd)
            if available.f_bavail * available.f_frsize < host_disk_reserve_bytes:
                raise WorkspaceError("artifact_snapshot_capacity_exceeded")
            return writer, reader
    except OSError as exc:
        if exc.errno == ENOSPC:
            raise WorkspaceError("artifact_snapshot_capacity_exceeded") from exc
        raise WorkspaceError("artifact_snapshot_storage_unavailable") from exc


def content_digest(stream, sensitive_values):
    needles = tuple(value.encode() for value in sensitive_values if value)
    overlap = max(map(len, needles), default=1) - 1
    digest = hashlib.sha256()
    tail = b""
    stream.seek(0)
    while data := stream.read(128 * 1024):
        window = tail + data
        if any(needle in window for needle in needles):
            raise WorkspaceError("artifact_sensitive_content")
        digest.update(data)
        tail = window[-overlap:] if overlap else b""
    return digest.digest()


def artifact_result(artifact, asset):
    return {
        "artifact_id": str(artifact.asset_id),
        "filename": artifact.filename,
        "mime_type": asset.mime_type,
        "size_bytes": asset.size_bytes,
        "sha256": asset.verified_sha256.hex(),
        "format_checked": asset.mime_type in CHECKED_FORMATS,
    }


def seal_artifact(artifact, asset, digest, snapshot):
    asset.status = "ready"
    asset.mime_type, asset.size_bytes = snapshot.mime, snapshot.size
    asset.oss_etag, asset.object_version_id = snapshot.etag, snapshot.version
    asset.verified_sha256 = digest
    asset.updated_at = func.clock_timestamp()
    artifact.published_at = func.clock_timestamp()
    artifact.expected_sha256 = None


async def checked_publication(local, filename, sensitive_values):
    mime = mimetypes.guess_type(filename, strict=False)[0] or "application/octet-stream"
    if mime in CHECKED_FORMATS:
        try:
            await validate_snapshot(local, mime)
        except InvalidAssetContent as exc:
            raise WorkspaceError("artifact_invalid_content") from exc
        except AssetValidatorUnavailable as exc:
            raise WorkspaceError("artifact_validation_unavailable") from exc
    return mime, await run_asset_io(content_digest, local, sensitive_values)


class ArtifactPublication:
    def __init__(
        self,
        sessions,
        engine,
        workspace,
        storage,
        *,
        platform_bytes,
        host_disk_reserve_bytes,
    ):
        if platform_bytes <= 0:
            raise ValueError("必须配置平台正式产物容量")
        self.sessions = sessions
        self.engine = engine
        self.workspace = workspace
        self.storage = storage
        if host_disk_reserve_bytes <= 0:
            raise ValueError("必须使用已配置的 H17 宿主机磁盘保留值")
        self.platform_bytes = platform_bytes
        self.host_disk_reserve_bytes = host_disk_reserve_bytes

    async def require_execution(self, db, scope, execution):
        await require_owner(db, scope, lock=True)
        run = await get_run(
            db, scope, run_id=execution.run_id, include_children=True, lock=True
        )
        if (
            run is None
            or run.generation != execution.run_generation
            or run.status != "running"
            or run.protocol_version != RunProtocol.HARNESS
        ):
            raise WorkspaceError("artifact_not_authorized")
        tracked = await db.get(
            RunExecution, (execution.execution_id, execution.attempt)
        )
        if (
            tracked is None
            or tracked.run_id != run.id
            or tracked.kind != "tool"
            or tracked.operation != PUBLISH_ARTIFACT
            or tracked.status != "running"
        ):
            raise WorkspaceError("artifact_not_authorized")
        if (
            tracked.run_generation != run.generation
            or run.lease_expires_at is None
            or run.lease_expires_at <= await db.scalar(select(func.clock_timestamp()))
        ):
            raise WorkspaceError("artifact_not_authorized")
        return await self.publication_root(db, run)

    @staticmethod
    async def publication_root(db, run, *, checking_receipt=False):
        if checking_receipt:
            from app.conversation.services.user_memory_service import require_memory_generation

            await HarnessScheduling.ensure_operation_allowed(db, run, checking_receipt=True)
            await require_memory_generation(db, run.user_id, run.memory_generation)
        else:
            await HarnessScheduling.ensure_execution_allowed(db, run)
        root = run.parent_run_id or run.id
        if run.parent_run_id is not None:
            if PUBLISH_ARTIFACT not in run.subagent_spec.get("tools", ()):
                raise WorkspaceError("artifact_not_authorized")
        try:
            approved = await publication_plan(db, root)
        except ChatRunError as exc:
            raise WorkspaceError(exc.code) from exc
        if approved is not None and (
            approved.consumed_at is None
            or (run.parent_run_id is not None and approved.decided_at > run.created_at)
        ):
            raise WorkspaceError("planning_required")
        return root

    async def reserve(self, scope, execution, filename, title, size, mime, digest):
        if not 0 < size <= ARTIFACT_BYTES:
            raise WorkspaceError("artifact_size_limit")
        async with self.sessions.begin() as db:
            await lock_artifact_capacity(db)
            root = await self.require_execution(db, scope, execution)
            return await self._reserve(db, scope.user_id, root, execution.run_id, execution.execution_id,
                                       filename, title, size, mime, digest)

    async def _reserve(self, db, user_id, root, run_id, execution_id, filename, title, size, mime, digest):
        existing = await artifact_by_execution(
            db, execution_id, lock=True
        )
        if existing is not None:
            artifact, asset = existing
            if (
                artifact.run_id != run_id
                or asset.user_id != user_id
                or artifact.deleted_at is not None
                or artifact.filename != filename
                or artifact.title != title
                or asset.declared_size_bytes != size
                or asset.declared_mime_type != mime
                or (asset.verified_sha256 or artifact.expected_sha256) != digest
            ):
                raise WorkspaceError("artifact_content_changed")
            return asset.object_key
        count, owner_bytes, platform_bytes = await artifact_usage(
            db, root, user_id
        )
        if (
            count >= ARTIFACT_COUNT
            or owner_bytes + size > ARTIFACT_USER_BYTES
            or platform_bytes + size > self.platform_bytes
        ):
            raise WorkspaceError("artifact_capacity_exceeded")
        asset_id = asset_id_for(execution_id)
        object_key = f"{ARTIFACT_PREFIX}{user_id}/{asset_id}"
        db.add(
            Asset(
                id=asset_id,
                user_id=user_id,
                bucket=self.storage.bucket,
                object_key=object_key,
                declared_mime_type=mime,
                declared_size_bytes=size,
                status="verifying",
                upload_expires_at=func.clock_timestamp(),
            )
        )
        await db.flush()
        db.add(
            Artifact(
                asset_id=asset_id,
                run_id=run_id,
                execution_id=execution_id,
                filename=filename,
                title=title,
                expected_sha256=digest,
            )
        )
        return object_key

    async def finalize(self, scope, execution, digest, snapshot):
        async with self.sessions.begin() as db:
            await self.require_execution(db, scope, execution)
            artifact, asset = await artifact_by_execution(
                db, execution.execution_id, lock=True
            )
            if artifact.deleted_at is not None or asset.user_id != scope.user_id:
                raise WorkspaceError("artifact_not_authorized")
            if artifact.published_at is not None:
                return artifact_result(artifact, asset)
            if (
                artifact.expected_sha256 != digest
                or asset.bucket != self.storage.bucket
            ):
                raise WorkspaceError("artifact_content_changed")
            seal_artifact(artifact, asset, digest, snapshot)
            return artifact_result(artifact, asset)

    async def recover_expired(self, scope, candidate, *, require_worker):
        """Recheck registered objects, leaving an unresolved Run with its original identity."""
        async with self.sessions.begin() as db:
            if await self.expired_run(db, scope, candidate) is None:
                return "not_needed"
            now = await db.scalar(select(func.clock_timestamp()))
            interrupted = (
                await db.scalars(
                    select(RunExecution)
                    .where(
                        RunExecution.run_id == candidate.id,
                        RunExecution.kind == "tool",
                        RunExecution.operation == PUBLISH_ARTIFACT,
                        RunExecution.status.in_(("running", "unknown")),
                    )
                    .order_by(RunExecution.attempt.desc())
                )
            ).all()
        outcomes = set()
        handled = set()
        for execution in interrupted:
            if execution.execution_id in handled:
                continue
            handled.add(execution.execution_id)
            if execution.error_code in ARTIFACT_RECHECK_BLOCKED:
                outcomes.add("blocked")
                continue
            if (
                execution.error_code == ARTIFACT_RECHECK_PENDING
                and execution.finished_at is not None
                and now < execution.finished_at + ARTIFACT_RECHECK_DELAY
            ):
                outcomes.add("unknown")
                continue
            async with asset_verification_lock(
                self.engine, asset_id_for(execution.execution_id)
            ) as acquired:
                if acquired:
                    outcomes.add(
                        await self.recover_execution(
                            scope, candidate, execution, require_worker
                        )
                    )
                else:
                    outcomes.add("unknown")
        for state in ("blocked", "unknown", "recovered"):
            if state in outcomes:
                return state
        return "not_needed"

    async def expired_run(self, db, scope, candidate, *, lock=False):
        await require_owner(db, scope, lock=lock)
        run = await get_run(
            db, scope, run_id=candidate.id, include_children=True, lock=lock
        )
        now = await db.scalar(select(func.clock_timestamp()))
        if (
            run is not None
            and run.protocol_version == RunProtocol.HARNESS
            and run.status == "running"
            and run.generation == candidate.generation
            and run.lease_expires_at is not None
            and run.lease_expires_at <= now
        ):
            try:
                await self.publication_root(db, run, checking_receipt=True)
            except (WorkspaceError, ChatRunError):
                return None
            return run
        return None

    async def recover_execution(self, scope, candidate, execution, require_worker):
        async with self.sessions.begin() as db:
            existing = await artifact_by_execution(db, execution.execution_id)
        snapshot = None
        failure = None
        if existing is not None:
            artifact, asset = existing
            if (
                artifact.run_id != execution.run_id
                or asset.user_id != scope.user_id
                or artifact.deleted_at is not None
                or asset.bucket != self.storage.bucket
            ):
                failure = "artifact_recheck_blocked"
            elif artifact.published_at is None:
                try:
                    snapshot = await self.verify(
                        asset.object_key,
                        asset.declared_size_bytes,
                        asset.declared_mime_type,
                        artifact.expected_sha256,
                    )
                except WorkspaceError as exc:
                    if isinstance(exc.__cause__, AssetTransientReadError):
                        failure = (
                            "artifact_recheck_exhausted"
                            if execution.error_code == ARTIFACT_RECHECK_PENDING
                            else ARTIFACT_RECHECK_PENDING
                        )
                    else:
                        failure = (
                            exc.code
                            if exc.code in ARTIFACT_RECHECK_BLOCKED
                            else "artifact_recheck_blocked"
                        )
                else:
                    if snapshot is None:
                        failure = "artifact_object_missing"
        await require_worker()
        async with self.sessions.begin() as db:
            run = await self.expired_run(db, scope, candidate, lock=True)
            if run is None:
                return "not_needed"
            row = await db.get(
                RunExecution,
                (execution.execution_id, execution.attempt),
                with_for_update=True,
            )
            if row is None or row.status not in {"running", "unknown"}:
                return "not_needed"
            if failure is not None:
                row.status, row.error_code = "unknown", failure
                row.finished_at = func.clock_timestamp()
                run.error_code = "execution_reconciliation_required"
                return "unknown" if failure == ARTIFACT_RECHECK_PENDING else "blocked"
            latest = await artifact_by_execution(db, row.execution_id, lock=True)
            if latest is not None:
                artifact, asset = latest
                if artifact.deleted_at is not None:
                    row.status, row.error_code = "unknown", "artifact_recheck_blocked"
                    row.finished_at = func.clock_timestamp()
                    run.error_code = "execution_reconciliation_required"
                    return "blocked"
                if artifact.published_at is None and snapshot is not None:
                    seal_artifact(artifact, asset, artifact.expected_sha256, snapshot)
                if artifact.published_at is not None:
                    row.status, row.result, row.error_code = (
                        "succeeded",
                        artifact_result(artifact, asset),
                        None,
                    )
            if row.status != "succeeded":
                row.status = "failed"
                row.error_code = (
                    "safe_retry"
                    if row.attempt < MAX_ATTEMPTS["tool"]
                    else "artifact_upload_unconfirmed"
                )
            row.finished_at = func.clock_timestamp()
            # Previous attempts of this same now-resolved effect cease occupying an active slot.
            earlier = (
                await db.scalars(
                    select(RunExecution)
                    .where(
                        RunExecution.execution_id == row.execution_id,
                        RunExecution.attempt < row.attempt,
                        RunExecution.status == "unknown",
                    )
                    .with_for_update()
                )
            ).all()
            for previous in earlier:
                previous.status, previous.error_code = (
                    "failed",
                    "artifact_attempt_reconciled",
                )
            return "recovered"

    async def reconcile(self, scope, execution):
        async with self.sessions.begin() as db:
            await self.require_execution(db, scope, execution)
            existing = await artifact_by_execution(db, execution.execution_id)
            if existing is None:
                return None
            artifact, asset = existing
            if (
                artifact.deleted_at is not None
                or asset.user_id != scope.user_id
                or asset.bucket != self.storage.bucket
            ):
                raise WorkspaceError("artifact_not_authorized")
            if artifact.published_at is not None:
                return artifact_result(artifact, asset)
            key, size, mime = (
                asset.object_key,
                asset.declared_size_bytes,
                asset.declared_mime_type,
            )
            digest = artifact.expected_sha256
        snapshot = await self.verify(key, size, mime, digest)
        if snapshot is not None:
            return await self.finalize(scope, execution, digest, snapshot)
        return None

    async def verify(self, key, size, mime, digest, *, source=None):
        if source is not None:
            source.seek(0)
        try:
            return await self.storage.verify_artifact(
                key, size, mime, digest, source=source
            )
        except AssetObjectChanged as exc:
            raise WorkspaceError("artifact_content_changed") from exc
        except AssetObjectUnsupported as exc:
            raise WorkspaceError("artifact_storage_unsupported") from exc
        except AssetAccessDenied as exc:
            raise WorkspaceError("artifact_access_denied") from exc
        except AssetTransferError as exc:
            raise WorkspaceError("artifact_result_unknown") from exc

    @asynccontextmanager
    async def protected_snapshot(self, export):
        with ExitStack() as files:
            writer = local = None

            def open_output(size):
                nonlocal writer, local
                writer, local = reserve_snapshot(files, size, host_disk_reserve_bytes=self.host_disk_reserve_bytes)
                return writer

            size = await export(open_output)
            if local is None or not 0 < size <= ARTIFACT_BYTES or os.fstat(local.fileno()).st_size != size:
                raise WorkspaceError("artifact_size_limit")
            writer.close()
            yield local, size

    async def publish_retained(self, user_id, run_id, request_id, path, title, *, sensitive_values):
        filename, title = publication_names(path, title)
        if any(value and (value in filename or value in title) for value in sensitive_values):
            raise WorkspaceError("artifact_sensitive_content")
        execution_id = uuid5(NAMESPACE_URL, f"axis:user-artifact:{user_id}:{run_id}:{request_id}:{path}")
        asset_id = asset_id_for(execution_id)
        async with asset_verification_lock(self.engine, asset_id) as acquired:
            if not acquired:
                raise WorkspaceError("artifact_publication_in_progress")
            async with self.sessions() as db:
                existing = await self._user_publication(db, user_id, run_id, execution_id, filename, title)
            if existing is not None:
                artifact, asset = existing
                if artifact.published_at is not None:
                    return artifact_result(artifact, asset)
                digest = artifact.expected_sha256
                recovered = await self.verify(asset.object_key, asset.declared_size_bytes,
                                              asset.declared_mime_type, digest)
                if recovered is not None:
                    return await self._finalize_user(user_id, run_id, execution_id, filename, title, digest, recovered)
            async with self.workspace.retained_output(user_id, run_id, except_execution=execution_id) as backend:
                async def export(open_output):
                    return await backend.request("export_output", user_id, run_id, path=path, output=open_output)

                async with self.protected_snapshot(export) as (local, size):
                    mime, digest = await checked_publication(local, filename, sensitive_values)
                    async with self.sessions.begin() as db:
                        await lock_artifact_capacity(db)
                        root = await self.workspace.require_retained(db, user_id, run_id, except_execution=execution_id)
                        key = await self._reserve(db, user_id, root, run_id, execution_id,
                                                  filename, title, size, mime, digest)
                    snapshot = await self.verify(key, size, mime, digest, source=local)
                    if snapshot is None:
                        raise WorkspaceError("artifact_result_unknown")
                    return await self._finalize_user(user_id, run_id, execution_id, filename, title, digest, snapshot)

    async def _user_publication(self, db, user_id, run_id, execution_id, filename, title, *, lock=False):
        if not await db.scalar(select(User.id).where(User.id == user_id, User.is_active.is_(True))):
            raise WorkspaceError("artifact_not_authorized")
        row = await artifact_by_execution(db, execution_id, lock=lock)
        if row is not None:
            artifact, asset = row
            if (asset.user_id != user_id or artifact.run_id != run_id or artifact.deleted_at is not None
                or asset.bucket != self.storage.bucket
                or asset.object_key != f"{ARTIFACT_PREFIX}{user_id}/{asset_id_for(execution_id)}"
                or artifact.filename != filename or artifact.title != title):
                raise WorkspaceError("artifact_not_authorized")
        return row

    async def _finalize_user(self, user_id, run_id, execution_id, filename, title, digest, snapshot):
        async with self.sessions.begin() as db:
            artifact, asset = await self._user_publication(db, user_id, run_id, execution_id, filename, title, lock=True)
            if artifact.published_at is None:
                if artifact.expected_sha256 != digest:
                    raise WorkspaceError("artifact_content_changed")
                seal_artifact(artifact, asset, digest, snapshot)
                await db.flush()
            return artifact_result(artifact, asset)

    async def publish(self, scope, execution, path, title, *, sensitive_values=()):
        filename, title = publication_names(path, title)
        if any(
            value and (value in filename or value in title)
            for value in sensitive_values
        ):
            raise WorkspaceError("artifact_sensitive_content")
        async with asset_verification_lock(
            self.engine, asset_id_for(execution.execution_id)
        ) as acquired:
            if not acquired:
                raise WorkspaceError("artifact_publication_in_progress")
            previous = await self.reconcile(scope, execution)
            if previous is not None:
                return previous
            async def export(open_output):
                return await self.workspace.export_output(scope, execution.run_id, execution.run_generation, path, open_output)

            async with self.protected_snapshot(export) as (local, size):
                mime, digest = await checked_publication(local, filename, sensitive_values)
                key = await self.reserve(
                    scope, execution, filename, title, size, mime, digest
                )
                # Recheck the active lease and pending controls before starting remote work.
                async with self.sessions.begin() as db:
                    await self.require_execution(db, scope, execution)
                snapshot = await self.verify(key, size, mime, digest, source=local)
                if snapshot is None:
                    raise WorkspaceError("artifact_result_unknown")
                return await self.finalize(scope, execution, digest, snapshot)
