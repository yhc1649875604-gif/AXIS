"""Optional title metadata, never a chat message or a reopened Agent run."""

from datetime import datetime

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Integer,
    String,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class ConversationTitle(Base):
    __tablename__ = "conversation_titles"
    __table_args__ = (
        CheckConstraint("source IN ('new', 'manual', 'legacy', 'ai')"),
        CheckConstraint("status IN ('idle', 'running', 'failed', 'ready')"),
        CheckConstraint("attempts >= 0 AND tokens >= 0"),
        {
            "schema": "agent",
            "comment": "会话智能命名的来源、处理状态与用量；标题正文仅保存在会话表。",
        },
    )
    conversation_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("agent.conversations.id", ondelete="CASCADE"),
        primary_key=True,
        comment="关联 agent.conversations.id 的会话主键；删除会话时级联清理。",
    )
    source: Mapped[str] = mapped_column(
        String(8),
        comment="标题来源：new 新会话占位、legacy 用户确认整理的旧占位、manual 手动命名、ai 模型命名。",
    )
    status: Mapped[str] = mapped_column(
        String(8),
        comment="命名进度：idle 待首条有效输入、running 已预留、failed 未生成、ready 已命名。",
    )
    attempts: Mapped[int] = mapped_column(
        Integer,
        server_default=text("0"),
        comment="该会话已预留的命名请求次数，非负，兼作并发提交代次。",
    )
    tokens: Mapped[int] = mapped_column(
        Integer,
        server_default=text("0"),
        comment="命名累计计量，单位 Token；未取得实际用量时按预留计入。",
    )
    started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        comment="最近一次命名请求的预留时间，带时区；尚未调用时为空。",
    )
