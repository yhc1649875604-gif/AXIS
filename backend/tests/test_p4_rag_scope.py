from datetime import timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from pydantic import ValidationError
from sqlalchemy import update
from sqlalchemy.schema import CreateTable

from test_agent_runs_migration import chat_request, ledger_sessions, pg16, run_sessions
from app.core.agent_run_state import RunProtocol
from app.core.exceptions import ChatRunError
from app.harness.models.agent_run import AgentRun
from app.harness.repositories.agent_run_repository import RunScope
from app.harness.services.agent_run_service import AgentRunService
from app.harness.services.harness_scheduling import HarnessScheduling
from app.harness.schemas.chat_request import AgentChatRequest
from app.harness.services.chat_request_fingerprint import build_chat_request_fingerprint, with_default_rag_scope
from app.rag.models.knowledge_base import KnowledgeBase
from app.rag.runtime.rag_tools import ListArguments, rag_tools


def test_public_chat_contract_rejects_legacy_scope_selection():
    payload = chat_request("查制度").model_dump(mode="json")
    payload["rag_scope"] = {"mode": "off", "knowledge_base_ids": []}
    with pytest.raises(ValidationError, match="客户端版本过旧"):
        AgentChatRequest.model_validate(payload)


def test_new_chat_scope_is_server_assigned_auto():
    request = chat_request("查制度")
    assert "rag_scope" not in AgentChatRequest.model_json_schema()["properties"]
    scoped = with_default_rag_scope(request)
    assert scoped.rag_scope.model_dump(mode="json") == {"mode": "auto", "knowledge_base_ids": []}
    assert build_chat_request_fingerprint(scoped, model_id="qwen")

@pytest.mark.asyncio
async def test_new_runs_always_use_auto_scope_for_all_active_owned_libraries(ledger_sessions):
    sessions, refs = ledger_sessions
    scope = RunScope(refs["user_id"], refs["conversation_id"])
    service = AgentRunService(sessions)
    scheduling = HarnessScheduling(service, validate=lambda *_: None)
    listing, _ = rag_tools(sessions, None)
    active_ids = [uuid4(), uuid4()]
    disabled_id = uuid4()
    try:
        async with sessions.begin() as db:
            await db.execute(CreateTable(KnowledgeBase.__table__))
            db.add_all([
                KnowledgeBase(id=key, owner_user_id=scope.user_id, name=name, description="资料说明", status=status)
                for key, name, status in [
                    (active_ids[0], "启用库一", "active"),
                    (active_ids[1], "启用库二", "active"),
                    (disabled_id, "停用库", "disabled"),
                ]
            ])
        request = chat_request("公司制度是什么？")
        accepted = await scheduling.submit(scope, request, kind="start")
        claimed = await service.claim(scope, accepted.run_id, timedelta(seconds=60), protocol=RunProtocol.HARNESS)
        execution = SimpleNamespace(run_id=claimed.id, run_generation=claimed.generation)
        async with sessions.begin() as db:
            row = await db.get(AgentRun, claimed.id)
            assert row.rag_scope == {"mode": "auto", "knowledge_base_ids": []}
            assert row.fingerprint_version == 2
        result = await listing.execute(scope, ListArguments(), execution=execution, result_budget=4000)
        assert {item.knowledge_base_id for item in result.libraries} == {str(key) for key in active_ids}
        assert all(item.description == "资料说明" for item in result.libraries)
        assert (await scheduling.submit(scope, request, kind="start")).run_id == accepted.run_id
        await service.complete(
            scope, claimed.id, claimed.generation, [{"type": "text", "text": "结束"}],
            protocol=RunProtocol.HARNESS, result_completeness="complete",
        )
    finally:
        await sessions.kw["bind"].dispose()


@pytest.mark.asyncio
async def test_legacy_scope_replay_is_rejected_without_database_access():
    from types import SimpleNamespace
    from app.harness.services.agent_run_service import AgentRunService

    run = SimpleNamespace(rag_scope={"mode": "off", "knowledge_base_ids": []})
    with pytest.raises(ChatRunError) as error:
        await AgentRunService(None)._replay(None, run, chat_request("继续旧任务"))
    assert error.value.code == "legacy_rag_scope_not_resumable"
