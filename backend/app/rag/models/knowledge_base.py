from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    String,
    Text,
    text,
)
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class KnowledgeBase(Base):
    __tablename__ = "knowledge_bases"
    __table_args__ = (
        CheckConstraint("name ~ '[^[:space:]]'", name="ck_kb_name_nonblank"),
        CheckConstraint("status IN ('active', 'disabled')", name="ck_kb_status"),
        CheckConstraint(
            "deleted_at IS NULL OR status = 'disabled'", name="ck_kb_deleted_status"
        ),
        CheckConstraint("updated_at >= created_at", name="ck_kb_updated_at"),
        CheckConstraint(
            "deleted_at IS NULL OR deleted_at >= created_at", name="ck_kb_deleted_at"
        ),
        Index("idx_kb_owner_created", "owner_user_id", text("created_at DESC")),
        {"schema": "agent", "comment": "RAG 知识库：基本信息、唯一所有者及启用停用和逻辑删除状态"},
    )

    id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True),
        primary_key=True,
        server_default=text("gen_random_uuid()"),
        comment="知识库唯一标识",
    )
    name: Mapped[str] = mapped_column(String(100), comment="知识库名称")
    description: Mapped[str | None] = mapped_column(
        Text, comment="用户填写的知识库描述，业务层限制500字符"
    )
    owner_user_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("agent.users.id", ondelete="RESTRICT"),
        comment="知识库所有者用户ID",
    )
    status: Mapped[str] = mapped_column(
        String(20),
        server_default=text("'active'"),
        comment="知识库状态；active 为启用，disabled 为停用；逻辑删除的库必须为 disabled。",
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()"), comment="创建时间"
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=text("now()"),
        comment="最后更新时间，由业务层维护",
    )
    deleted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), comment="逻辑删除时间，未删除时为NULL"
    )
