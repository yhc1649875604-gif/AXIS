"""Short-lived OAuth authorization bound to one user, service and revision."""

import asyncio
import hashlib
import json
from contextlib import suppress
from dataclasses import dataclass, field
from time import monotonic, time
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

from sqlalchemy import select

from app.core.exceptions import ChatRunError
from app.extensions.clients.mcp_oauth import authorize_discovery
from app.extensions.clients.remote_mcp import MCPUnavailable, RemoteMCP, validate_endpoint
from app.extensions.repositories.user_extensions import user_extensions as extensions
from app.extensions.schemas.remote_mcp import MCPAuthorizationStatus
from app.extensions.services.remote_mcp import MAX_REPORT_BYTES

CALLBACK_PATH = "/api/extensions/mcp/oauth/callback"
FLOW_SECONDS = 180


@dataclass
class PendingGrant:
    user_id: int
    extension_id: UUID
    revision: int
    deadline: float
    response: asyncio.Future = field(repr=False)
    task: asyncio.Task | None = field(default=None, repr=False)
    url: str | None = field(default=None, repr=False)
    state: str = "discovering"


class MCPOAuthGrants:
    def __init__(self, admission, callback_url):
        self.admission = admission
        self.callback_url = str(validate_endpoint(callback_url))
        if urlsplit(self.callback_url).path != CALLBACK_PATH:
            raise ValueError("OAuth 回调必须指向固定 MCP 回调路径")
        self.pending: dict[tuple[int, UUID], PendingGrant] = {}
        self.callbacks: dict[str, PendingGrant] = {}

    async def start(self, user_id, extension_id, request):
        self.purge()
        identity = user_id, extension_id
        if identity in self.pending and self.pending[identity].task and not self.pending[identity].task.done():
            raise ChatRunError("oauth_busy", "此服务已有一项待完成的 OAuth 授权。")
        if len(self.pending) >= 16 or sum(1 for key in self.pending if key[0] == user_id) >= 3:
            raise ChatRunError("oauth_busy", "当前 OAuth 授权请求已达上限。", 429)
        try:
            issuer = str(validate_endpoint(request.issuer))
        except MCPUnavailable:
            raise ChatRunError("oauth_issuer_invalid", "请提供明确的 HTTPS 授权发行方。", 422) from None
        command = self.admission.edit(user_id, extension_id, request.revision).where(
            extensions.c.config["auth"].astext == "oauth",
        ).values(enabled=False, validation_state="validating", content_sha256=None,
                 validation_report=None, credential_ciphertext=None)
        async with self.admission.sessions.begin() as db:
            row = (await db.execute(command.returning(extensions.c.config, extensions.c.revision))).one_or_none()
        if row is None:
            raise ChatRunError("extension_changed", "服务配置已变更，请刷新后重试。")
        state = PendingGrant(user_id, extension_id, row.revision, monotonic() + FLOW_SECONDS,
                             asyncio.get_running_loop().create_future())
        self.pending[identity] = state
        state.task = asyncio.create_task(self.perform(state, row.config, issuer, request.scopes))
        return MCPAuthorizationStatus(state="discovering")

    async def perform(self, grant, config, issuer, scopes):
        from mcp.shared.auth import AuthorizationCodeResult

        callback_state = None

        async def present(url):
            nonlocal callback_state
            state = parse_qs(urlsplit(url).query).get("state", [])
            if len(state) != 1 or len(state[0]) < 32 or callback_state is not None:
                raise MCPUnavailable("OAuth 授权状态无效")
            callback_state = state[0]
            self.callbacks[callback_state] = grant
            grant.url, grant.state = url, "authorize"

        async def receive():
            response = await grant.response
            if response is None:
                raise MCPUnavailable("用户取消了 OAuth 授权")
            return AuthorizationCodeResult(**response)

        command = self.admission.edit(grant.user_id, grant.extension_id, grant.revision)
        try:
            remote = RemoteMCP(config["endpoint"])
            async with asyncio.timeout_at(grant.deadline):
                snapshot, tokens = await authorize_discovery(remote, issuer, scopes, self.callback_url, present, receive)
                report = {"tools": snapshot.tools, "definition_sha256": snapshot.sha256}
                if len(json.dumps(report, ensure_ascii=False).encode()) > MAX_REPORT_BYTES:
                    raise MCPUnavailable("OAuth 工具快照过大")
                # OAuth clients and refresh material remain inside the SDK flow.
                # A subsequent login is required when this short-lived token expires.
                envelope = json.dumps({"access_token": tokens.access_token, "expires_at": int(time()) + tokens.expires_in})
                digest = hashlib.sha256(json.dumps(
                    [config, issuer, sorted(set(scopes)), snapshot.sha256], sort_keys=True, ensure_ascii=True,
                ).encode()).hexdigest()
                ciphertext = self.admission.cipher.seal(grant.user_id, grant.extension_id, config["endpoint"], envelope.encode())
                async with self.admission.sessions.begin() as db:
                    revision = await db.scalar(command.values(
                        config={**config, "issuer": issuer, "scopes": sorted(set(scopes))},
                        validation_state="passed", validation_report=report,
                        content_sha256=digest, credential_ciphertext=ciphertext,
                    ).returning(extensions.c.revision))
                grant.state = "complete" if revision else "failed"
        except asyncio.CancelledError:
            raise
        except Exception:
            # Library exception details and tracebacks may include sensitive parameters.
            grant.state = "failed"
            with suppress(Exception):
                async with self.admission.sessions.begin() as db:
                    await db.execute(command.values(validation_state="rejected", validation_report={
                        "error": "OAuth 授权或认证发现未通过，请检查目标、权限与登录结果。",
                    }))
        finally:
            grant.url = None
            if callback_state:
                self.callbacks.pop(callback_state, None)
            grant.deadline = monotonic() + 60

    async def status(self, user_id, extension_id):
        self.purge()
        grant = self.pending.get((user_id, extension_id))
        if grant is None:
            raise ChatRunError("oauth_not_found", "OAuth 请求不存在或已过期。", 404)
        if grant.task and not grant.task.done() and not await self.current(grant):
            await self.cancel(user_id, extension_id)
            return MCPAuthorizationStatus(state="failed")
        return MCPAuthorizationStatus(state=grant.state, auth_url=grant.url)

    async def callback(self, parameters):
        if any(len(parameters.getlist(key)) > 1 for key in ("state", "code", "iss", "error")):
            return False
        state, code, issuer = [parameters.get(key, "") for key in ("state", "code", "iss")]
        if len(state) > 128 or len(code) > 4096 or len(issuer) > 2048:
            return False
        grant = self.callbacks.pop(state, None)
        if grant is None or grant.deadline < monotonic() or grant.response.done() or not await self.current(grant):
            return False
        grant.state, grant.url = "verifying", None
        grant.response.set_result({"state": state, "code": code, "iss": issuer or None} if code and not parameters.get("error") else None)
        return True

    async def current(self, grant):
        async with self.admission.sessions() as db:
            return await db.scalar(select(extensions.c.revision).where(
                *self.admission.owned(grant.user_id), extensions.c.id == grant.extension_id,
                extensions.c.validation_state == "validating",
            )) == grant.revision

    async def cancel(self, user_id, extension_id):
        grant = self.pending.pop((user_id, extension_id), None)
        if grant and grant.task and not grant.task.done():
            grant.task.cancel()
            await asyncio.gather(grant.task, return_exceptions=True)

    async def close(self):
        for user_id, extension_id in list(self.pending):
            await self.cancel(user_id, extension_id)

    def purge(self):
        for identity, grant in list(self.pending.items()):
            if grant.task and grant.task.done() and grant.deadline <= monotonic():
                self.pending.pop(identity)
