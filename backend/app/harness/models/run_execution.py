from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    BigInteger,
    DateTime,
    ForeignKey,
    Integer,
    SmallInteger,
    String,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


# Current operations whose terminal result is entirely managed by the Harness.
# Unknown or external operations still require explicit reconciliation.
RECLAIMABLE_TOOL_OPERATIONS = ("declare_file_delivery", "import_formal_artifact", "get_conversation_status", "write_todos", "request_user_input", "read_background_result", "load_skill", "read_skill_resource", "read_memory", "list_knowledge_bases", "search_knowledge_base", "delegate_task")


class RunExecution(Base):
    """模型与工具的可靠调用记录，约束与索引由审核 SQL 管理。"""

    __tablename__ = "run_executions"
    __table_args__ = {
        "schema": "agent",
        "comment": "Harness 模型与工具调用的最小执行台账，按同一执行身份记录单次实际尝试、资源预留和安全结果；允许可信后台工具在首尝试记录保存有界脱敏恢复参数，不保存凭证。",
    }

    execution_id: Mapped[UUID] = mapped_column(
        primary_key=True,
        comment="同一逻辑调用跨核查与有限重试的稳定 UUID；与实际尝试序号组成主键。",
    )

    attempt: Mapped[int] = mapped_column(
        SmallInteger,
        primary_key=True,
        comment="执行尝试序号，从 1 开始；单模型调用最多 3 次、工具最多 2 次，包含首次调用和安全重试。",
    )

    run_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("agent.agent_runs.id", ondelete="RESTRICT"),
        comment="所属 Run ID；用户及会话从 Run 核验，Run 有执行依赖时不可直接删除。",
    )

    kind: Mapped[str] = mapped_column(
        String(5),
        comment="调用种类，model 为模型请求，tool 为统一工具执行。",
    )

    invocation_key: Mapped[str] = mapped_column(
        String(64),
        comment="可信调用身份的 SHA-256 小写十六进制摘要；工具身份绑定同一 Run、AIMessage 和 tool_call_id，不含参数或凭证。",
    )

    operation: Mapped[str] = mapped_column(
        String(64),
        comment="已注册模型或工具的服务端标识，用于核验、计量及审计。",
    )

    run_generation: Mapped[int] = mapped_column(
        Integer,
        comment="登记调用时有效的 Run 领取代次，用于拒绝失效执行者开始新操作或提交结果。",
    )

    status: Mapped[str] = mapped_column(
        String(16),
        comment="waiting 等待可用名额、running 已取得占用且可能开始、succeeded 已保存结果、failed 明确失败、unknown 结果或停止情况未知、denied 准入拒绝、not_started 确认未执行。",
    )

    reserved_tokens: Mapped[int] = mapped_column(
        Integer,
        server_default=text("0"),
        comment="模型调用的完整输入估计与允许输出预留之和，单位 Token；工具行固定为 0。",
    )

    actual_input_tokens: Mapped[int | None] = mapped_column(
        Integer,
        comment="供应商报告的实际输入 Token；未取得可信计量时为空，与保守预留分开。",
    )

    actual_output_tokens: Mapped[int | None] = mapped_column(
        Integer,
        comment="供应商报告的实际输出 Token；未取得可信计量时为空，与保守预留分开。",
    )

    result: Mapped[dict | None] = mapped_column(
        JSONB(none_as_null=True),
        comment="已成功调用的有界、脱敏、可复用结果或受控引用，JSON 对象；模型结果上限 225 MiB（含转义和调用参数），工具结果上限 256 KiB；其他状态为空。",
    )

    error_code: Mapped[str | None] = mapped_column(
        String(64),
        comment="拒绝或未成功结束的安全原因码，不含原始异常或业务正文；成功、等待和正在执行时为空。",
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.clock_timestamp(),
        comment="调用尝试登记时间，数据库生成的带时区时间。",
    )

    started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        comment="取得占用的数据库时间，从未取得时为空；not_started 可保留该时间，表示取得占用后确认未执行。",
    )

    finished_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        comment="实际结果、明确未开始或待核查状态入账的数据库时间；等待及执行中为空。",
    )

    background_request: Mapped[dict | None] = mapped_column(
        JSONB(none_as_null=True),
        comment='仅在受理的后台工具首尝试保存的有界 JSON 对象（上限 262144 字节），包含原 AIMessage ID、tool_call_id、规范化安全参数或引用、真实有效配置 SHA-256 指纹及按需业务幂等键；task_id 复用 execution_id，普通同步调用和后续尝试为空，不代表任务完成，不保存凭证。',
    )

    background_consumed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        comment='后台任务最终真实结果已由所属主 Run 安全节点可靠纳入 Checkpoint 后，服务端核对原 task_id 和最新尝试并确认消费的带时区时间；仅在首尝试记录，尚未消费或普通同步调用为空；未知结果仍保护实际资源，不作为完成消费。',
    )
