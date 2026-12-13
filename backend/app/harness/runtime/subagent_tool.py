from uuid import UUID

from langchain_core.tools import StructuredTool
from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.harness.schemas.subagent import Guidance, Name, ToolId
from app.rag.schemas.run_scope import RagScope
from app.tools.services.tool_registry import ToolDefinition, ToolPolicy, require_executor

DELEGATE_TASK = "delegate_task"
SUBAGENT_DELEGATE = "subagent:delegate"


class DelegatedMCP(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    service_id: str = Field(pattern=r"^[a-f0-9-]{36}$")
    name: str = Field(min_length=1, max_length=128)


class DelegatedProject(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    grant: str = Field(pattern=r"^[a-f0-9-]{36}$")
    paths: list[str] = Field(min_length=1, max_length=12)
    write: bool = False


class DelegatedReference(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    path: str = Field(min_length=1, max_length=512)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class DelegateArguments(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    agent_id: str | None = None
    task: Guidance
    name: Name | None = None
    instructions: Guidance | None = None
    tools: list[ToolId] | None = Field(default=None, max_length=24)
    skills: list[str] | None = Field(default=None, max_length=12)
    rag_scope: RagScope | None = None
    background: bool = False
    mcp: list[DelegatedMCP] = Field(default_factory=list, max_length=12)
    projects: list[DelegatedProject] = Field(default_factory=list, max_length=4)
    isolated_workspace: bool = False
    context_refs: list[DelegatedReference] = Field(default_factory=list, max_length=6)

    @model_validator(mode="after")
    def select_config(self):
        if self.agent_id is not None:
            UUID(self.agent_id)
            if any(value is not None for value in (self.name, self.instructions, self.tools, self.skills)):
                raise ValueError("静态委派不能覆盖已保存的指导、工具或技能")
        elif not self.name or not self.instructions:
            raise ValueError("动态委派需要任务名称及指导")
        if self.skills is not None:
            for skill in self.skills:
                UUID(skill)
        return self


class DelegateResult(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    status: str
    task_id: str


def delegate_tool():
    return ToolDefinition(
        StructuredTool.from_function(coroutine=require_executor, name=DELEGATE_TASK,
            description="委派一个独立子任务。静态使用 agent_id。动态提供 name、instructions 与明确分配的工具。MCP 和项目文件必须明确给出本任务所用的授权范围。需要文件处理或运行代码时显式申请隔离工作区。长任务说明先写入父工作区，task 字段说明应读取的文件。context_refs 给出父工作区 path 和实际 sha256，子级使用 read_file 的 parent: 前缀分页。",
            args_schema=DelegateArguments), DelegateResult,
        ToolPolicy(permission=SUBAGENT_DELEGATE, scene="subagent_delegate", timeout_seconds=5.,
                   harness_read_only=True, allow_background=True, max_input_bytes=16 * 1024),
        require_executor,
    )
