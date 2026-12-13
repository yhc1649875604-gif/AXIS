from datetime import datetime

from sqlalchemy import BigInteger, CheckConstraint, DateTime, ForeignKey, Text, func, text
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class UserMemory(Base):
    __tablename__ = "user_memories"
    __table_args__ = (
        CheckConstraint("generation >= 0"),
        CheckConstraint("source_watermark > 0"),
        CheckConstraint("content <> '' OR key_points = ''", name="ck_user_memories_empty"),
        {"schema": "agent", "comment": "每用户一份长期记忆正文与关键点，含手动失效代号及可靠来源水位；清除时保留空记录"},
    )

    user_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("agent.users.id", ondelete="CASCADE"), primary_key=True,
        comment="真实用户主键，同一用户最多一份记忆；账号删除时清理")
    key_points: Mapped[str] = mapped_column(Text, server_default=text("''"),
        comment="首次模型调用前有限加载的关键点，应用上限 2000 Token，空字符串表示无关键点")
    content: Mapped[str] = mapped_column(Text, server_default=text("''"),
        comment="完整长期记忆 Markdown 正文，应用上限 16000 Token，空字符串表示无记忆")
    generation: Mapped[int] = mapped_column(BigInteger, server_default=text("0"),
        comment="手动编辑或清除时递增的失效代号，用于拒绝旧任务及旧上下文，初始为 0")
    source_watermark: Mapped[int | None] = mapped_column(BigInteger,
        comment="已完成维护的最高可信用户来源消息顺序锚点；同用户接收按用户锁串行分配消息 ID，空表示尚无自动维护来源")
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.clock_timestamp(),
        comment="内容、代号或维护水位最近一次更新的带时区时间，用于用户编辑的并发核对")
