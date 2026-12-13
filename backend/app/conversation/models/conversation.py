from uuid import UUID

from pydantic.config import ConfigDict
from sqlalchemy import BigInteger, ForeignKeyConstraint, Identity, Index, String, text
from sqlalchemy.orm import Mapped, mapped_column

from app.conversation.models.conversation_project import ConversationProject
from app.db.base import Base


class Conversation(Base):
    model_config = ConfigDict(from_attributes=True)

    # 数据库表名
    __tablename__ = "conversations"

    # PostgreSQL Schema
    __table_args__ = (
        ForeignKeyConstraint(['user_id', 'project_id'], [ConversationProject.user_id,
            ConversationProject.id], name='fk_conversations_user_project', ondelete='RESTRICT'),
        Index('idx_conversations_user_project_id', 'user_id', 'project_id', text('id DESC')),
        {"schema": "agent", "comment": "用户会话表；保存会话归属、显示标题和会话模型。"},
    )

    # 会话主键
    id: Mapped[int] = mapped_column(
        BigInteger,
        Identity(always=True),
        primary_key=True,
        comment="会话主键，数据库生成的 BIGINT 标识。",
    )

    # 所属用户ID
    user_id: Mapped[int] = mapped_column(
        BigInteger, nullable=False, comment="会话所有者的账号 ID，用于会话数据隔离。"
    )

    project_id: Mapped[UUID | None] = mapped_column(
        comment='所属项目分组 UUID，按会话所有者关联 agent.conversation_projects；空值表示普通会话。')

    # 会话标题
    title: Mapped[str] = mapped_column(
        String(200), nullable=False, comment="会话显示标题，最多 200 字符。"
    )

    # 会话模型ID
    model_id: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
        server_default=text("'deepseek'"),
        comment="会话的模型标识；新建会话使用 deepseek，历史记录保留创建或切换时的标识。",
    )
