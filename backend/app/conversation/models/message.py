from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Identity,
    Index,
    String,
    Uuid,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.workspace.models.client_device import client_devices


class Message(Base):
    __tablename__ = "messages"

    __table_args__ = (
        CheckConstraint(
            "role IN ('user', 'assistant')",
            name="ck_messages_role",
        ),
        CheckConstraint(
            "jsonb_typeof(content_blocks) = 'array'",
            name="ck_messages_content_blocks_array",
        ),
        Index(
            "idx_messages_conversation_id_id",
            "conversation_id",
            "id",
        ),
        {
            "schema": "agent",
            "comment": "会话消息表，使用 Content Blocks 统一存储结构化多模态消息内容",
        },
    )

    id: Mapped[int] = mapped_column(
        BigInteger,
        Identity(always=False),
        primary_key=True,
        comment="消息唯一标识，主键",
    )

    conversation_id: Mapped[int] = mapped_column(
        BigInteger,
        nullable=False,
        comment="所属会话ID，用于关联消息与会话",
    )

    role: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        comment="业务消息发送方；user 为用户，assistant 为模型助手。",
    )

    # 业务消息统一采用 Content Blocks。
    # 图片、音频、视频等媒体块保存 asset_id 引用，
    # 不直接将 Base64 或永久 OSS URL 持久化到消息表。
    content_blocks: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB,
        nullable=False,
        comment="多模态消息内容块，JSONB数组，支持文本、图片、音频、视频、文件等内容，媒体资源通过asset_id引用",
    )

    origin_device_id: Mapped[UUID | None] = mapped_column(
        Uuid, ForeignKey(client_devices.c.id, ondelete='RESTRICT'),
        comment='用户消息发起时经可信桌面连接核验的设备 UUID；排队和恢复沿用，网页、旧消息及助手消息为空，不构成文件授权。')

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
        comment="消息创建时间，包含时区信息",
    )
