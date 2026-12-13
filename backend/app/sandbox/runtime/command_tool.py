"""Expose only the current Run's quota-backed command environment."""

from langchain_core.tools import StructuredTool
from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.extensions.runtime.skill_script import compact, sandbox_command
from app.extensions.runtime.skill_tool import SkillReference, stage_skill_input
from app.tools.services.tool_registry import ToolDefinition, ToolPolicy, require_executor
from app.workspace.services.files import WorkspaceError

SANDBOX_EXECUTE = 'sandbox:execute'
EXECUTE_COMMAND = 'execute_command'


class SkillScript(SkillReference):
    path: str = Field(min_length=1, max_length=360)
    arguments: list[str] = Field(default_factory=list, max_length=16)

    @model_validator(mode="after")
    def bounded_arguments(self):
        if any("\0" in value for value in self.arguments) or sum(len(value.encode()) for value in self.arguments) > 1024:
            raise ValueError("技能脚本参数超限或包含空字符")
        return self


class SandboxCommand(BaseModel):
    model_config = ConfigDict(strict=True, extra='forbid')
    command: str | None = Field(default=None, min_length=1, max_length=3500)
    skill_script: SkillScript | None = None
    timeout_seconds: int = Field(default=10, ge=1, le=30)

    @model_validator(mode="after")
    def one_command(self):
        if (self.command is None) == (self.skill_script is None):
            raise ValueError("请选择命令或已加载技能的脚本")
        return self


class SandboxCommandResult(BaseModel):
    model_config = ConfigDict(strict=True, extra='forbid')
    output: str
    exit_code: int | None
    timed_out: bool
    truncated: bool
    skill_resource_ref: SkillReference | None = Field(default=None, exclude_if=lambda value: value is None)


def command_tool(workspace, skills=None):
    from app.sandbox.services.docker_environment import SandboxError

    async def execute(scope, query, *, execution, result_budget):
        output_limit = min(64 * 1024, max(256, result_budget))
        async def run(command):
            return await workspace.execute_command(scope, execution.run_id, execution.run_generation, command,
                                                  timeout=query.timeout_seconds, max_output=output_limit)
        try:
            if query.skill_script is not None:
                if skills is None:
                    raise WorkspaceError('skill_unavailable')
                script = query.skill_script
                async with skills.command(scope.user_id, script) as package:
                    files = {path: value for path, value in package.files.items() if isinstance(value, str)}
                    assets = {path: value for path, value in package.files.items() if isinstance(value, dict)}
                    staged = None
                    if assets:
                        path = f'inputs/skill-assets-{script.content_sha256}.json'
                        staged = await stage_skill_input(workspace, scope, execution, path, compact(assets))
                    result = await run(sandbox_command(files, script.path, script.arguments, staged))
            else:
                result = await run(query.command)
        except SandboxError:
            raise WorkspaceError('storage_unavailable') from None
        if result.timed_out:
            raise WorkspaceError('command_timeout')
        if result.truncated or result.exit_code is None:
            raise WorkspaceError('command_output_incomplete')
        answer = {'output': result.output.decode('utf-8', errors='replace'), 'exit_code': result.exit_code,
                  'timed_out': result.timed_out, 'truncated': result.truncated}
        if query.skill_script is not None:
            answer['skill_resource_ref'] = query.skill_script.model_dump(include={'skill_id', 'revision', 'content_sha256'})
        return answer

    return ToolDefinition(
        StructuredTool.from_function(coroutine=require_executor, name=EXECUTE_COMMAND, args_schema=SandboxCommand,
            description='在当前 Run 的断网 Docker Sandbox 执行命令。使用 /workspace/work 和 /workspace/outputs。运行启用技能的脚本时通过 skill_script 指定版本、摘要及脚本。请检查实际退出码、超时和截断状态。'),
        SandboxCommandResult,
        ToolPolicy(permission=SANDBOX_EXECUTE, scene='sandbox_command', timeout_seconds=60., effect='workspace_write',
                   max_input_bytes=16 * 1024, max_output_bytes=32 * 1024**2),
        execute,
    )
