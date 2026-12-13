from sqlalchemy import BigInteger, CheckConstraint, Column, DateTime, ForeignKey, LargeBinary, String, Table, UniqueConstraint, Uuid, func

from app.auth.models.user import User
from app.db.base import Base


client_devices = Table(
    'client_devices', Base.metadata,
    Column('id', Uuid, primary_key=True, comment='服务端分配的可信设备 UUID。'),
    Column('user_id', BigInteger, ForeignKey(User.id, ondelete='RESTRICT'), nullable=False,
           comment='设备所属用户 ID，关联 agent.users.id，每次连接及文件操作核验。'),
    Column('display_name', String(80), nullable=False, comment='设备显示名称，非空且最多 80 字符。'),
    Column('public_key', LargeBinary, nullable=False, comment='设备签名验证的 32 字节 Ed25519 公钥。'),
    Column('created_at', DateTime(timezone=True), nullable=False, server_default=func.clock_timestamp(),
           comment='设备首次绑定的服务端时间，带时区。'),
    Column('revoked_at', DateTime(timezone=True), comment='设备撤销的服务端时间，空值表示未撤销。'),
    CheckConstraint('length(btrim(display_name)) > 0'),
    CheckConstraint('octet_length(public_key) = 32'),
    CheckConstraint('revoked_at >= created_at'),
    UniqueConstraint('user_id', 'public_key', name='uq_client_devices_owner_key'),
    schema='agent', comment='可信桌面文件桥接设备绑定，保存所属用户、公钥及撤销状态。',
)
