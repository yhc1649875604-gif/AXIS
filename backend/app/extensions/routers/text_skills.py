from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Response

from app.auth.dependencies.current_user import get_current_user
from app.auth.models.user import User
from app.core.exceptions import ChatRunError
from app.extensions.routers.source_body import read_source
from app.extensions.schemas.text_skill import (
    SkillBundle, SkillBundleReplacement, SkillReplacement, SkillSource, SkillSummary, SkillSwitch,
)
from app.extensions.services.text_skills import TextSkills

router = APIRouter(prefix="/api/extensions/skills", tags=["Skills"])
CurrentUser = Annotated[User, Depends(get_current_user)]


def get_text_skills(request: Request, response: Response) -> TextSkills:
    service = getattr(request.app.state, "text_skills", None)
    if service is None:
        raise ChatRunError("skills_unavailable", "此环境暂未开放技能管理。", 404)
    response.headers["Cache-Control"] = "no-store"
    return service


Skills = Annotated[TextSkills, Depends(get_text_skills)]


@router.get("", response_model=list[SkillSummary])
async def list_skills(user: CurrentUser, service: Skills):
    return await service.list(user.id)


@router.post("", status_code=201, response_model=SkillSummary)
async def import_skill(source: SkillSource, user: CurrentUser, service: Skills):
    return await service.put(user.id, source)


@router.put("/{skill_id}", response_model=SkillSummary)
async def replace_skill(skill_id: UUID, source: SkillReplacement, user: CurrentUser, service: Skills):
    return await service.put(user.id, source, skill_id=skill_id)


@router.patch("/{skill_id}", response_model=SkillSummary)
async def switch_skill(skill_id: UUID, change: SkillSwitch, user: CurrentUser, service: Skills):
    return await service.switch(user.id, skill_id, change)


@router.delete("/{skill_id}", status_code=204)
async def remove_skill(skill_id: UUID, revision: Annotated[int, Query(ge=1)], user: CurrentUser, service: Skills):
    await service.remove(user.id, skill_id, revision)


@router.post("/bundle", status_code=201, response_model=SkillSummary)
async def import_bundle(request: Request, user: CurrentUser, service: Skills):
    source = await read_source(request, SkillBundle, limit=3_200_000)
    return await service.put(user.id, source)


@router.put("/{skill_id}/bundle", response_model=SkillSummary)
async def replace_bundle(skill_id: UUID, request: Request, user: CurrentUser, service: Skills):
    source = await read_source(request, SkillBundleReplacement, limit=3_200_000)
    return await service.put(user.id, source, skill_id=skill_id)
