from datetime import timedelta
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.rag.models.knowledge_base import KnowledgeBase
from app.rag.repositories import knowledge_base_repository as repo
from app.rag.schemas.knowledge_base import (
    KnowledgeBaseCreate,
    KnowledgeBaseResponse,
    KnowledgeBaseStatusUpdate,
    KnowledgeBaseUpdate,
)


class KnowledgeBaseUnavailable(Exception):
    """统一处理未找到、失权和不可读状态。"""


async def capability_scope(db: AsyncSession, user_id: int, kb_id: UUID):
    async with db.begin():
        scope = await repo.get_capability_scope(db, user_id, kb_id)
    if scope is None:
        raise KnowledgeBaseUnavailable
    return scope.owner_user_id == user_id, scope.status == "active"


async def _next_update(db: AsyncSession, kb: KnowledgeBase):
    # 使用完整时间精度，避免同微秒更新或数据库时钟回拨使旧标签生效。
    now = await db.scalar(select(func.clock_timestamp()))
    return max(now, kb.updated_at + timedelta(microseconds=1))


def to_response(kb: KnowledgeBase, user_id: int) -> KnowledgeBaseResponse:
    return KnowledgeBaseResponse(
        id=kb.id,
        name=kb.name,
        description=kb.description,
        owner_user_id=str(kb.owner_user_id),
        is_owner=kb.owner_user_id == user_id,
        status=kb.status,
        created_at=kb.created_at,
        updated_at=kb.updated_at,
    )


async def create_knowledge_base(
    db: AsyncSession, user_id: int, data: KnowledgeBaseCreate
):
    async with db.begin():
        if not await db.scalar(select(repo.active_actor(user_id))):
            raise KnowledgeBaseUnavailable
        kb = KnowledgeBase(owner_user_id=user_id, **data.model_dump())
        db.add(kb)
        await db.flush()
        return to_response(kb, user_id)


async def list_knowledge_bases(db, user_id, status, page, size):
    async with db.begin():
        statement = repo.owned_knowledge_bases(user_id)
        if status != "all":
            statement = statement.where(KnowledgeBase.status == status)
        rows = await db.scalars(
            statement.order_by(KnowledgeBase.created_at.desc(), KnowledgeBase.id.desc())
            .offset((page - 1) * size)
            .limit(size)
        )
        return [to_response(row, user_id) for row in rows]


async def read_knowledge_base(db, user_id, kb_id):
    async with db.begin():
        kb = await repo.get_managed_knowledge_base(db, user_id, kb_id)
        if kb is None:
            raise KnowledgeBaseUnavailable
        return to_response(kb, user_id)


async def _lock_owned(db: AsyncSession, user_id: int, kb_id: UUID) -> KnowledgeBase:
    kb = await repo.lock_owned_knowledge_base(db, user_id, kb_id)
    if kb is None or not await db.scalar(select(repo.active_actor(user_id))):
        raise KnowledgeBaseUnavailable
    return kb


async def update_knowledge_base(
    db: AsyncSession, user_id: int, kb_id: UUID, data: KnowledgeBaseUpdate
):
    async with db.begin():
        kb = await _lock_owned(db, user_id, kb_id)
        changes = {
            field: value
            for field, value in data.model_dump(exclude_unset=True).items()
            if getattr(kb, field) != value
        }
        if changes:
            for field, value in changes.items():
                setattr(kb, field, value)
            kb.updated_at = await _next_update(db, kb)
        return to_response(kb, user_id)


async def update_status(
    db: AsyncSession, user_id: int, kb_id: UUID, data: KnowledgeBaseStatusUpdate
):
    async with db.begin():
        kb = await _lock_owned(db, user_id, kb_id)
        if kb.status != data.status:
            kb.status = data.status
            kb.updated_at = await _next_update(db, kb)
        return to_response(kb, user_id)


async def delete_knowledge_base(db: AsyncSession, user_id: int, kb_id: UUID):
    async with db.begin():
        kb = await _lock_owned(db, user_id, kb_id)
        # 和文档受理、发布一样先锁库，再改文档状态。原件仍由 Asset 管理。
        now = await db.scalar(select(func.clock_timestamp()))
        kb.status = "disabled"
        kb.updated_at = now
        kb.deleted_at = now
        await repo.queue_document_deletion(db, kb_id)


async def resolve_original(
    db: AsyncSession,
    user_id: int,
    kb_id: UUID,
    document_id: UUID,
    expected_version_id: UUID | None = None,
):
    async with db.begin():
        scope = await repo.get_original_asset_scope(
            db, user_id, kb_id, document_id, expected_version_id
        )
        if scope is None:
            raise KnowledgeBaseUnavailable
        return scope
