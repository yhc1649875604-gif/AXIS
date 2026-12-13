from uuid import UUID

from sqlalchemy import BigInteger, CheckConstraint, ForeignKey, String, UniqueConstraint, Uuid, text
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.workspace.models.client_device import client_devices


class ConversationProject(Base):
    __tablename__ = 'conversation_projects'
    __table_args__ = (
        UniqueConstraint('user_id', 'id', name='uq_conversation_projects_user_id'),
        CheckConstraint('length(btrim(name)) > 0'),
        CheckConstraint('(default_device_id IS NULL) = (default_grant_id IS NULL)',
                        name='ck_conversation_projects_device_grant_pair'),
        {'schema': 'agent', 'comment': '用户的会话分组及可选默认工作目录引用；授权由可信设备文件桥接核验。'},
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, server_default=text('gen_random_uuid()'),
                                    comment='项目分组的服务端 UUID 主键。')
    user_id: Mapped[int] = mapped_column(BigInteger, ForeignKey('agent.users.id', ondelete='RESTRICT'),
                                        comment='项目所有者账号 ID，关联 agent.users.id，用于同用户会话归属校验。')
    name: Mapped[str] = mapped_column(String(100), comment='项目显示名称，去除首尾空白后非空，最多 100 字符。')
    default_device_id: Mapped[UUID | None] = mapped_column(
        Uuid, ForeignKey(client_devices.c.id, ondelete='RESTRICT'),
        comment='可选默认目录所属的可信设备 UUID，关联 agent.client_devices.id；与 default_grant_id 同时为空或非空。')
    default_grant_id: Mapped[UUID | None] = mapped_column(
        comment='可选设备本地目录授权的 UUID 引用；须与项目所有者及设备共同核验有效性，空值表示未绑定，无真实路径。')
