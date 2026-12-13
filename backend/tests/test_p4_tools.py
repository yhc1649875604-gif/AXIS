from dataclasses import replace
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.harness.repositories.agent_run_repository import RunScope
from app.tools.runtime.agent_tools import (
    conversation_tool,
    tool_input,
    tool_output,
)
from app.skills.services.skill_registry import SkillRegistry
from app.tools.services.tool_registry import READ_CONVERSATION, ToolAccess, ToolDenied, ToolPolicy, ToolRegistry




ACCESS = ToolAccess(RunScope(1, 2), frozenset({READ_CONVERSATION}), "conversation_status")
SCENE_TOOL = "get_conversation_status"


def test_registry_rejects_malformed_and_duplicate_contracts():
    entry = conversation_tool(None)
    for key in ("permission", "scene"):
        with pytest.raises(ValidationError):
            ToolPolicy.model_validate(entry.policy.model_dump(exclude={key}))
    with pytest.raises(ValueError):
        ToolRegistry([entry, entry])
    with pytest.raises(ValueError):
        ToolRegistry(
            [replace(entry, tool=entry.tool.model_copy(update={"args_schema": {}}))]
        )


def test_registry_filters_permissions_and_scene():
    entry = conversation_tool(None)
    registry = ToolRegistry([entry])
    assert [tool.name for tool in registry.discover(ACCESS)] == [SCENE_TOOL]
    denied = replace(ACCESS, permissions=frozenset())
    assert not registry.discover(denied)
    with pytest.raises(ToolDenied):
        registry.require(SCENE_TOOL, denied)
    assert registry.require(SCENE_TOOL, ACCESS) == entry
    assert not registry.discover(replace(ACCESS, scene="other"))


def test_harness_discovery_requires_service_permission_and_trusted_read_only_policy():
    entry = conversation_tool(None)
    registry = ToolRegistry([entry])
    neutral = replace(ACCESS, scene="other")
    assert not registry.discover(neutral)
    assert registry.require(SCENE_TOOL, neutral, harness=True) == entry
    assert [tool.name for tool in registry.discover(neutral, harness=True)] == [
        SCENE_TOOL
    ]
    with pytest.raises(ToolDenied):
        registry.require(
            SCENE_TOOL, replace(neutral, permissions=frozenset()), harness=True
        )
    unverified = replace(
        entry, policy=entry.policy.model_copy(update={"harness_read_only": False})
    )
    assert not ToolRegistry([unverified]).discover(ACCESS, harness=True)








def test_bundled_skill_applies_to_its_tool_and_rejects_link(tmp_path):
    import shutil

    target = tmp_path / "skills"
    shutil.copytree(Path("app/skills"), target)
    skills = SkillRegistry(target)
    tools = ToolRegistry([conversation_tool(None)])
    assert "注明来源" in skills.load_for(ACCESS, tools, 1)
    assert not skills.load_for(replace(ACCESS, permissions=frozenset()), tools, 1)
    body = target / "conversation-status" / "SKILL.md"
    external = tmp_path / "outside.md"
    external.write_text("private")
    body.unlink()
    body.symlink_to(external)
    assert not skills.load_for(ACCESS, tools, 1)




def test_registry_extensible_scope_and_unsafe_contracts():
    from pydantic import Field

    from app.tools.runtime.agent_tools import ConversationLookup, ToolSchema

    entry = conversation_tool(None)
    policy = ToolPolicy.model_validate(
        {
            **entry.policy.model_dump(),
            "permission": "asset:read",
            "scene": "asset_status",
        }
    )
    registry = ToolRegistry([replace(entry, policy=policy)])
    assert not registry.discover(ACCESS)
    assert registry.discover(
        replace(ACCESS, permissions=frozenset({"asset:read"}), scene="asset_status")
    )

    class Aliased(ConversationLookup):
        unnamed: int = Field(validation_alias="user_id")

    class ReservedResult(ToolSchema):
        error: str

    with pytest.raises(ValueError):
        ToolRegistry(
            [
                replace(
                    entry, tool=entry.tool.model_copy(update={"args_schema": Aliased})
                )
            ]
        )
    with pytest.raises(ValueError):
        ToolRegistry([replace(entry, result_schema=ReservedResult)])

    async def direct():
        return "unsafe"

    with pytest.raises(ValueError):
        ToolRegistry(
            [replace(entry, tool=entry.tool.model_copy(update={"coroutine": direct}))]
        )










@pytest.mark.parametrize("args", [{"conversation_id": 2, "user_id": 1}, {"conversation_id": "2"}])
def test_harness_tool_input_rejects_invalid_arguments(args):
    with pytest.raises(ValueError):
        tool_input(conversation_tool(None), args)


@pytest.mark.parametrize("result", [None, {"conversation_id": 2, "model_id": "qwen", "secret": "raw"}])
def test_harness_tool_output_rejects_unsafe_values(result):
    with pytest.raises(ValueError):
        tool_output(conversation_tool(None), result)


def test_constructed_tool_output_is_revalidated():
    from app.tools.runtime.agent_tools import ConversationStatus

    with pytest.raises(ValueError):
        tool_output(conversation_tool(None), ConversationStatus.model_construct(
            conversation_id=2, model_id="FORBIDDEN_RESULT"))
