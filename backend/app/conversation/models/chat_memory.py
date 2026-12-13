from datetime import datetime

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKeyConstraint,
    SmallInteger,
    String,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class SharedChatMemory(Base):
    __tablename__ = "shared_chat_memories"
    __table_args__ = (
        ForeignKeyConstraint(
            ["conversation_id", "user_id"],
            ["agent.conversations.id", "agent.conversations.user_id"],
            name="shared_memory_owner_fk",
            ondelete="CASCADE",
        ),
        CheckConstraint("protocol_version > 0"),
        CheckConstraint("covered_message_id >= 0"),
        CheckConstraint(
            "(covered_message_id = 0 AND summary IS NULL AND summary_model_id IS NULL) OR "
            "(covered_message_id > 0 AND summary IS NOT NULL AND summary_model_id IS NOT NULL "
            "AND jsonb_typeof(summary) = 'object')",
            name="shared_memory_summary_ck",
        ),
        {
            "schema": "agent",
            "comment": "会话级结构化增量摘要及其连续覆盖锚点，按摘要协议隔离；完整业务历史仍保存在 messages",
        },
    )

    conversation_id: Mapped[int] = mapped_column(
        BigInteger,
        primary_key=True,
        comment="摘要所属业务会话 ID，与 user_id 组成归属外键",
    )
    user_id: Mapped[int] = mapped_column(
        BigInteger,
        primary_key=True,
        comment="摘要所属真实用户 ID，与会话实际所有者一致",
    )
    protocol_version: Mapped[int] = mapped_column(
        SmallInteger,
        primary_key=True,
        comment="正整数摘要协议版本；旧版按消息 ID 范围的 v3 与按完整主 Run 轮次的 v4 隔离",
    )
    covered_message_id: Mapped[int] = mapped_column(
        BigInteger,
        server_default="0",
        comment="连续已摘要前缀最后一个完整轮次的稳定业务消息锚点，0 表示未覆盖；v4 使用该轮原始用户消息 ID，依据真实 Run 归属定位，不按消息 ID 数值比较",
    )
    summary: Mapped[dict | None] = mapped_column(
        JSONB(none_as_null=True),
        comment="结构化累计摘要 JSON 对象；未覆盖时为空，按应用校验事实、约束、决定、未完成和已替代条目，实际装入随当前模型预算校验",
    )
    summary_model_id: Mapped[str | None] = mapped_column(
        String(64), comment="生成有效摘要的模型标识，未覆盖时为空"
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.clock_timestamp(),
        comment="最近一次有效摘要及覆盖位置更新的带时区时间",
    )
