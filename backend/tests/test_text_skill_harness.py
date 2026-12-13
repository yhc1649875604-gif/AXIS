"""User text skill admission, isolation and revocation on PostgreSQL."""

import json

import pytest
from langchain_core.messages import AIMessage, ToolMessage
from test_agent_runs_migration import event_sessions, ledger_sessions, pg16, run_sessions
from test_harness_controls import control_case, start
from test_workspace_harness import migrate_fixture

from app.core.exceptions import ChatRunError
from app.extensions.runtime.skill_tool import load_skill_tool, read_skill_resource_tool
from app.extensions.schemas.text_skill import SkillBundle, SkillReplacement, SkillSource, SkillSwitch
from app.extensions.services.text_skills import TextSkills
from app.harness.repositories.harness_checkpointer import open_harness_checkpointer
from app.harness.runtime import harness_graph
from app.tools.runtime.agent_tools import ToolExecutor
from app.tools.services.tool_registry import ToolRegistry


@pytest.mark.asyncio
async def test_skill_load_is_pinned_and_revocation_blocks_next_dispatch(pg16, control_case, monkeypatch):
    requests, scope, conninfo, _, make_worker, _ = control_case
    sessions = requests.sessions
    migrate_fixture(pg16, sessions)
    skills = TextSkills(sessions)
    marker = "实际指导仅在有效运行的模型输入中出现"
    source = SkillSource(directory="example", document=f"---\nname: example\ndescription: 校验示例\n---\n{marker}\n")
    rejected = await skills.put(scope.user_id, SkillSource(directory="invalid", document="plain text"))
    assert rejected.validation_state == "rejected"
    with pytest.raises(ChatRunError):
        await skills.switch(scope.user_id, rejected.id, SkillSwitch(revision=rejected.revision, enabled=True))
    created = await skills.put(scope.user_id, source)
    assert created.validation_state == "passed" and not created.enabled
    assert await skills.put(scope.user_id, source) == created
    activated = await skills.switch(scope.user_id, created.id, SkillSwitch(revision=created.revision, enabled=True))
    assert await skills.list(scope.user_id + 1) == []
    with pytest.raises(ChatRunError):
        await skills.reference(scope.user_id + 1, activated.id)

    run = await start(requests, scope)
    model_inputs = []

    async def model(*args, **kwargs):
        model_inputs.append(args[6])
        if len(model_inputs) == 1:
            assert marker not in args[6][0].content
            return AIMessage(id="load-skill", content="", tool_calls=[
                {"id": "skill", "name": "load_skill", "args": {"skill_id": str(activated.id)}},
            ])
        assert marker in args[6][0].content
        await skills.switch(scope.user_id, activated.id, SkillSwitch(revision=activated.revision, enabled=False))
        return AIMessage(id="tool-after-revocation", content="", tool_calls=[
            {"id": "after-revoke", "name": "get_conversation_status", "args": {"conversation_id": scope.conversation_id}},
        ])

    monkeypatch.setattr(harness_graph, "invoke_harness_model", model)
    tools = ToolExecutor(ToolRegistry([load_skill_tool(skills)]), sessions)
    async with open_harness_checkpointer(conninfo) as saver:
        worker = make_worker(saver, tools, skills=skills)
        await worker.execute(scope, run, False)
        snapshot = await worker.graph.graph.aget_state({"configurable": {"thread_id": str(run.id)}})
        messages = [m for m in snapshot.values["messages"] if isinstance(m, ToolMessage)]
        assert len(model_inputs) == 2
        assert messages[0].additional_kwargs["skill_ref"]["revision"] == activated.revision
        assert marker not in messages[0].content
        assert "skill_changed" in messages[1].content
        assert snapshot.values["outcome"]["error_code"] == "skill_changed"
    with pytest.raises(ChatRunError):
        await skills.guidance(scope.user_id, {activated.id: (activated.revision, activated.content_sha256)})
    current = next(row for row in await skills.list(scope.user_id) if row.id == activated.id)
    replaced = await skills.put(scope.user_id, SkillReplacement(
        **source.model_dump(), revision=current.revision,
    ), skill_id=current.id)
    assert replaced.revision > current.revision and not replaced.enabled
    await skills.remove(scope.user_id, replaced.id, replaced.revision)
    assert await skills.list(scope.user_id) == [rejected]


@pytest.mark.asyncio
async def test_direct_skill_resource_revocation_blocks_recovered_context(pg16, control_case, monkeypatch, tmp_path):
    requests, scope, conninfo, _, make_worker, _ = control_case
    sessions = requests.sessions
    migrate_fixture(pg16, sessions)
    storage = tmp_path / "skills"
    storage.mkdir(mode=0o700)
    skills = TextSkills(sessions, storage)
    main = "---\nname: example\ndescription: 校验示例\n---\n技能指导正文\n"
    marker = "只能在已授权版本读取的参考资料"
    row = await skills.put(scope.user_id, SkillBundle(directory="example", files={
        "SKILL.md": main, "references/context.md": marker,
    }))
    activated = await skills.switch(scope.user_id, row.id, SkillSwitch(revision=row.revision, enabled=True))
    run = await start(requests, scope)
    inputs = []

    async def model(*args, **kwargs):
        inputs.append(args[6])
        if len(inputs) == 1:
            return AIMessage(id="direct-resource", content="", tool_calls=[{
                "id": "resource", "name": "read_skill_resource", "args": {
                    "skill_id": str(row.id), "revision": activated.revision,
                    "content_sha256": row.content_sha256, "path": "references/context.md",
                },
            }])
        assert "技能指导正文" not in args[6][0].content
        assert any(isinstance(message, ToolMessage) and marker in message.content for message in args[6])
        await skills.switch(scope.user_id, row.id, SkillSwitch(revision=activated.revision, enabled=False))
        return AIMessage(id="tool-after-revocation", content="", tool_calls=[{
            "id": "after-revoke", "name": "get_conversation_status", "args": {"conversation_id": scope.conversation_id},
        }])

    monkeypatch.setattr(harness_graph, "invoke_harness_model", model)
    tools = ToolExecutor(ToolRegistry([read_skill_resource_tool(skills)]), sessions)
    async with open_harness_checkpointer(conninfo) as saver:
        worker = make_worker(saver, tools, skills=skills)
        await worker.execute(scope, run, False)
        snapshot = await worker.graph.graph.aget_state({"configurable": {"thread_id": str(run.id)}})
        messages = [message for message in snapshot.values["messages"] if isinstance(message, ToolMessage)]
        assert len(inputs) == 2
        assert messages[0].additional_kwargs["skill_resource_ref"]["revision"] == activated.revision
        assert json.loads(messages[1].content)["error"] == "skill_changed"
        assert snapshot.values["outcome"]["error_code"] == "skill_changed"
