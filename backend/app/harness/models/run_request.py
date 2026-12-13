from datetime import datetime
from uuid import UUID

from sqlalchemy import BigInteger, DateTime, Identity, String, func, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class RunRequest(Base):
    """任务请求映射，约束和索引由审核 SQL 管理。"""

    __tablename__ = "run_requests"
    __table_args__ = {
        "schema": "agent",
        "comment": "主 Run 调度请求及控制登记；业务正文保存在会话消息表，运行及结果保存在原 Run 与执行台账。",
    }

    id: Mapped[int] = mapped_column(
        BigInteger,
        Identity(always=True),
        primary_key=True,
        comment="可靠请求主键；同会话以会话锁串行登记，按此标识确定接收顺序。",
    )
    user_id: Mapped[int] = mapped_column(
        BigInteger,
        comment="请求所属用户 ID；与会话及关联 Run 的来源归属联合校验。",
    )
    conversation_id: Mapped[int] = mapped_column(
        BigInteger,
        comment="请求所属现存会话 ID；会话清理前需处置未消费请求并解除对本会话的引用。",
    )
    client_request_id: Mapped[UUID] = mapped_column(
        comment="客户端请求 UUID；同用户同会话内去重，网络重试复用原 UUID。",
    )
    kind: Mapped[str] = mapped_column(
        String(8),
        comment="请求类型：queue 排队新任务、steer 当前任务引导、pause 安全暂停、resume 原任务继续、cancel 当前任务取消。",
    )
    status: Mapped[str] = mapped_column(
        String(10),
        server_default=text("'pending'"),
        comment="请求处置状态：pending 待处理、applied 已转入 Run 或生效、cancelled 未生效已取消、timed_out 排队资源超时、rejected 失去资格或不再适用；独立于 Run 状态。",
    )
    message_id: Mapped[int | None] = mapped_column(
        BigInteger,
        comment="同会话原始用户消息 ID；Queue 和 Steer 必填且不得重复登记，纯控制为空。",
    )
    run_id: Mapped[int | None] = mapped_column(
        BigInteger,
        comment="Steer 及控制明确绑定的原主 Run ID；Queue 创建对应新主 Run 后填入，未转入时为空。",
    )
    request_fingerprint: Mapped[str] = mapped_column(
        String(64),
        comment="规范化请求的 SHA-256 小写十六进制指纹，用于同请求 UUID 的内容和目标一致性核对。",
    )
    queue_model_id: Mapped[str | None] = mapped_column(
        String(64),
        comment="Queue 接收时确定的可信模型标识；领取时重新检查有效性，其他类型为空。",
    )
    eligible_since: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        comment="Queue 首次确认为会话队首且只缺可释放资源的时刻；未进入普通资源等待或其他类型时为空。",
    )
    received_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.clock_timestamp(),
        comment="服务端可靠接收请求的时刻，带时区；顺序使用请求主键。",
    )
    resolved_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        comment="请求处置确定的时刻，带时区；待处理时为空，不代表外部执行已结束。",
    )
    error_code: Mapped[str | None] = mapped_column(
        String(64),
        comment="拒绝或资源排队超时的稳定非敏感错误码；其他处置为空。",
    )

    memory_generation: Mapped[int | None] = mapped_column(BigInteger,
        comment="Queue 或 Steer 可靠接收时的用户记忆代号；旧请求、纯控制为空，不在恢复或消费时补绑")

    rag_scope: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True), comment="Queue 可靠接收时的 RAG 范围 JSON，作为新 Run 配置及幂等核对来源；旧队列和非 Queue 请求为空")
