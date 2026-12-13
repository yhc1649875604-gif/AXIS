"""Connection-local proof and authorization for the trusted desktop file bridge."""

import asyncio
import json
import os
import re
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import timedelta
from hashlib import sha256
from secrets import compare_digest, token_bytes, token_urlsafe
from time import monotonic
from uuid import UUID, uuid4

from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.orm import aliased

from app.conversation.models.message import Message
from app.conversation.repositories.conversation_repository import require_owner
from app.core.agent_run_state import AgentRunStatus, is_terminal
from app.core.exceptions import ChatRunError, ConversationNotFoundError
from app.harness.models.agent_run import AgentRun
from app.harness.models.run_execution import RunExecution
from app.harness.repositories.agent_run_repository import RunScope
from app.harness.services.run_execution_service import ExecutionRequest
from app.harness.services.harness_scheduling import HarnessScheduling
from app.workspace.clients.device_dispatch import DeviceDispatch, MAX_PACKET, read_packet, send_packet
from app.workspace.services.files import WorkspaceError
from app.workspace.runtime.project_tool import PROJECT_FILE, PROJECT_LOCATE, PROJECT_OPERATIONS, PROJECT_READS, ProjectArguments

from app.auth.services.access_tokens import authenticate_access_token
from app.workspace.repositories.client_devices import (
    authorized_device,
    bind_device,
    find_device,
    revoke_device,
)
from app.workspace.schemas.device_bridge import (
    DeviceHeartbeat,
    DeviceHello,
    DeviceSignature,
    decode_base64,
    encode_base64,
)
from app.workspace.schemas.device_proof import DeviceChallenge

HANDSHAKE_SECONDS = 10
HEARTBEAT_SECONDS = 40
BACKUP_RETENTION = timedelta(days=30)


