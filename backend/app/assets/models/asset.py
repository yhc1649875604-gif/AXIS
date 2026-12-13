from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class Asset(Base):
    """OSS 文件资源元数据实体。"""

    __tablename__ = "assets"

    __table_args__ = (
        UniqueConstraint(
            "bucket",
            "object_key",
            name="uq_assets_object",
        ),
        CheckConstraint(
            "declared_size_bytes > 0",
            name="ck_assets_declared_size",
        ),
        CheckConstraint(
            "size_bytes IS NULL OR size_bytes > 0",
            name="ck_assets_actual_size",
        ),
        CheckConstraint(
            "status IN ('pending', 'verifying', 'ready', 'rejected', 'expired')",
            name="ck_assets_status",
        ),
        CheckConstraint(
            "status <> 'ready' OR (size_bytes IS NOT NULL AND mime_type IS NOT NULL)",
            name="ck_assets_ready",
        ),
        CheckConstraint(
            """oss_etag IS NULL OR (octet_length(oss_etag) BETWEEN 3 AND 1024 AND oss_etag ~ '^"[!#-~]+"$')""",
            name="ck_assets_oss_etag",
        ),
        CheckConstraint(
            "verified_sha256 IS NULL OR (octet_length(verified_sha256) = 32 AND oss_etag IS NOT NULL)",
            name="ck_assets_verified_sha256",
        ),
        CheckConstraint(
            "status <> 'ready' OR (oss_etag IS NOT NULL AND verified_sha256 IS NOT NULL)",
            name="ck_assets_ready_identity",
        ),
        CheckConstraint(
            "verification_attempts >= 0", name="ck_assets_verification_attempts"
        ),
        {
            "schema": "agent",
            "comment": "OSS 资源身份登记；用于用户上传、多模态引用，以及 RAG 原件和已验证的私有内部工件。",
        },
    )

    id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True),
        primary_key=True,
        server_default=text("gen_random_uuid()"),
        comment="资源 UUID；用户文件可通过 asset_id 引用，内部 RAG 工件由登记的对象身份回查。",
    )

    user_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey(
            "agent.users.id",
            name="fk_assets_user",
            ondelete="RESTRICT",
        ),
        nullable=False,
        comment="资源归属者的账号 ID；用于校验用户原件或内部工件的访问范围。",
    )

    bucket: Mapped[str] = mapped_column(
        String(128),
        nullable=False,
        comment="OSS 存储空间名称；普通上传与 RAG 内部工件按配置使用不同的私有存储空间。",
    )

    object_key: Mapped[str] = mapped_column(
        String(1024),
        nullable=False,
        comment="在指定 OSS 存储空间内唯一的对象键；存储空间与对象键组合唯一。",
    )

    declared_mime_type: Mapped[str] = mapped_column(
        String(255),
        nullable=False,
        comment="用户申请上传时声明的文件MIME类型，不作为文件真实类型的可信依据",
    )

    declared_size_bytes: Mapped[int] = mapped_column(
        BigInteger,
        nullable=False,
        comment="用户申请上传时声明的文件大小，单位字节",
    )

    mime_type: Mapped[str | None] = mapped_column(
        String(255),
        nullable=True,
        comment="上传完成后服务端获取并核实的文件MIME类型，仍需根据安全要求进行内容检测",
    )

    size_bytes: Mapped[int | None] = mapped_column(
        BigInteger,
        nullable=True,
        comment="上传完成后通过OSS查询获得的实际对象大小，单位字节",
    )

    object_version_id: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
        comment="版本化 OSS 对象的确切 VersionId；未版本化时可为空。",
    )

    oss_etag: Mapped[str | None] = mapped_column(
        Text,
        comment="后端从 OSS 获取并保存的强 ETag，保留双引号，用于 GetObject If-Match 条件读取",
    )
    verified_sha256: Mapped[bytes | None] = mapped_column(
        LargeBinary,
        comment="后端对通过文件验证的完整原始字节计算的 SHA-256 二进制摘要，固定 32 字节",
    )
    verification_due_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        comment="下次验证时间或运行中任务的恢复时间；NULL 表示未入队或暂停",
    )
    verification_attempts: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0"), comment="本轮验证已领取次数"
    )
    verification_error: Mapped[str | None] = mapped_column(
        String(40), comment="最近一次验证结果的安全原因码"
    )

    upload_expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        comment="本次上传操作的有效截止时间，不等同于STS凭证过期时间",
    )

    status: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        server_default=text("'pending'"),
        comment="待上传 pending、验证中 verifying、可供已授权业务使用 ready、已拒绝 rejected、已过期 expired；ready 必须有已核验类型、大小及强身份。",
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        comment="资源记录创建时间，使用带时区时间戳",
    )

    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        comment="资源记录最后更新时间，由后端更新操作维护",
    )


# 与 DataGrip 中已创建的业务索引保持一致
Index(
    "idx_assets_user_created",
    Asset.user_id,
    Asset.created_at.desc(),
)

Index(
    "idx_assets_pending_expiry",
    Asset.upload_expires_at,
    postgresql_where=Asset.status == "pending",
)

Index(
    "idx_assets_verification_due",
    Asset.bucket,
    Asset.verification_due_at,
    Asset.id,
    postgresql_where=(Asset.status == "verifying")
    & Asset.verification_due_at.is_not(None),
)
