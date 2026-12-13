from datetime import timedelta

from sqlalchemy import String, cast, func, or_, select
from sqlalchemy.orm import aliased

from app.assets.models.artifact import ARTIFACT_PREFIX, PUBLISH_ARTIFACT, Artifact
from app.assets.models.asset import Asset
from app.auth.models.user import User
from app.core.agent_run_state import RunProtocol
from app.harness.models.agent_run import AgentRun
from app.harness.models.run_execution import RunExecution

ARTIFACT_IDENTITY_CHANGED = "artifact_identity_changed"
ARTIFACT_RECHECK_PENDING = "artifact_recheck_pending"
ARTIFACT_RECHECK_DELAY = timedelta(seconds=2)
ARTIFACT_RECHECK_BLOCKED = frozenset(
    {
        "artifact_access_denied",
        "artifact_recheck_exhausted",
        "artifact_recheck_blocked",
        "artifact_object_missing",
        "artifact_content_changed",
        "artifact_storage_unsupported",
    }
)


def artifact_recheck_unresolved(run_id):
    return (
        select(RunExecution.execution_id)
        .where(
            RunExecution.run_id == run_id,
            RunExecution.operation == PUBLISH_ARTIFACT,
            RunExecution.status == "unknown",
            RunExecution.error_code.in_(
                {ARTIFACT_RECHECK_PENDING, *ARTIFACT_RECHECK_BLOCKED}
            ),
        )
        .exists()
    )


def artifact_recheck_due(run_id):
    return (
        select(RunExecution.execution_id)
        .where(
            RunExecution.run_id == run_id,
            RunExecution.operation == PUBLISH_ARTIFACT,
            RunExecution.status == "unknown",
            (RunExecution.error_code == 'artifact_result_unknown') | (
                (RunExecution.error_code == ARTIFACT_RECHECK_PENDING)
                & (RunExecution.finished_at <= func.clock_timestamp() - ARTIFACT_RECHECK_DELAY)
            ),
        )
        .exists()
    )


async def lock_artifact_capacity(db):
    # Separate two-int advisory namespace. Release before any OSS calls.
    await db.execute(select(func.pg_advisory_xact_lock(0x41584953, 20)))


async def artifact_by_execution(db, execution_id, *, lock=False):
    query = (
        select(Artifact, Asset)
        .join(Asset, Asset.id == Artifact.asset_id)
        .where(Artifact.execution_id == execution_id)
    )
    if lock:
        query = query.with_for_update()
    return (await db.execute(query)).one_or_none()


async def artifact_usage(db, root_run_id, user_id):
    source = aliased(AgentRun)
    query = (
        select(
            func.count().filter(
                or_(source.id == root_run_id, source.parent_run_id == root_run_id)
            ),
            func.coalesce(
                func.sum(Asset.declared_size_bytes).filter(Asset.user_id == user_id, Asset.status != "expired"), 0
            ),
            func.coalesce(func.sum(Asset.declared_size_bytes).filter(Asset.status != "expired"), 0),
        )
        .select_from(Artifact)
        .join(Asset, Asset.id == Artifact.asset_id)
        .join(source, source.id == Artifact.run_id)
    )
    return (await db.execute(query)).one()


async def has_pending_publication(db, run_ids, *, except_execution=None):
    if not await db.scalar(select(func.to_regclass("agent.artifacts").is_not(None))):
        return False
    query = select(Artifact.asset_id).where(
        Artifact.run_id.in_(run_ids), Artifact.published_at.is_(None),
    )
    if except_execution is not None:
        query = query.where(Artifact.execution_id != except_execution)
    return await db.scalar(select(query.exists()))


def published_artifacts(user_id: int, bucket: str, *, include_deleted=False):
    query = (
        select(Artifact, Asset)
        .join(Asset, Asset.id == Artifact.asset_id)
        .join(AgentRun, AgentRun.id == Artifact.run_id)
        .where(
            AgentRun.user_id == user_id,
            AgentRun.protocol_version == RunProtocol.HARNESS,
            Asset.user_id == user_id,
            Asset.bucket == bucket,
            Asset.object_key == f"{ARTIFACT_PREFIX}{user_id}/" + cast(Asset.id, String),
            Asset.status.in_(("ready", "expired")) if include_deleted else Asset.status == "ready",
            Asset.oss_etag.is_not(None),
            Asset.verified_sha256.is_not(None),
            Artifact.published_at.is_not(None),
            select(User.id).where(User.id == user_id, User.is_active.is_(True)).exists(),
        )
    )
    return query if include_deleted else query.where(
        Artifact.deleted_at.is_(None), Asset.verification_error.is_distinct_from(ARTIFACT_IDENTITY_CHANGED),
    )


def artifact_metadata(artifact: Artifact, asset: Asset) -> dict:
    return {
        "artifact_id": asset.id,
        "run_id": artifact.run_id,
        "filename": artifact.filename,
        "title": artifact.title,
        "size_bytes": asset.size_bytes,
        "mime_type": asset.mime_type,
        "published_at": artifact.published_at,
        "available": artifact.deleted_at is None and asset.verification_error != ARTIFACT_IDENTITY_CHANGED,
    }
