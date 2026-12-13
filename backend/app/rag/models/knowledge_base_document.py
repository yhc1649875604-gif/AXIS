from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    SmallInteger,
    String,
    text,
)
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class KnowledgeBaseDocument(Base):
    __tablename__ = "knowledge_base_documents"
    __table_args__ = (
        CheckConstraint("name ~ '[^[:space:]]'", name="ck_kbd_name_nonblank"),
        CheckConstraint(
            "status IN ('pending', 'processing', 'failed', 'ready', 'deleting')",
            name="ck_kbd_status",
        ),
        CheckConstraint("progress BETWEEN 0 AND 100", name="ck_kbd_progress"),
        CheckConstraint(
            "(status = 'ready') = (progress = 100)", name="ck_kbd_ready_progress"
        ),
        Index(
            "uk_kbd_kb_name",
            "knowledge_base_id",
            text("lower(btrim(name))"),
            unique=True,
        ),
        Index("idx_kbd_kb_created", "knowledge_base_id", text("created_at DESC")),
        Index("idx_kbd_asset", "source_asset_id"),
        {
            "schema": "agent",
            "comment": "知识库文档，保存业务身份、原始文件引用及整体导入状态",
        },
    )

    document_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True),
        primary_key=True,
        server_default=text("gen_random_uuid()"),
        comment="文档主键",
    )
    document_version_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True),
        unique=True,
        server_default=text("gen_random_uuid()"),
        comment="导入受理时固定的唯一技术版本 UUID；同一次导入重试继承该版本。",
    )
    knowledge_base_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("agent.knowledge_bases.id", ondelete="RESTRICT"),
        comment="所属知识库 ID",
    )
    name: Mapped[str] = mapped_column(
        String(255), comment="文档名称，同一知识库内规范化名称唯一"
    )
    source_asset_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("agent.assets.id", ondelete="RESTRICT"),
        comment="原始文件 Asset ID",
    )
    status: Mapped[str] = mapped_column(
        String(20),
        server_default=text("'pending'"),
        comment="统一导入业务状态：pending 待领取、processing 处理中、failed 失败（含质量阻断）、ready 已发布、deleting 正在删除；解析质量复核语义由底层保留",
    )
    progress: Mapped[int] = mapped_column(
        SmallInteger,
        server_default=text("0"),
        comment="统一导入进度的整数百分比，范围 0 至 100；仅当状态为 ready 时等于 100。",
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()"), comment="创建时间"
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=text("now()"),
        comment="最后修改时间，由业务层更新",
    )
