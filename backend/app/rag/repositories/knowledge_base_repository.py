from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.assets.models.asset import Asset
from app.auth.models.user import User
from app.rag.models.knowledge_base import KnowledgeBase
from app.rag.models.knowledge_base_document import KnowledgeBaseDocument


async def get_knowledge_base(
    session: AsyncSession, knowledge_base_id: UUID
) -> KnowledgeBase | None:
    return await session.scalar(
        select(KnowledgeBase).where(KnowledgeBase.id == knowledge_base_id)
    )


async def get_document_version(
    session: AsyncSession,
    knowledge_base_id: UUID,
    document_id: UUID,
    document_version_id: UUID,
) -> KnowledgeBaseDocument | None:
    # 使用可信三元组精确查版本。上层在同一事务核验调用身份、现状和操作权限。
    return await session.scalar(
        select(KnowledgeBaseDocument).where(
            KnowledgeBaseDocument.knowledge_base_id == knowledge_base_id,
            KnowledgeBaseDocument.document_id == document_id,
            KnowledgeBaseDocument.document_version_id == document_version_id,
        )
    )


async def queue_document_deletion(db: AsyncSession, kb_id: UUID, *, document_id=None):
    """调用方已锁定知识库；单文档和整库共用删除状态转换。"""
    doc = KnowledgeBaseDocument
    statement = (
        update(doc)
        .where(doc.knowledge_base_id == kb_id, doc.status != "deleting")
        .values(
            status="deleting",
            progress=func.least(doc.progress, 99),
            updated_at=func.clock_timestamp(),
        )
    )
    if document_id is None:
        await db.execute(statement)
        return None
    return await db.scalar(
        statement.where(doc.document_id == document_id)
        .returning(doc)
        .execution_options(populate_existing=True)
    )


def active_actor(user_id: int):
    return select(User.id).where(User.id == user_id, User.is_active.is_(True)).exists()


def manageable_by(user_id: int):
    return (
        active_actor(user_id),
        KnowledgeBase.deleted_at.is_(None),
        KnowledgeBase.owner_user_id == user_id,
    )


def readable_by(user_id: int):
    # 检索资格在当前所有者管理资格基础上要求知识库启用。
    return (*manageable_by(user_id), KnowledgeBase.status == "active")


async def get_capability_scope(db: AsyncSession, user_id: int, kb_id: UUID):
    return (await db.execute(
        select(KnowledgeBase.owner_user_id, KnowledgeBase.status).where(
            KnowledgeBase.id == kb_id,
            *manageable_by(user_id),
        )
    )).one_or_none()


async def get_accessible_knowledge_base(db: AsyncSession, user_id: int, kb_id: UUID):
    return await db.scalar(
        select(KnowledgeBase).where(KnowledgeBase.id == kb_id, *readable_by(user_id))
    )


def owned_knowledge_bases(user_id: int):
    return select(KnowledgeBase).where(*manageable_by(user_id))


async def get_managed_knowledge_base(db: AsyncSession, user_id: int, kb_id: UUID):
    return await db.scalar(owned_knowledge_bases(user_id).where(KnowledgeBase.id == kb_id))


async def lock_owned_knowledge_base(db: AsyncSession, user_id: int, kb_id: UUID):
    return await db.scalar(
        select(KnowledgeBase)
        .where(
            KnowledgeBase.id == kb_id,
            *manageable_by(user_id),
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )


@dataclass(frozen=True)
class OriginalAssetScope:
    version_id: UUID
    asset_id: UUID
    asset_owner_id: int
    bucket: str
    object_key: str
    object_version_id: str | None
    etag: str
    sha256: bytes
    size_bytes: int
    mime_type: str
    document_name: str


async def get_original_asset_scope(
    db: AsyncSession,
    user_id: int,
    kb_id: UUID,
    document_id: UUID,
    expected_version_id: UUID | None = None,
    *,
    require_active: bool = False,
) -> OriginalAssetScope | None:
    statement = (
        select(
            KnowledgeBaseDocument.document_version_id,
            Asset.id,
            Asset.user_id,
            Asset.bucket,
            Asset.object_key,
            Asset.object_version_id,
            Asset.oss_etag,
            Asset.verified_sha256,
            Asset.size_bytes,
            Asset.mime_type,
            KnowledgeBaseDocument.name,
        )
        .select_from(KnowledgeBaseDocument)
        .join(
            KnowledgeBase,
            KnowledgeBase.id == KnowledgeBaseDocument.knowledge_base_id,
        )
        .join(Asset, Asset.id == KnowledgeBaseDocument.source_asset_id)
        .where(
            KnowledgeBase.id == kb_id,
            KnowledgeBaseDocument.document_id == document_id,
            KnowledgeBaseDocument.status != "deleting",
            Asset.status == "ready",
            Asset.oss_etag.is_not(None),
            Asset.verified_sha256.is_not(None),
            Asset.user_id == user_id,
            *(readable_by(user_id) if require_active else manageable_by(user_id)),
        )
    )
    if expected_version_id is not None:
        statement = statement.where(
            KnowledgeBaseDocument.status == "ready",
            KnowledgeBaseDocument.document_version_id == expected_version_id,
        )
    row = (await db.execute(statement)).one_or_none()
    return OriginalAssetScope(*row) if row is not None else None
