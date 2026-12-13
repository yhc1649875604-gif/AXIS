from datetime import datetime
from uuid import UUID

from sqlalchemy import BigInteger, DateTime, Identity, String, Text, func, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class Approval(Base):
    """原 Run 的人工交互映射，结构约束由审核 SQL 管理。"""

    __tablename__ = "approvals"
    __table_args__ = {
        "schema": "agent",
        "comment": "原 Run 的统一人工交互记录；计划和操作审批与实际补充输入分别校验，原执行状态由 Run 和台账管理。",
    }

    id: Mapped[int] = mapped_column(
        BigInteger,
        Identity(always=True),
        primary_key=True,
        comment="服务端稳定的人工交互请求编号；用于客户端显示、查询和匹配原交互。",
    )

    user_id: Mapped[int] = mapped_column(
        BigInteger,
        comment="实际发起 Run 的可信用户 ID；与原 Run 和来源会话联合约束。",
    )

    run_id: Mapped[int] = mapped_column(
        BigInteger,
        comment="发起人工交互的原 Run ID；系统依靠现有父子关系识别所属主 Run。",
    )

    source_conversation_id: Mapped[int] = mapped_column(
        BigInteger,
        comment="原 Run 的来源会话 ID；补充任务消息必须属于该会话。",
    )

    request_kind: Mapped[str] = mapped_column(
        String(9),
        comment="交互类型：plan 正式计划审批、operation 具体操作审批、input 等待实际补充输入。",
    )

    request_key: Mapped[str] = mapped_column(
        String(64),
        comment="服务端派生的稳定请求身份，小写 SHA-256 十六进制；原 Run 内唯一，节点重入复用。",
    )

    target_id: Mapped[UUID] = mapped_column(
        comment="已绑定的计划草案 UUID、原执行 UUID 或原补充问题 UUID；目标绑定不替代当前授权。",
    )

    request_payload: Mapped[dict] = mapped_column(
        JSONB(none_as_null=True),
        comment="脱敏的待审核实际内容或补充问题，JSON 对象上限 262144 字节；凭证仅保留可信引用。",
    )

    request_hash: Mapped[str] = mapped_column(
        String(64),
        comment="规范化实际待响应内容的小写 SHA-256 十六进制；绑定可信身份、对象和适用配置。",
    )

    status: Mapped[str] = mapped_column(
        String(11),
        server_default=text("'pending'"),
        comment="pending 待响应、approved 已批准、rejected 已拒绝或要求重规划、provided 已补充输入、invalidated 已失效；独立于 Run 状态。",
    )

    response_id: Mapped[UUID | None] = mapped_column(
        comment="原 Run 内唯一的客户端响应 UUID；尚无有效响应时为空，重复提交复用原值。",
    )

    decision: Mapped[str | None] = mapped_column(
        String(17),
        comment="approve 批准、amend_and_approve 修改后批准、reject 拒绝、replan 要求重规划、provide_input 实际补充输入；尚无有效响应时为空。",
    )

    response_hash: Mapped[str | None] = mapped_column(
        String(64),
        comment="实际有效响应的规范化小写 SHA-256 十六进制，用于检测同身份不同响应；尚未响应时为空。",
    )

    decision_payload: Mapped[dict | None] = mapped_column(
        JSONB(none_as_null=True),
        comment="经校验的修改后批准计划实际内容，JSON 对象上限 262144 字节；其他响应为空。",
    )

    decision_reason: Mapped[str | None] = mapped_column(
        Text,
        comment="可选的拒绝或重规划原因，上限 2048 字节；其他响应为空，不作为会话消息。",
    )

    input_message_id: Mapped[int | None] = mapped_column(
        BigInteger,
        comment="实际补充任务表达的业务消息 ID，与来源会话联合验证及去重；审批和控制响应为空。",
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.clock_timestamp(),
        comment="服务端写入可靠交互请求的带时区时间。",
    )

    decided_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        comment="收到有效响应的带时区时间；无有效响应时为空，失效仍保留既有响应。",
    )

    consumed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        comment="原节点实际应用有效决定或消费补充输入的带时区时间；未消费时为空，不代表外部执行成功。",
    )

    memory_generation: Mapped[int | None] = mapped_column(BigInteger,
        comment="实际用户补充任务表达可靠收到时的用户记忆代号；旧响应、审批及纯控制为空")
