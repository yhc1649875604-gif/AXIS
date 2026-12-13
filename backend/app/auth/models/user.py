from datetime import datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    Identity,
    String,
    Text,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class User(Base):
    __tablename__ = "users"

    __table_args__ = (
        CheckConstraint(
            "username ~ '^[a-z][a-z0-9_]{2,31}$'",
            name="ck_users_username_format",
        ),
        CheckConstraint(
            "length(btrim(password_hash)) > 0",
            name="ck_users_password_hash",
        ),
        {
            "schema": "agent",
            "comment": "平台账号表；保存登录身份、口令哈希和账号启用状态。",
        },
    )

    id: Mapped[int] = mapped_column(
        BigInteger,
        Identity(always=False),
        primary_key=True,
        comment="账号主键，数据库生成的 BIGINT 标识。",
    )

    username: Mapped[str] = mapped_column(
        String(32),
        unique=True,
        nullable=False,
        comment="唯一登录名；3 至 32 字符，以小写字母开头，后续可用小写字母、数字或下划线。",
    )

    password_hash: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        comment="登录口令的不可逆哈希，用于后端验证密码。",
    )

    email: Mapped[str | None] = mapped_column(
        String(254),
        nullable=True,
        comment="账号电子邮箱，可为空。",
    )

    is_active: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        server_default=text("true"),
        comment="账号是否启用；true 可用，false 禁用，默认 true。",
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        comment="账号创建时间，带时区时间戳。",
    )