def receipt_binding(row, query):
    """Only a digest goes into the local receipt; never send file contents during a check."""
    data = [str(row.execution_id), row.attempt, row.run_id, row.run_generation, query.model_dump(exclude_none=True)]
    return sha256(json.dumps(data, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


async def original_write(db, scope, row):
    # Harness AIMessage.id is the model execution UUID. Recover the *original*
    # operation from its durable tool calls, not from prose or a newly supplied path.
    models = await db.execute(select(RunExecution.execution_id, RunExecution.result['tool_calls']).where(
        RunExecution.run_id == row.run_id, RunExecution.kind == 'model', RunExecution.status == 'succeeded',
        RunExecution.created_at <= row.created_at,
    ).order_by(RunExecution.created_at.desc()))
    for message_id, calls in models:
        for call in calls or ():
            if not isinstance(call, dict) or call.get('name') != PROJECT_FILE or not call.get('id'):
                continue
            try:
                request = ExecutionRequest(scope, row.run_id, row.run_generation, 'tool', str(message_id), PROJECT_FILE, call['id'])
                if row.invocation_key != request.key() or row.execution_id != request.identity():
                    continue
                query = ProjectArguments.model_validate(call['args'])
            except (KeyError, TypeError, ValueError):
                # One old or incomplete model entry must not block the other receipts.
                continue
            return query if query.operation not in PROJECT_READS else None
    return None


class DeviceDenied(Exception):
    pass


@dataclass(frozen=True)
class DevicePeer:
    user_id: int
    device_id: UUID
    socket: object
    token: str = field(repr=False)
    proof: str = field(repr=False)


class DeviceBridge:
    def __init__(self, sessions):
        self.sessions = sessions
        self.peers: dict[tuple[int, UUID], DevicePeer] = {}
        self.handshakes = 0
        self.grants = {}
        self.bound_receipts = set()
        self.checks = {}
        self.pending = {}
        self.listener = None

    async def listen(self, preview):
        relay = DeviceDispatch(preview)
        relay.secure_directory(create=True)
        self.path = relay.path
        if self.path.exists():
            try:
                _, writer = await asyncio.open_unix_connection(self.path)
            except ConnectionRefusedError:
                self.path.unlink()
            else:
                writer.close()
                await writer.wait_closed()
                raise RuntimeError("已存在设备执行入口")
        self.listener = await asyncio.start_unix_server(self.relay, path=self.path, limit=MAX_PACKET)
        os.chmod(self.path, 0o600)

    async def close(self):
        if self.listener is not None:
            self.listener.close()
            await self.listener.wait_closed()
            self.path.unlink(missing_ok=True)

    async def relay(self, reader, writer):
        try:
            async with asyncio.timeout(20):
                request = await read_packet(reader)
                user = int(request["user"])
                if request.get("type") == "projects":
                    result = await self.available(user, request.get("device"))
                elif request.get('type') == 'reconcile':
                    result = await self.reconcile(user, UUID(request['device']), int(request['run']),
                                                  only=(UUID(request['execution']), int(request['attempt'])))
                else:
                    result = await self.dispatch(user, request)
                await send_packet(writer, {"data": result})
        except (DeviceDenied, ValueError, TypeError, KeyError):
            with suppress(OSError):
                await send_packet(writer, {"error": "device_denied"})
        except (WorkspaceError, ChatRunError) as exc:
            with suppress(OSError):
                await send_packet(writer, {"error": exc.code})
        except (OSError, TimeoutError):
            pass
        finally:
            writer.close()
            with suppress(OSError):
                await writer.wait_closed()

    async def origin(self, request, user):
        proof = request.headers.get('x-axis-device-proof')
        if not proof:
            return None
        token = request.headers.get('authorization', '').removeprefix('Bearer ')
        if len(proof) == 43 and proof.isascii():
            for peer in tuple(self.peers.values()):
                if peer.user_id == user and token == peer.token and compare_digest(proof, peer.proof):
                    try:
                        await self.require_peer(peer, token)
                    except DeviceDenied:
                        break
                    if self.peers.get((user, peer.device_id)) is peer:
                        return peer
        raise HTTPException(409, '桌面设备连接已变化，请重新连接。')

    async def available(self, user, device=None):
        grants = []
        for key, peer in tuple(self.peers.items()):
            if key[0] != user or device is not None and str(key[1]) != device:
                continue
            try:
                await self.require_peer(peer, peer.token)
            except DeviceDenied:
                continue
            grants.extend({"device": str(key[1]), "project": project_id, "name": name}
                          for project_id, name in self.grants.get(key, {}).items())
            if len(grants) >= 16:
                break
        return grants[:16]

    async def dispatch(self, user, request):
        key = user, UUID(request["device"])
        peer = self.peers.get(key)
        if peer is None:
            raise WorkspaceError("device_offline")
        discovering = request.get("type") == "locate"
        if not discovering and request["project"] not in self.grants.get(key, {}):
            raise WorkspaceError("authorization_changed")
        if key in self.pending:
            raise WorkspaceError("device_busy")
        run_id = int(request["run"])
        execution_id = UUID(request["execution"])
        operation = PROJECT_LOCATE if discovering else PROJECT_FILE
        if not discovering and request["operation"] not in PROJECT_OPERATIONS:
            raise DeviceDenied
        await self.require_peer(peer, peer.token)
        async with self.sessions() as db:
            root = aliased(AgentRun)
            live = select(AgentRun, RunExecution).join(RunExecution, RunExecution.run_id == AgentRun.id)
            live = (live
                .join(root, root.id == func.coalesce(AgentRun.parent_run_id, AgentRun.id))
                .join(Message, Message.id == root.user_message_id).where(
                Message.origin_device_id == key[1],
                AgentRun.id == run_id, AgentRun.user_id == user, AgentRun.generation == request["generation"],
                root.user_id == user, root.parent_run_id.is_(None), root.conversation_id == AgentRun.conversation_id,
                AgentRun.status == "running", AgentRun.protocol_version == 2,
                AgentRun.lease_expires_at > func.clock_timestamp(),
                RunExecution.execution_id == execution_id, RunExecution.operation == operation, RunExecution.status == "running",
                RunExecution.run_generation == AgentRun.generation,
            ))
            pair = (await db.execute(live)).one_or_none()
            if pair is None:
                raise DeviceDenied
            run, row = pair
            await HarnessScheduling.ensure_operation_allowed(db, run)
            if not discovering:
                query = ProjectArguments.model_validate({
                    **request['args'], 'project': request['project'], 'device': request['device'],
                    'operation': request['operation'], 'path': request['path'],
                })
            if run.parent_run_id is not None:
                if discovering:
                    raise DeviceDenied
                from app.tools.runtime.agent_tools import ToolExecutor
                from types import SimpleNamespace
                from app.tools.services.tool_registry import ToolDenied
                try:
                    ToolExecutor.check_delegated_tool(SimpleNamespace(delegated=run.subagent_spec), PROJECT_FILE, query)
                except ToolDenied:
                    raise DeviceDenied from None
        if discovering:
            return await self.locate(peer, request['target'])
        payload = {k: request[k] for k in ("project", "run", "execution", "operation", "path", "args")}
        if run.parent_run_id is not None:
            payload["run"] = str(run.parent_run_id)
        if query.operation in PROJECT_READS:
            return await self.send_file(key, peer, payload)
        if key not in self.bound_receipts:
            raise WorkspaceError('device_update_required')
        payload['args'] = {**payload['args'], 'binding': receipt_binding(row, query)}

        async def before_write():
            # TCC / pre-reading may have taken seconds. The old admission must not
            # bypass a cancel, changed grant, expired lease or different attempt.
            async with self.sessions() as db:
                current = await db.scalar(live.where(RunExecution.attempt == row.attempt))
                if current is None or query.project not in self.grants.get(key, {}):
                    return False
                await HarnessScheduling.ensure_operation_allowed(db, current)
                return self.peers.get(key) is peer

        return await self.send_file(key, peer, payload, before_write=before_write)

    async def locate(self, peer, target):
        try:
            await self.require_peer(peer, peer.token)
        except DeviceDenied as exc:
            raise WorkspaceError('device_denied') from exc
        return await self.send_file((peer.user_id, peer.device_id), peer, {'target': target}, kind='locate')

    async def send_file(self, key, peer, payload, *, kind='file', before_write=None):
        if self.peers.get(key) is not peer or key in self.pending:
            raise WorkspaceError("device_busy")
        future = asyncio.get_running_loop().create_future()
        nonce = str(uuid4())
        self.pending[key] = nonce, future, before_write
        try:
            await peer.socket.send_json({"type": kind, "nonce": nonce, **payload})
            result = await asyncio.wait_for(future, 7 if payload.get('operation') == 'status' else 16)
        except (TimeoutError, RuntimeError, OSError):
            raise WorkspaceError("result_unknown") from None
        finally:
            self.pending.pop(key, None)
        if "error" in result:
            raise WorkspaceError(result["error"])
        return result["data"]

    @staticmethod
    def _unsettled_files(user, device, run_id):
        root = aliased(AgentRun)
        return (select(RunExecution, root.conversation_id, root.generation)
                .join(AgentRun, AgentRun.id == RunExecution.run_id)
                .join(root, root.id == func.coalesce(AgentRun.parent_run_id, AgentRun.id))
                .join(Message, Message.id == root.user_message_id).where(
                    root.id == run_id, root.parent_run_id.is_(None), root.user_id == user,
                    root.protocol_version == 2, root.status.in_(('running', 'waiting', 'paused')),
                    root.lease_expires_at.is_(None) | (root.lease_expires_at <= func.clock_timestamp()),
                    Message.origin_device_id == device, Message.role == 'user',
                    AgentRun.user_id == user, AgentRun.conversation_id == root.conversation_id,
                    AgentRun.protocol_version == 2, AgentRun.generation == RunExecution.run_generation,
                    AgentRun.lease_expires_at.is_(None) | (AgentRun.lease_expires_at <= func.clock_timestamp()),
                    RunExecution.kind == 'tool', RunExecution.operation == PROJECT_FILE, RunExecution.status == 'unknown',
                ))

    async def reconcile(self, user, device, run_id, *, only=None):
        key = user, device
        peer = self.peers.get(key)
        if peer is None:
            raise WorkspaceError('device_offline')
        await self.require_peer(peer, peer.token)
        eligible = self._unsettled_files(user, device, run_id)
        if only:
            eligible = eligible.where(RunExecution.execution_id == only[0], RunExecution.attempt == only[1])
        async with self.sessions() as db:
            root = await db.scalar(select(AgentRun).join(Message, Message.id == AgentRun.user_message_id).where(
                AgentRun.id == run_id, AgentRun.parent_run_id.is_(None), AgentRun.user_id == user,
                AgentRun.protocol_version == 2, Message.origin_device_id == device))
            if root is None:
                raise DeviceDenied
            scope = RunScope(user, root.conversation_id)
            try:
                await require_owner(db, scope)
            except ConversationNotFoundError:
                raise DeviceDenied from None
            if key not in self.bound_receipts:
                return {'checked': 0, 'resolved': 0, 'reason': 'device_update_required'}
            if root.lease_expires_at and root.lease_expires_at > await db.scalar(select(func.clock_timestamp())):
                return {'checked': 0, 'resolved': 0, 'reason': 'execution_active'}
            candidates = (await db.execute(eligible.order_by(RunExecution.created_at))).all()
        checked = resolved = 0
        reason = None if candidates else 'no_eligible_receipt'
        for row, _, generation in candidates:
            identity = row.execution_id, row.attempt
            # A single bridge owns the device socket. Manual and automatic checks
            # share the same single-flight gate, without holding a DB lock over I/O.
            now = monotonic()
            self.checks = {k: v for k, v in self.checks.items() if v > now}
            if identity in self.checks or key in self.pending:
                reason = 'device_busy'
                continue
            self.checks[identity] = float('inf')
            try:
                checked += 1
                found = await self._check_receipt(scope, key, peer, run_id, row, generation, eligible)
                if found:
                    resolved += 1
                else:
                    reason = 'receipt_unavailable'
            except WorkspaceError as exc:
                reason = exc.code if exc.code in {'device_busy', 'result_unknown', 'storage_unavailable',
                                                   'content_conflict', 'authorization_changed'} else 'receipt_unavailable'
            finally:
                self.checks[identity] = monotonic() + 2
        return {'checked': checked, 'resolved': resolved, 'reason': reason}

    async def _check_receipt(self, scope, key, peer, run_id, row, generation, eligible):
        user, device = key
        async with self.sessions() as db:
            query = await original_write(db, scope, row)
        if query is None or query.device != str(device):
            return False
        if query.project not in self.grants.get(key, {}):
            raise WorkspaceError('authorization_changed')
        binding = receipt_binding(row, query)
        proof = await self.send_file(key, peer, {
            'project': query.project, 'path': query.path, 'run': str(run_id), 'execution': str(row.execution_id),
            'operation': 'status', 'args': {'binding': binding},
        })
        if proof.get('binding') != binding or proof.get('project') != query.project:
            return False
        digest = proof.get('sha256')
        not_started = proof.get('not_started') is True
        if not_started:
            if proof.get('confirmed') or digest is not None:
                return False
        elif (proof.get('confirmed') is not True or not isinstance(digest, str) or not re.fullmatch(r'[a-f0-9]{64}', digest)
              or (query.content is not None and digest != sha256(query.content.encode()).hexdigest())):
            return False
        await self.require_peer(peer, peer.token)
        async with self.sessions.begin() as db:
            try:
                await require_owner(db, scope, lock=True)
            except ConversationNotFoundError:
                raise DeviceDenied from None
            root = await db.get(AgentRun, run_id, with_for_update=True)
            if root is None or root.generation != generation or root.conversation_id != scope.conversation_id:
                return False
            actual = await db.scalar(eligible.where(
                RunExecution.execution_id == row.execution_id, RunExecution.attempt == row.attempt,
                RunExecution.run_id == row.run_id, RunExecution.run_generation == row.run_generation,
                RunExecution.invocation_key == row.invocation_key,
            ).with_for_update(of=(AgentRun, RunExecution)))
            if (actual is None or self.peers.get(key) is not peer or query.project not in self.grants.get(key, {})
                    or not await authorized_device(db, user, device)):
                return False
            actual.finished_at = await db.scalar(select(func.clock_timestamp()))
            if not_started:
                actual.status, actual.error_code = 'not_started', 'workspace_unavailable_before_write'
            else:
                actual.status, actual.error_code = 'succeeded', None
                actual.result = {'data': {'sha256': digest, 'reconciled': True},
                                 'desktop_record': {'device': str(device), 'backup': 'retained'}}
        return True

    async def terminal(self, user, run_id):
        async with self.sessions() as db:
            run = await db.scalar(select(AgentRun).where(
                AgentRun.id == run_id, AgentRun.user_id == user, AgentRun.protocol_version == 2,
                AgentRun.parent_run_id.is_(None),
            ))
            if run is None:
                raise DeviceDenied
            unfinished = {"terminal": False, "backups_expired": False}
            possible = ("completed", "failed", "cancelled", "timed_out")
            if run.lease_expires_at is not None or not is_terminal(AgentRunStatus(run.status)):
                return unfinished
            if await db.scalar(select(AgentRun.id).where(AgentRun.parent_run_id == run_id,
                (AgentRun.status.not_in(possible) | AgentRun.lease_expires_at.is_not(None))).limit(1)) is not None:
                return unfinished
            child_ids = select(AgentRun.id).where((AgentRun.id == run_id) | (AgentRun.parent_run_id == run_id))
            pending = await db.scalar(select(RunExecution.execution_id).where(
                RunExecution.run_id.in_(child_ids), RunExecution.status.in_(("waiting", "running", "unknown")),
            ).limit(1))
            if pending is not None or run.finished_at is None:
                return unfinished
            now = await db.scalar(select(func.clock_timestamp()))
            return {"terminal": True, "backups_expired": now - run.finished_at >= BACKUP_RETENTION}

    async def confirm_backup_release(self, user, device, run_id):
        if not (await self.terminal(user, run_id))["backups_expired"]:
            raise WorkspaceError("backup_release_unconfirmed")
        key = user, device
        peer = self.peers.get(key)
        if peer is None:
            raise WorkspaceError("device_offline")
        await self.require_peer(peer, peer.token)
        proof = await self.send_file(key, peer, {
            "project": "", "path": "", "run": str(run_id), "execution": str(uuid4()),
            "operation": "backup_release", "args": {},
        })
        if (proof.get("released") is not True or self.peers.get(key) is not peer
                or not isinstance(proof.get("executions"), list) or len(proof["executions"]) > 200):
            raise WorkspaceError("backup_release_unconfirmed")
        try:
            released = {UUID(item) for item in proof["executions"]}
        except (TypeError, ValueError, AttributeError):
            raise WorkspaceError("backup_release_unconfirmed") from None
        await self.require_peer(peer, peer.token)
        async with self.sessions.begin() as db:
            run = await db.scalar(select(AgentRun).where(
                AgentRun.id == run_id, AgentRun.user_id == user,
            ).with_for_update())
            if run is None:
                return
            rows = await db.scalars(select(RunExecution).where(
                RunExecution.run_id.in_(select(AgentRun.id).where(
                    AgentRun.user_id == user, (AgentRun.id == run_id) | (AgentRun.parent_run_id == run_id),
                )), RunExecution.operation == PROJECT_FILE, RunExecution.status == "succeeded",
            ).with_for_update())
            for row in rows:
                record = row.result.get("desktop_record")
                if (record == {"device": str(device), "backup": "retained"}
                        or record is None and row.execution_id in released):
                    row.result = {**row.result, "desktop_record": {"device": str(device), "backup": "released"}}

    async def identify(self, socket):
        async with asyncio.timeout(HANDSHAKE_SECONDS):
            hello = DeviceHello.model_validate_json(await self.read(socket, 9_216))
            key = decode_base64(hello.public_key, 32)
            user_id = await self.user_id(hello.access_token)
            async with self.sessions() as db:
                device = await find_device(db, user_id, key)
            if (device is None and not hello.enroll) or (device is not None and device.revoked_at is not None):
                raise DeviceDenied
            device_id = device.id if device is not None else uuid4()
            challenge = DeviceChallenge(user_id, device_id, token_bytes(32), monotonic() + HANDSHAKE_SECONDS)
            await socket.send_json({"type": "challenge", "device_id": str(device_id), "nonce": encode_base64(challenge.nonce)})
            packet = DeviceSignature.model_validate_json(await self.read(socket, 256))
            signature = decode_base64(packet.signature, 64)
            if not challenge.verify(user_id=user_id, public_key=key, signature=signature):
                raise DeviceDenied
            async with self.sessions.begin() as db:
                if device is None:
                    row = await bind_device(db, user_id, device_id, key, hello.display_name)
                    if row is None or row.id != device_id:
                        raise DeviceDenied
                if not await authorized_device(db, user_id, device_id):
                    raise DeviceDenied
            return DevicePeer(user_id, device_id, socket, hello.access_token, token_urlsafe(32))

    async def serve(self, socket):
        if self.handshakes >= 16:
            raise DeviceDenied
        self.handshakes += 1
        try:
            peer = await self.identify(socket)
        finally:
            self.handshakes -= 1
        key = peer.user_id, peer.device_id
        if key in self.peers or len(self.peers) >= 64:
            raise DeviceDenied
        self.peers[key] = peer
        try:
            await socket.send_json({"type": "ready", "device_id": str(peer.device_id), "user_id": str(peer.user_id), "proof": peer.proof})
            while True:
                async with asyncio.timeout(HEARTBEAT_SECONDS):
                    message = json.loads(await self.read(socket, MAX_PACKET))
                await self.require_peer(peer, peer.token)
                if not isinstance(message, dict):
                    raise DeviceDenied
                if message.get("type") == "heartbeat":
                    DeviceHeartbeat.model_validate(message)
                    await socket.send_json({"type": "alive"})
                elif message.get("type") == "projects":
                    projects = message["data"]
                    if not isinstance(projects, list) or len(projects) > 16:
                        raise DeviceDenied
                    self.grants[key] = {str(UUID(project["id"])): project["name"][:100] for project in projects}
                    if message.get('bound_receipts') is True:
                        self.bound_receipts.add(key)
                elif message.get('type') == 'write_ready':
                    current = self.pending.get(key)
                    if current and current[0] == message.get('nonce') and current[2] and not current[1].done():
                        allowed = False
                        with suppress(ChatRunError, ConversationNotFoundError, TimeoutError):
                            async with asyncio.timeout(2):
                                allowed = await current[2]()
                        if self.pending.get(key) is current and not current[1].done():
                            self.pending[key] = current[0], current[1], None
                            await socket.send_json({'type': 'write_checked', 'nonce': current[0], 'allowed': allowed})
                elif message.get("type") == "file_result":
                    current = self.pending.get(key)
                    if current and current[0] == message.get("nonce") and not current[1].done():
                        error = message.get("error")
                        if error is not None:
                            if not isinstance(error, str) or not error.isascii() or not error.replace("_", "").isalnum() or len(error) > 40:
                                raise DeviceDenied
                            current[1].set_result({"error": error})
                        elif not isinstance(message.get("data"), dict):
                            raise DeviceDenied
                        else:
                            current[1].set_result({"data": message["data"]})
                else:
                    raise DeviceDenied
        finally:
            self.peers.pop(key, None)
            self.grants.pop(key, None)
            self.bound_receipts.discard(key)
            pending = self.pending.get(key)
            if pending and not pending[1].done():
                pending[1].set_result({"error": "result_unknown"})

    async def require_peer(self, peer, token):
        if await self.user_id(token) != peer.user_id:
            raise DeviceDenied
        async with self.sessions() as db:
            if not await authorized_device(db, peer.user_id, peer.device_id):
                raise DeviceDenied

    async def user_id(self, token):
        try:
            async with self.sessions() as db:
                return (await authenticate_access_token(token, db)).id
        except HTTPException:
            raise DeviceDenied from None

    async def revoke(self, user_id, device_id):
        async with self.sessions.begin() as db:
            return await revoke_device(db, user_id, device_id)

    @staticmethod
    async def read(socket, limit):
        message = await socket.receive_text()
        if len(message.encode("utf-8")) > limit:
            raise DeviceDenied
        return message
