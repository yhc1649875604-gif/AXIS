from uuid import UUID

from pydantic import BaseModel, ConfigDict
from sqlalchemy import func, select

from app.core.config import settings
from app.rag.models.knowledge_base_document import KnowledgeBaseDocument
from app.core.rag_settings import Digest
from app.rag.runtime.deployment import rag_source_prefix
from app.rag.runtime.identity import DocumentScope
from app.assets.repositories.asset_repository import get_ready_asset
from app.rag.repositories.knowledge_base_repository import (
    active_actor,
    get_accessible_knowledge_base,
    get_managed_knowledge_base,
    lock_owned_knowledge_base,
    queue_document_deletion,
)


class ImportUnavailable(Exception):
    """文档、权限或已验证原件不可用。"""


class ImportRequestConflict(Exception):
    """同一知识库已存在不能复用的同名文档。"""


class AdmissionModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ImportSource(AdmissionModel):
    id: UUID
    bucket: str
    object_key: str
    exact_version_id: str | None
    etag: str
    size_bytes: int
    mime_type: str
    sha256: Digest


class ParseInput(BaseModel):
    knowledge_base_id: UUID
    document_id: UUID
    document_version_id: UUID
    source: ImportSource

    @property
    def scope(self):
        return DocumentScope(
            self.knowledge_base_id, self.document_id, self.document_version_id
        )


class ImportResult(AdmissionModel):
    document_id: UUID
    document_version_id: UUID
    knowledge_base_id: UUID
    name: str
    status: str
    progress: int

    @classmethod
    def from_row(cls, row):
        return cls.model_validate(row, from_attributes=True)


def document_display_name(name: str) -> str:
    normalized = name.strip(" ")
    if not normalized.strip() or len(normalized) > 255 or "\x00" in normalized:
        raise ValueError("文档名称不能为空白或超出 255 字符")
    return normalized


async def _owner(db, kb_id, user_id, *, locked=False):
    if locked:
        kb = await lock_owned_knowledge_base(db, user_id, kb_id)
        valid = (
            kb is not None
            and kb.status == "active"
            and await db.scalar(select(active_actor(user_id)))
        )
    else:
        kb = await get_accessible_knowledge_base(db, user_id, kb_id)
        valid = kb is not None and kb.owner_user_id == user_id
    if not valid:
        raise ImportUnavailable("知识库或文档不可访问")


async def _source(db, asset_id, user_id, source_bucket, allowed_source_types):
    asset = await get_ready_asset(db, asset_id=asset_id, user_id=user_id)
    if (
        asset is None
        or asset.bucket != source_bucket
        or not asset.object_key.startswith(rag_source_prefix(user_id))
        or asset.mime_type not in allowed_source_types
        or not asset.size_bytes
    ):
        raise ImportUnavailable("原件不可访问、未通过验证或格式未开放")
    return ImportSource(
        id=asset.id,
        bucket=asset.bucket,
        object_key=asset.object_key,
        exact_version_id=asset.object_version_id,
        etag=asset.oss_etag,
        size_bytes=asset.size_bytes,
        mime_type=asset.mime_type,
        sha256=asset.verified_sha256.hex(),
    )


async def authorize_original_upload(db, kb_id, user_id):
    async with db.begin():
        await _owner(db, kb_id, user_id)


async def accept_document(db, kb_id, user_id, name, source_asset_id, *, allowed_types):
    name = document_display_name(name)
    async with db.begin():
        # 同库受理串行化。重复提交同名同原件返回已存在记录。
        await _owner(db, kb_id, user_id, locked=True)
        await _source(db, source_asset_id, user_id, settings.oss_bucket, allowed_types)
        row = await db.scalar(
            select(KnowledgeBaseDocument).where(
                KnowledgeBaseDocument.knowledge_base_id == kb_id,
                func.lower(func.btrim(KnowledgeBaseDocument.name)) == func.lower(name),
            )
        )
        if row is not None:
            if row.source_asset_id != source_asset_id or row.status == "deleting":
                raise ImportRequestConflict("同一知识库已存在同名文档")
            return ImportResult.from_row(row)
        row = KnowledgeBaseDocument(
            knowledge_base_id=kb_id,
            name=name,
            source_asset_id=source_asset_id,
            status="pending",
            progress=0,
        )
        db.add(row)
        await db.flush()
        return ImportResult.from_row(row)


async def list_documents(db, kb_id, user_id, page, size):
    async with db.begin():
        kb = await get_managed_knowledge_base(db, user_id, kb_id)
        if kb is None:
            raise ImportUnavailable("知识库或文档不可访问")
        statement = select(KnowledgeBaseDocument).where(
            KnowledgeBaseDocument.knowledge_base_id == kb_id
        )
        rows = await db.scalars(
            statement.order_by(
                KnowledgeBaseDocument.created_at.desc(),
                KnowledgeBaseDocument.document_id.desc(),
            )
            .offset((page - 1) * size)
            .limit(size)
        )
        return [ImportResult.from_row(row) for row in rows.all()]


async def document_status(db, kb_id, document_id, user_id):
    async with db.begin():
        kb = await get_managed_knowledge_base(db, user_id, kb_id)
        if kb is None:
            raise ImportUnavailable("知识库或文档不可访问")
        row = await db.scalar(
            select(KnowledgeBaseDocument).where(
                KnowledgeBaseDocument.knowledge_base_id == kb_id,
                KnowledgeBaseDocument.document_id == document_id,
            )
        )
        if row is None:
            raise ImportUnavailable("知识库或文档不可访问")
        return ImportResult.from_row(row)


async def _lock_owned_document(db, kb_id, document_id, user_id):
    if await lock_owned_knowledge_base(db, user_id, kb_id) is None:
        raise ImportUnavailable("知识库或文档不可访问")
    row = await db.scalar(
        select(KnowledgeBaseDocument)
        .where(
            KnowledgeBaseDocument.knowledge_base_id == kb_id,
            KnowledgeBaseDocument.document_id == document_id,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if row is None:
        raise ImportUnavailable("知识库或文档不可访问")
    return row


async def request_document_deletion(db, kb_id, document_id, user_id):
    async with db.begin():
        # 先撤销可见性，不能等待解析、上传和具体清理。
        row = await _lock_owned_document(db, kb_id, document_id, user_id)
        if row.status != "deleting":
            row = await queue_document_deletion(db, kb_id, document_id=document_id)
        return ImportResult.from_row(row)


async def request_document_cancellation(db, kb_id, document_id, user_id):
    async with db.begin():
        row = await _lock_owned_document(db, kb_id, document_id, user_id)
        if row.status not in {"pending", "processing", "failed"}:
            raise ImportRequestConflict("已发布或正在删除的文档不能取消导入")
        if row.status != "failed":
            # 状态原子撤除当前 Worker 的发布资格。
            row.status = "failed"
            row.updated_at = await db.scalar(select(func.clock_timestamp()))
        return ImportResult.from_row(row)
