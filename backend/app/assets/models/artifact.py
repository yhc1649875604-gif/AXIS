from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    LargeBinary,
    String,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base

ARTIFACT_PREFIX = "artifacts/"
PUBLISH_ARTIFACT = "publish_artifact"
ARTIFACT_PUBLISH = "artifact:publish"


class Artifact(Base):
    __tablename__ = "artifacts"
    __table_args__ = (
        CheckConstraint(
            "(published_at IS NULL AND expected_sha256 IS NOT NULL AND octet_length(expected_sha256) = 32) "
            "OR (published_at IS NOT NULL AND expected_sha256 IS NULL)",
            name="ck_artifacts_publication_evidence",
        ),
        Index("idx_artifacts_run_id", "run_id"),
        {
            "schema": "agent",
            "comment": "正式产物和未结算的发布预留，复用资产身份、对象及归属。",
        },
    )

    asset_id: Mapped[UUID] = mapped_column(
        ForeignKey("agent.assets.id", ondelete="RESTRICT"),
        primary_key=True,
        comment="预定资产 UUID，亦为正式产物 ID；与资产及其 OSS 身份一一对应。",
    )
    run_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("agent.agent_runs.id", ondelete="RESTRICT"),
        comment="来源 Run ID；主子 Run 按来源主 Run 共同计量，禁止随会话或工作空间级联删除。",
    )
    execution_id: Mapped[UUID] = mapped_column(
        unique=True,
        comment="稳定发布操作 UUID；同一操作的补查与重试复用此身份，禁止重复登记。",
    )
    filename: Mapped[str] = mapped_column(
        String(255),
        comment="用户可见文件名，不用于计算 OSS 键或访问权限。",
    )
    title: Mapped[str] = mapped_column(
        String(255),
        comment="用户可见标题，不参与资源路径、身份及授权。",
    )
    expected_sha256: Mapped[bytes | None] = mapped_column(
        LargeBinary,
        comment="发布预留时确定内容的 32 字节 SHA-256；发布后清空，核验值由资产保存。",
    )
    published_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        comment="数据库正式发布的带时区时间；为空表示仍未完成对象核验和正式登记。",
    )
    deleted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        comment="开始删除并拒绝访问的带时区时间；为空表示未发起删除。",
    )
