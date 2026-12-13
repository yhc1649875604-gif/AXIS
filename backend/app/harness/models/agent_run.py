from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    BigInteger,
    DateTime,
    Identity,
    Integer,
    SmallInteger,
    String,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class AgentRun(Base):
    """运行映射，约束与索引由版本化 SQL 管理。"""

    __tablename__ = "agent_runs"
    __table_args__ = {
        "schema": "agent",
        "comment": "Agent 主子运行权威记录，保存请求幂等、执行资格、生命周期、业务消息和来源归属。",
    }

    id: Mapped[int] = mapped_column(
        BigInteger,
        Identity(),
        primary_key=True,
        comment="Agent执行记录主键，自增BIGINT",
    )
    user_id: Mapped[int] = mapped_column(BigInteger, comment="发起Agent执行的用户ID")
    conversation_id: Mapped[int | None] = mapped_column(
        BigInteger,
        comment="现存所属会话 ID；外键联合校验用户归属。仅 Harness 正式终态且来源会话已删除的保留记录为空。",
    )
    user_message_id: Mapped[int | None] = mapped_column(
        BigInteger,
        comment="同会话触发主 Run 的真实用户消息 ID；子 Run 和已删除来源会话的终态保留记录为空。",
    )
    assistant_message_id: Mapped[int | None] = mapped_column(
        BigInteger,
        comment="同会话的助手业务回复 ID；可关联 Harness 主 Run 的终态部分回复；无回复、子 Run 或来源会话已删除时为空。",
    )
    client_request_id: Mapped[UUID] = mapped_column(
        comment="客户端请求唯一标识UUID，同一次网络重试必须复用"
    )
    request_fingerprint: Mapped[str] = mapped_column(
        String(64),
        comment="请求内容与固定模型配置经规范化生成的 SHA-256 小写十六进制指纹，用于同键请求对账。",
    )
    fingerprint_version: Mapped[int] = mapped_column(
        SmallInteger,
        server_default=text("1"),
        comment="请求指纹算法与规范化协议版本",
    )
    model_id: Mapped[str] = mapped_column(
        String, comment="本次执行固定的平台模型标识，用于请求重放和结果追溯。"
    )
    status: Mapped[str] = mapped_column(
        String(20),
        server_default=text("'pending'"),
        comment="执行状态：pending 待领取、running 执行、waiting 等待、paused 暂停、completed 已完成、failed 失败、cancelled 已取消、timed_out 超时终止；interrupted 仅旧协议历史或旧入口过渡使用。",
    )
    protocol_version: Mapped[int] = mapped_column(
        SmallInteger,
        server_default=text("1"),
        comment="持久化执行协议：1 为旧执行流程，2 为 Harness；两者的恢复现场互不兼容。",
    )
    parent_run_id: Mapped[int | None] = mapped_column(
        BigInteger,
        comment="一次性子 Run 的直接主 Run ID；主 Run 为空。父子必须属于同用户、同来源会话。",
    )
    source_conversation_id: Mapped[int | None] = mapped_column(
        BigInteger,
        comment="Harness 主子 Run 的原始会话 ID；终态按需保留，删除会话后仍保留此身份；旧协议为空。",
    )
    result_completeness: Mapped[str | None] = mapped_column(
        String(8),
        comment="Harness 主 Run 助手回复的结果完整性：complete 完整、partial 部分；无可见回复或旧协议为空。",
    )
    generation: Mapped[int] = mapped_column(
        Integer,
        server_default=text("0"),
        comment="执行代次，用于拒绝过期执行者提交结果",
    )
    lease_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), comment="当前执行资格到期时间，用于识别失联执行"
    )
    error_code: Mapped[str | None] = mapped_column(
        String(64), comment="执行失败的安全错误代码，不保存敏感原始异常"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        comment="Agent执行记录创建时间",
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        comment="Agent执行记录最后更新时间，由业务写入逻辑维护",
    )
    finished_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), comment="Agent执行进入最终状态的时间"
    )

    memory_generation: Mapped[int | None] = mapped_column(BigInteger,
        comment="主用户请求可靠接收时的长期记忆代号，排队启动及恢复沿用；旧请求或子 Run 为空")
    memory_maintenance_status: Mapped[str | None] = mapped_column(String(10),
        comment="每个有效终态主 Run 唯一的独立记忆维护状态：pending 待处理或补交、running 已领取、succeeded 已完成、skipped 来源不适用或失效、failed 有限重试后失败；空为尚未建立任务或不适用")
    memory_maintenance_attempt: Mapped[int | None] = mapped_column(SmallInteger,
        comment="独立维护任务的领取尝试次数（0 至 3），同时作为拒绝旧执行者提交的尝试代次；无维护任务为空")
    memory_maintenance_lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True),
        comment="当前维护尝试的可靠资格到期时间，带时区；仅 running 状态非空")

    delegate_execution_id: Mapped[UUID | None] = mapped_column(
        comment="子 Run 对应父 Run 统一委派工具执行 UUID，同一父 Run 与执行身份唯一；主 Run 为空。",
        deferred=True,
    )
    subagent_spec: Mapped[dict | None] = mapped_column(
        JSONB(none_as_null=True), deferred=True,
        comment="子 Run 已核验的委派配置、任务、工具与技能快照及静态配置身份；不保存凭证；主 Run 为空。",
    )
    rag_scope: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True), comment="可靠受理的 RAG 范围 JSON，包含 auto、selected、off 模式及按需知识库 UUID 列表；空为旧版本请求；子 Run 保存父级权限交集且恢复重新核验")
