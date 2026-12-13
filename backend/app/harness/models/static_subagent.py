from datetime import datetime
from uuid import UUID

from sqlalchemy import BigInteger, Boolean, DateTime, ForeignKey, String, Text, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class StaticSubagent(Base):
    __tablename__ = "static_subagents"
    __table_args__ = {"schema": "agent", "comment": "用户主动保存的静态子 Agent 声明式配置；运行实例沿用 agent_runs"}

    id: Mapped[UUID] = mapped_column(primary_key=True, server_default=text("gen_random_uuid()"), comment="静态配置唯一 UUID，委派以此稳定身份查找")
    user_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("agent.users.id", ondelete="CASCADE"), comment="配置所有者用户 ID，仅所有者可管理")
    name: Mapped[str] = mapped_column(String(100), comment="配置展示名称，非空且最长 100 字符")
    description: Mapped[str] = mapped_column(Text, server_default=text("''"), comment="职责说明，空字符串表示未填写，仅用于主 Agent 选择")
    system_prompt: Mapped[str] = mapped_column(Text, comment="用户保存的子任务指导，非空，不构成权限授予")
    tool_ids: Mapped[list[str]] = mapped_column(JSONB, server_default=text("'[]'::jsonb"), comment="声明式工具标识 JSON 数组，空数组表示无声明工具，服务端与父级实际授权取交集")
    skill_ids: Mapped[list[str]] = mapped_column(JSONB, server_default=text("'[]'::jsonb"), comment="声明式 Skill 标识 JSON 数组，空数组表示无声明 Skill，服务端核验当前有效资格")
    model_id: Mapped[str | None] = mapped_column(String(64), comment="可选已注册平台模型 ID，为空时继承父 Run 模型")
    enabled: Mapped[bool] = mapped_column(Boolean, server_default=text("true"), comment="用户是否启用静态配置，禁用后不可新委派且旧现场须复核")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=text("clock_timestamp()"), comment="用户保存配置的带时区创建时间")
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=text("clock_timestamp()"), comment="配置最后修改的带时区时间，支持判断原委派配置是否仍有效")
