"""Remote MCP admission over the unified P3 extension catalog."""

import asyncio
import hashlib
import json
from uuid import uuid4

from sqlalchemy import delete, func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError

from app.auth.models.user import User
from app.core.exceptions import ChatRunError
from app.extensions.clients.remote_mcp import MCPUnavailable, RemoteMCP
from app.extensions.repositories.user_extensions import user_extensions as extensions
from app.extensions.schemas.remote_mcp import RemoteMCPSource, RemoteMCPSummary

MAX_REPORT_BYTES = 240_000


def revision_error():
    return ChatRunError("extension_changed", "远程服务配置已变化，请刷新后重试。")


def summary(row):
    report = row.validation_report or {}
    return RemoteMCPSummary(
        id=row.id,
        name=row.name,
        endpoint=row.config["endpoint"],
        auth=row.config["auth"],
        credential_present=row.credential_present,
        enabled=row.enabled,
        validation_state=row.validation_state,
        validation_error=report.get("error"),
        tool_count=len(report.get("tools", [])),
        revision=row.revision,
    )


class RemoteMCPAdmission:
    def __init__(self, sessions, cipher):
        self.sessions = sessions
        self.cipher = cipher
        self.discovery_slots = asyncio.Semaphore(3)

    @staticmethod
    def owned(user_id):
        return (extensions.c.user_id == user_id, extensions.c.kind == "remote_mcp")

    @staticmethod
    def projection():
        return (
            extensions.c.id, extensions.c.name, extensions.c.config,
            extensions.c.enabled, extensions.c.validation_state, extensions.c.validation_report,
            extensions.c.revision, extensions.c.credential_ciphertext.is_not(None).label("credential_present"),
        )

    def edit(self, user_id, extension_id, revision):
        return update(extensions).where(
            *self.owned(user_id), extensions.c.id == extension_id, extensions.c.revision == revision,
        ).values(revision=extensions.c.revision + 1, updated_at=func.clock_timestamp())

    async def list(self, user_id):
        async with self.sessions() as db:
            rows = (await db.execute(select(*self.projection()).where(
                *self.owned(user_id),
            ).order_by(extensions.c.name))).all()
        return [summary(row) for row in rows]

    async def connect(self, user_id, params):
        source = RemoteMCPSource.model_construct(**params, credential=None)
        return await self.put(user_id, source, agent_connection=True)

    async def put(self, user_id, source, *, extension_id=None, agent_connection=False):
        try:
            remote = RemoteMCP(source.endpoint)
        except MCPUnavailable:
            raise ChatRunError("mcp_endpoint_invalid", "请输入无凭证、无查询参数的 HTTPS 服务地址。", 422) from None
        target = str(remote.endpoint)
        identity = extension_id if extension_id is not None else uuid4()
        key = source.credential.get_secret_value() if source.credential else None
        encrypted = self.cipher.seal(user_id, identity, target, key.encode()) if key else None
        config = {"endpoint": target, "auth": source.auth}
        config_document = json.dumps(config, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
        values = dict(
            name=source.name, config=config, enabled=False, content_sha256=None,
            validation_state="pending", validation_report=None, credential_ciphertext=encrypted,
        )
        # A replaced credential is no longer usable as soon as the new pending
        # configuration commits. Discovery cannot silently re-enable a record.
        try:
            async with self.sessions.begin() as db:
                if extension_id is None:
                    await db.scalar(select(User.id).where(User.id == user_id).with_for_update())
                    if agent_connection:
                        existing = (await db.execute(select(*self.projection()).where(
                            *self.owned(user_id), extensions.c.name == source.name,
                        ))).one_or_none()
                        if existing is not None:
                            if existing.config.get("endpoint") == target and existing.config.get("auth") == source.auth:
                                return summary(existing)
                            raise ChatRunError("mcp_name_exists", "同名远程服务已存在。")
                    count = await db.scalar(select(func.count()).select_from(extensions).where(*self.owned(user_id)))
                    if count >= 20:
                        raise ChatRunError("mcp_limit", "已达到 20 个远程服务的上限。")
                    command = insert(extensions).values(id=identity, user_id=user_id, kind="remote_mcp", **values)
                else:
                    command = self.edit(user_id, identity, source.revision).values(**values)
                revision = await db.scalar(command.returning(extensions.c.revision))
        except IntegrityError as exc:
            if getattr(exc.orig, "sqlstate", None) != "23505":
                raise
            raise ChatRunError("mcp_name_exists", "同名远程服务已存在。") from None
        if revision is None:
            raise revision_error()
        if source.auth == "oauth" or agent_connection and source.auth in {"api_key", "bearer"}:
            return RemoteMCPSummary(
                id=identity, name=source.name, endpoint=target, auth=source.auth, credential_present=False,
                enabled=False, validation_state="pending", validation_error=None, tool_count=0, revision=revision,
            )
        header = None if key is None else (
            ("X-API-Key", key) if source.auth == "api_key" else ("Authorization", f"Bearer {key}")
        )
        report = {"error": "远程服务认证或工具发现失败，请检查目标及授权后重试。"}
        state, digest = "rejected", None
        try:
            async with asyncio.timeout(30), self.discovery_slots:
                resolved = await remote.discover(auth_header=header)
                candidate = {"tools": resolved.tools, "definition_sha256": resolved.sha256}
                if len(json.dumps(candidate, ensure_ascii=False).encode()) <= MAX_REPORT_BYTES:
                    state, report = "passed", candidate
                    digest = hashlib.sha256(f"{config_document}\n{resolved.sha256}".encode()).hexdigest()
        except (TimeoutError, MCPUnavailable):
            pass
        async with self.sessions.begin() as db:
            row = (await db.execute(self.edit(user_id, identity, revision).values(
                validation_state=state, validation_report=report, content_sha256=digest,
            ).returning(*self.projection()))).one_or_none()
        if row is None:
            raise revision_error()
        return summary(row)

    async def switch(self, user_id, extension_id, request):
        command = self.edit(user_id, extension_id, request.revision).values(enabled=request.enabled)
        if request.enabled:
            command = command.where(
                extensions.c.validation_state == "passed",
                (extensions.c.config["auth"].astext == "none") | extensions.c.credential_ciphertext.is_not(None),
            )
        async with self.sessions.begin() as db:
            row = (await db.execute(command.returning(*self.projection()))).one_or_none()
        if row is None:
            raise revision_error()
        return summary(row)

    async def revoke(self, user_id, extension_id, revision):
        command = self.edit(user_id, extension_id, revision).values(
            enabled=False, validation_state="pending", content_sha256=None,
            validation_report=None, credential_ciphertext=None,
        )
        async with self.sessions.begin() as db:
            row = (await db.execute(command.returning(*self.projection()))).one_or_none()
        if row is None:
            raise revision_error()
        return summary(row)

    async def remove(self, user_id, extension_id, revision):
        async with self.sessions.begin() as db:
            removed = await db.scalar(delete(extensions).where(
                *self.owned(user_id), extensions.c.id == extension_id, extensions.c.revision == revision,
            ).returning(extensions.c.id))
        if removed is None:
            raise revision_error()
