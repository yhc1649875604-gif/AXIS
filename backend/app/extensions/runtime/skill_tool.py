from hashlib import sha256
"""Store a verified Load Skill reference in the normal tool execution ledger."""

from uuid import UUID

from app.core.response_page import fit_page

from langchain_core.tools import StructuredTool
from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.core.exceptions import ChatRunError
from app.tools.services.tool_registry import ToolDefinition, ToolPolicy, require_executor

READ_SKILL_RESOURCE = "read_skill_resource"
SKILL_READ = "skill:read"
LOAD_SKILL = "load_skill"


class LoadSkill(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    skill_id: str | None = Field(default=None, pattern=r"^[a-f0-9-]{36}$")
    keyword: str | None = Field(default=None, max_length=100)
    offset: int = Field(default=0, ge=0, le=10000)

    @model_validator(mode="after")
    def validate_mode(self):
        if self.skill_id is not None and (self.keyword is not None or self.offset):
            raise ValueError("按编号加载不可同时筛选目录")
        return self


class SkillReference(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    skill_id: str = Field(pattern=r"^[a-f0-9-]{36}$")
    revision: int
    content_sha256: str


class LoadedSkill(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    skill_ref: SkillReference | None = Field(default=None, exclude_if=lambda value: value is None)
    skills: list[dict[str, str]] | None = Field(default=None, exclude_if=lambda value: value is None)
    next_offset: int | None = Field(default=None, exclude_if=lambda value: value is None)


def load_skill_tool(service):
    async def execute(scope, args):
        if args.skill_id is None:
            keyword = (args.keyword or "").casefold()
            catalog = [item for item in await service.list(scope.user_id)
                       if item.enabled and item.description and keyword in (item.name + " " + item.description).casefold()]
            items = []
            for item in catalog[args.offset:args.offset + 20]:
                record = {"id": str(item.id), "name": item.name}
                candidate = LoadedSkill(skills=[*items, record], next_offset=args.offset + len(items) + 1)
                if len(candidate.model_dump_json().encode()) > 1024:
                    break
                items.append(record)
            end = args.offset + len(items)
            return LoadedSkill(skills=items, next_offset=end if end < len(catalog) else None)
        try:
            skill_id = UUID(args.skill_id)
        except ValueError:
            raise ChatRunError("skill_unavailable", "技能标识无效。") from None
        return {"skill_ref": await service.reference(scope.user_id, skill_id)}

    return ToolDefinition(
        StructuredTool.from_function(
            coroutine=require_executor, name=LOAD_SKILL, args_schema=LoadSkill,
            description="使用技能 UUID 加载指导。无 UUID 时检索当前可用目录，支持 keyword 和 offset 续页。",
        ),
        LoadedSkill,
        ToolPolicy(permission=SKILL_READ, scene="skill_guidance", timeout_seconds=5.0, harness_read_only=True),
        execute,
    )


class SkillResource(SkillReference):
    path: str | None = Field(default=None, min_length=1, max_length=360)
    offset: int = Field(default=0, ge=0, le=524288)
    stage_asset: bool = False


class SkillResourcePage(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    skill_resource_ref: SkillReference
    files: list[str] | None = None
    text: str | None = None
    next_offset: int | None = None
    asset_sha256: str | None = Field(default=None, exclude_if=lambda value: value is None)
    asset_path: str | None = Field(default=None, exclude_if=lambda value: value is None)
    asset_bytes: int | None = Field(default=None, exclude_if=lambda value: value is None)


async def stage_skill_input(workspace, scope, execution, path, content):
    from app.workspace.services.files import WorkspaceError

    try:
        observed = await workspace.request(scope, execution.run_id, execution.run_generation,
                                           'stage_input', path=path, content=content)
    except WorkspaceError as exc:
        if exc.code != 'file_exists':
            raise
        page = await workspace.request(scope, execution.run_id, execution.run_generation,
                                       'read', path=path, metadata_only=True)
        observed = page['sha256']
    if observed != sha256(content).hexdigest():
        raise ChatRunError("skill_changed", "当前技能资源与已校验内容不一致。")
    return f'/workspace/{path}'


def read_skill_resource_tool(service, workspace=None):
    async def execute(scope, args, *, execution=None, result_budget=4000):
        try:
            skill_id = UUID(args.skill_id)
        except ValueError:
            raise ChatRunError("skill_unavailable", "技能标识无效。") from None
        content = await service.resource(scope.user_id, skill_id, args.revision, args.content_sha256, args.path)
        reference = {"skill_id": args.skill_id, "revision": args.revision, "content_sha256": args.content_sha256}
        budget = min(8192, result_budget - 16)
        if args.path is None:
            end = min(len(content), args.offset + 20)
            while end > args.offset:
                result = SkillResourcePage(skill_resource_ref=reference, files=content[args.offset:end],
                                           next_offset=end if end < len(content) else None)
                if len(result.model_dump_json().encode()) <= budget:
                    return result
                end -= 1
            if args.offset == len(content):
                return SkillResourcePage(skill_resource_ref=reference, files=[])
            raise ChatRunError("skill_resource_page_unavailable", "技能资源位置无效或结果预算不足", 422)
        if isinstance(content, bytes):
            digest = sha256(content).hexdigest()
            asset = {"skill_resource_ref": reference, "asset_sha256": digest, "asset_bytes": len(content)}
            if args.stage_asset:
                if workspace is None or execution is None:
                    raise ChatRunError("skill_resource_unavailable", "当前 Run 没有可用的 Workspace。")
                path = f'inputs/skill-{args.content_sha256}/{args.path}'
                asset["asset_path"] = await stage_skill_input(workspace, scope, execution, path, content)
            return asset
        try:
            return fit_page(content, args.offset, min(budget, 6144), lambda text, next_offset:
                            SkillResourcePage(skill_resource_ref=reference, text=text, next_offset=next_offset))
        except ValueError as exc:
            raise ChatRunError("skill_resource_page_unavailable", "技能资源位置无效或结果预算不足", 422) from exc

    return ToolDefinition(
        StructuredTool.from_function(
            coroutine=require_executor, name=READ_SKILL_RESOURCE, args_schema=SkillResource,
            description="使用 load_skill 返回的技能标识、修订和摘要，列出资源、分页读取文本、查验二进制资源摘要；stage_asset 可将资源导入当前 Run 的只读输入。",
        ),
        SkillResourcePage,
        ToolPolicy(permission=SKILL_READ, scene="skill_guidance", timeout_seconds=5.0, harness_read_only=True,
                   max_input_bytes=2048, max_output_bytes=8192),
        execute,
    )
