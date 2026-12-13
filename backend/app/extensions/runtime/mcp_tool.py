"""Bind a remote tool reference to its current extension and operation approval."""

import json
from contextlib import asynccontextmanager
from time import time
from uuid import UUID

from langchain_core.tools import StructuredTool
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select, update

from app.core.exceptions import ChatRunError
from app.extensions.clients.remote_mcp import (
    MCPDefinitionChanged,
    MCPOutcomeUnknown,
    MCPSnapshot,
    MCPUnavailable,
    RemoteMCP,
    reject_reflected_credential,
)
from app.extensions.repositories.user_extensions import lock_active_revision
from app.extensions.repositories.user_extensions import user_extensions as extensions
from app.extensions.schemas.mcp_schema import checked_schema
from app.extensions.services.credentials import CredentialUnavailable
from app.tools.services.tool_registry import (
    REMOTE_MCP,
    REMOTE_MCP_PERMISSION,
    ToolDefinition,
    ToolPolicy,
    require_executor,
)


class RemoteMCPArguments(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    service_id: str = Field(pattern=r"^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$")
    name: str = Field(min_length=1, max_length=128)
    arguments: dict


class RemoteMCPResult(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    data: dict


def revoked():
    return ChatRunError("mcp_changed", "服务已停用或授权已变更，请重新选择当前可用的工具。")


class RemoteMCPTools:
    def __init__(self, sessions, cipher):
        self.sessions = sessions
        self.cipher = cipher

    @staticmethod
    def available(user_id):
        return (
            extensions.c.user_id == user_id,
            extensions.c.kind == "remote_mcp",
            extensions.c.enabled.is_(True),
            extensions.c.validation_state == "passed",
        )

    async def guidance(self, user_id):
        async with self.sessions() as db:
            rows = (await db.execute(select(
                extensions.c.id, extensions.c.name, extensions.c.validation_report,
            ).where(*self.available(user_id)).order_by(extensions.c.name))).all()
        views = []
        for row in rows:
            for tool in row.validation_report["tools"]:
                view = {
                    "service_id": str(row.id), "service": row.name,
                    "name": tool["name"], "input_schema": tool["inputSchema"],
                }
                if isinstance(tool.get("description"), str):
                    view["description"] = tool["description"][:200]
                encoded = json.dumps([*views, view], ensure_ascii=False)
                if len(encoded.encode()) > 6_000:
                    return views, True
                views.append(view)
        return views, False

    async def snapshot(self, scope, query):
        extension_id = UUID(query.service_id)
        async with self.sessions() as db:
            row = (await db.execute(select(extensions).where(
                *self.available(scope.user_id), extensions.c.id == extension_id,
            ))).one_or_none()
        if row is None:
            raise revoked()
        info = row.validation_report
        definition = next((item for item in info["tools"] if item["name"] == query.name), None)
        if definition is None or not checked_schema(definition["inputSchema"]).is_valid(query.arguments):
            raise ValueError("远程工具参数与当前定义不一致")
        endpoint = row.config["endpoint"]
        auth_header = None
        if row.config["auth"] != "none":
            if not row.credential_ciphertext:
                raise revoked()
            try:
                credential = self.cipher.open(
                    scope.user_id, extension_id, endpoint, row.credential_ciphertext,
                ).decode("ascii")
                if row.config["auth"] == "oauth":
                    envelope = json.loads(credential)
                    if envelope["expires_at"] <= time():
                        raise revoked()
                    credential = envelope["access_token"]
                auth_header = ("X-API-Key", credential) if row.config["auth"] == "api_key" else ("Authorization", f"Bearer {credential}")
                reject_reflected_credential(query.model_dump(), auth_header)
            except (CredentialUnavailable, MCPUnavailable, UnicodeDecodeError, ValueError, KeyError, TypeError):
                raise revoked() from None
        return row, MCPSnapshot(tuple(info["tools"]), info["definition_sha256"]), auth_header

    @staticmethod
    def target(row):
        return {"service": row.name, "endpoint": row.config["endpoint"], "revision": row.revision, "configuration_sha256": row.content_sha256}

    async def approval_target(self, scope, query):
        row, _, _ = await self.snapshot(scope, query)
        return self.target(row)

    async def execute(self, scope, query, *, approved_target, authorize):
        row, snapshot, header = await self.snapshot(scope, query)
        if self.target(row) != approved_target:
            raise revoked()

        @asynccontextmanager
        async def dispatch_guard():
            await authorize()
            async with self.sessions.begin() as db:
                if not await lock_active_revision(db, scope.user_id, "remote_mcp", row.id, row.revision):
                    raise revoked()
                await self.snapshot(scope, query)
                yield

        try:
            document = await RemoteMCP(row.config["endpoint"]).call(
                snapshot, query.name, query.arguments, auth_header=header, dispatch_guard=dispatch_guard,
            )
            if document.get('isError', False) is not False:
                raise ChatRunError('mcp_tool_failed', '远程工具返回了错误。')
            # Tools emit only their validated JSON/text data via the existing result path.
            # Refuse unsupported binary/resource output before model context assembly.
            content = document.get("content", [])
            if any(part.get("type") != "text" for part in content):
                raise ChatRunError("mcp_output_unsupported", "远程工具返回了未开放的结果类型。")
            return {"data": document}
        except MCPDefinitionChanged:
            async with self.sessions.begin() as db:
                await db.execute(update(extensions).where(
                    *self.available(scope.user_id), extensions.c.id == row.id, extensions.c.revision == row.revision,
                ).values(enabled=False, validation_state="pending", content_sha256=None, validation_report=None,
                         revision=extensions.c.revision + 1, updated_at=func.clock_timestamp()))
            raise revoked() from None
        except MCPOutcomeUnknown:
            # Only the execution ledger can settle the effect as unknown.
            raise
        except MCPUnavailable:
            raise ChatRunError("mcp_unavailable", "远程 MCP 暂不可用。") from None

    def tool(self):
        return ToolDefinition(
            StructuredTool.from_function(
                coroutine=require_executor, name=REMOTE_MCP, args_schema=RemoteMCPArguments,
                description="调用当前用户已启用的远程 MCP 工具，只使用运行上下文中的服务 UUID、真实工具名称和参数。每次执行前需用户批准。",
            ),
            RemoteMCPResult,
            ToolPolicy(
                permission=REMOTE_MCP_PERMISSION, scene="remote_mcp", timeout_seconds=35.0,
                effect="remote_operation", requires_approval=True, max_input_bytes=272 * 1024,
                max_output_bytes=2 * 1024**2,
            ),
            self.execute,
        )
