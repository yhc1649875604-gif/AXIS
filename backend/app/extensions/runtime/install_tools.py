"""Ask before installing bounded content or creating a remote MCP connection."""

from typing import Literal

from langchain_core.tools import StructuredTool
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from typing import Annotated

from app.core.exceptions import ChatRunError
from app.extensions.clients.remote_mcp import MCPUnavailable, validate_endpoint
from app.extensions.schemas.install_source import SkillInstall, ToolInstall
from app.extensions.schemas.python_tool import PythonToolSource
from app.extensions.schemas.text_skill import SkillSource
from app.tools.services.tool_registry import ToolDefinition, ToolPolicy, require_executor

INSTALL_SKILL = 'install_skill'
INSTALL_TOOL = 'install_tool'
CONNECT_MCP = 'connect_mcp'
EXTENSION_INSTALL = 'extension:install'
MANAGED_INSTALLS = frozenset((INSTALL_SKILL, INSTALL_TOOL, CONNECT_MCP))


class InstalledExtension(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    extension_id: str
    name: str
    revision: int
    validation_state: str
    validation_error: str | None
    enabled: bool
    credential_action: str | None = Field(default=None, exclude_if=lambda value: value is None)


class MCPConnection(BaseModel):
    model_config = ConfigDict(strict=True, extra='forbid', hide_input_in_errors=True)
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]
    endpoint: str = Field(min_length=1, max_length=2048)
    auth: Literal['none', 'oauth', 'api_key', 'bearer'] = 'none'


def normalized_connection(query):
    try:
        return {**query.model_dump(), 'endpoint': str(validate_endpoint(query.endpoint))}
    except MCPUnavailable:
        raise ChatRunError('mcp_endpoint_invalid', '远程 MCP 需要明确的 HTTPS 地址。', 422) from None


def result(row, *, credential_action=None):
    return {'extension_id': str(row.id), 'name': row.name, 'revision': row.revision,
            'validation_state': row.validation_state, 'validation_error': row.validation_error,
            'enabled': row.enabled, 'credential_action': credential_action}


def install_extension_tool(service, *, skill=False, sources=None):
    async def execute(scope, source, *, execution=None):
        if source.source_ref is not None:
            if sources is None or execution is None:
                raise ChatRunError('extension_source_unavailable', '此任务未配置受控扩展来源。', 422)
            source = await sources.resolve(source, scope, execution.run_id, execution.run_generation, skill=skill)
        else:
            schema = SkillSource if skill else PythonToolSource
            source = schema.model_validate(source.model_dump(exclude={'source_ref'}))
        return result(await service.put(scope.user_id, source))

    name, schema, description = (
        (INSTALL_SKILL, SkillInstall, '按用户明确请求提交 SKILL.md 或固定来源。批准绑定内容；在技能管理中单独启用。')
        if skill else
        (INSTALL_TOOL, ToolInstall, '按用户明确请求提交 Python 源码或固定来源、输入定义及测试参数。批准与隔离校验后在工具管理中单独启用。')
    )
    return ToolDefinition(
        StructuredTool.from_function(coroutine=require_executor, name=name, args_schema=schema, description=description),
        InstalledExtension,
        ToolPolicy(permission=EXTENSION_INSTALL, scene='extension_management', timeout_seconds=60.,
                   effect='extension_execution', requires_approval=True, max_input_bytes=32 * 1024, max_output_bytes=2048),
        execute,
    )


def connect_mcp_tool(service):
    async def execute(scope, query, *, execution=None):
        source = normalized_connection(query)
        return result(await service.connect(scope.user_id, source),
                      credential_action='open_mcp_management' if query.auth != 'none' else None)

    return ToolDefinition(
        StructuredTool.from_function(coroutine=require_executor, name=CONNECT_MCP, args_schema=MCPConnection,
            description='按用户明确请求连接指定名称及 HTTPS 端点的远程 MCP。凭证和 OAuth 在 AXIS 管理中完成。'),
        InstalledExtension,
        ToolPolicy(permission=EXTENSION_INSTALL, scene='extension_management', timeout_seconds=45.,
                   effect='extension_execution', requires_approval=True, max_input_bytes=4096, max_output_bytes=2048),
        execute,
    )
