"""Exercise approval identity and extension revocation against the P3 catalog."""

import json
from secrets import token_bytes

import pytest
from sqlalchemy import select
from test_agent_runs_migration import event_sessions, ledger_sessions, pg16, run_sessions
from test_harness_approvals import answer
from test_harness_controls import control_case, start
from app.harness.services.harness_approvals import HarnessApprovals
from test_workspace_harness import migrate_fixture

pytest.importorskip("mcp")

from app.extensions.clients.remote_mcp import MCPDefinitionChanged, MCPSnapshot
from app.extensions.repositories.user_extensions import user_extensions
from app.extensions.runtime.mcp_tool import RemoteMCPTools
from app.extensions.schemas.remote_mcp import RemoteMCPReplacement, RemoteMCPSource, RemoteMCPSwitch
from app.extensions.services.credentials import CredentialCipher
from app.extensions.services.remote_mcp import RemoteMCPAdmission
from app.harness.services.run_execution_service import ExecutionRequest, RunExecutionService
from app.tools.runtime.agent_tools import ToolExecutor
from app.tools.services.tool_registry import REMOTE_MCP, REMOTE_MCP_PERMISSION, ToolAccess, ToolRegistry


@pytest.mark.asyncio
async def test_remote_grant_and_operation_approval_are_independent(pg16, control_case, monkeypatch):
    scheduling, scope, *_ = control_case
    migrate_fixture(pg16, scheduling.sessions)
    service = HarnessApprovals(scheduling)
    scheduling.approvals = service
    run = await start(scheduling, scope)
    cipher = CredentialCipher("test", {"test": token_bytes(32)})
    manager = RemoteMCPAdmission(service.sessions, cipher)
    remote = RemoteMCPTools(service.sessions, cipher)
    executor = ToolExecutor(ToolRegistry([remote.tool()]), service.sessions, approvals=service, remote_mcp=remote)
    ledger = RunExecutionService(service.sessions, events=service.events)
    access = ToolAccess(scope, frozenset({REMOTE_MCP_PERMISSION}), "")
    credential = "synthetic-only-auth-material"
    definition = {"name": "echo", "inputSchema": {"type": "object", "properties": {"value": {"type": "string"}},
                                                 "required": ["value"], "additionalProperties": False}}
    snapshot = MCPSnapshot((definition,), "a" * 64)
    dispatched = []
    changed = False

    async def discover(_self, *, auth_header):
        assert auth_header == ("Authorization", f"Bearer {credential}")
        return snapshot

    async def call(_self, checked, name, arguments, *, auth_header, dispatch_guard):
        assert checked == snapshot and auth_header == ("Authorization", f"Bearer {credential}")
        if changed:
            raise MCPDefinitionChanged
        async with dispatch_guard():
            dispatched.append((name, arguments))
        return {"content": [{"type": "text", "text": arguments["value"]}]}

    monkeypatch.setattr("app.extensions.clients.remote_mcp.RemoteMCP.discover", discover)
    monkeypatch.setattr("app.extensions.clients.remote_mcp.RemoteMCP.call", call)
    source = dict(name="synthetic service", endpoint="https://fixture.example/mcp", auth="bearer", credential=credential)
    installed = await manager.put(scope.user_id, RemoteMCPSource(**source))
    assert installed.validation_state == "passed" and not installed.enabled
    args = dict(service_id=str(installed.id), name="echo", arguments={"value": "approved payload"})
    enabled = await manager.switch(scope.user_id, installed.id, RemoteMCPSwitch(revision=installed.revision, enabled=True))
    async with service.sessions() as db:
        row = (await db.execute(select(user_extensions).where(user_extensions.c.id == installed.id))).one()
        assert credential not in json.dumps(row.config) + json.dumps(row.validation_report)
        assert credential.encode() not in row.credential_ciphertext
    assert credential not in enabled.model_dump_json()

    async def approve(anchor):
        payload = await executor.approval_payload(access, REMOTE_MCP, args)
        assert credential not in json.dumps(payload)
        request = ExecutionRequest(scope, run.id, run.generation, "tool", "model-fixture", REMOTE_MCP, anchor)
        row = await service.request(scope, run.id, run.generation, kind="operation", anchor=["model-fixture", anchor],
                                    payload=payload, target=request.identity())
        await service.respond(scope, run.id, row.id, answer(row, "approve"))

    async def run_call(anchor):
        return await executor.run_harness(ledger, access, run_id=run.id, generation=run.generation,
                                         message_id="model-fixture", call_id=anchor, name=REMOTE_MCP, arguments=args)

    assert await run_call("unapproved") == {"error": "approval_required"}
    assert not dispatched
    await approve("approved")
    assert (await run_call("approved"))["data"]["content"][0]["text"] == "approved payload"
    assert "data" in await run_call("approved") and len(dispatched) == 1
    await approve("before-replacement")
    replaced = await manager.put(scope.user_id, RemoteMCPReplacement(**source, revision=enabled.revision), extension_id=installed.id)
    await manager.switch(scope.user_id, installed.id, RemoteMCPSwitch(revision=replaced.revision, enabled=True))
    assert await run_call("before-replacement") == {"error": "approval_required"}
    assert await run_call("approved") == {"error": "mcp_changed"}
    await approve("before-definition-change")
    changed = True
    assert await run_call("before-definition-change") == {"error": "mcp_changed"}
    [disabled] = await manager.list(scope.user_id)
    assert not disabled.enabled and disabled.validation_state == "pending"
    assert len(dispatched) == 1
