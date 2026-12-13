from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.dependencies.current_user import get_current_user
from app.auth.models.user import User
from app.db.session import get_session
from app.harness.schemas.subagent import StaticSubagentInput, StaticSubagentView
from app.harness.services.static_subagents import delete_static_subagent, list_static_subagents, save_static_subagent
from app.llm.dependencies.models import ModelRegistryDep

router = APIRouter(prefix="/api/subagents", tags=["Subagents"])
UserDep = Annotated[User, Depends(get_current_user)]
SessionDep = Annotated[AsyncSession, Depends(get_session)]


@router.get("", response_model=list[StaticSubagentView])
async def list_configs(user: UserDep, db: SessionDep):
    return await list_static_subagents(db, user.id)


@router.post("", response_model=StaticSubagentView, status_code=201)
async def create_config(data: StaticSubagentInput, user: UserDep, db: SessionDep, models: ModelRegistryDep):
    return await save_static_subagent(db, user.id, data, models)


@router.put("/{config_id}", response_model=StaticSubagentView)
async def update_config(config_id: UUID, data: StaticSubagentInput, user: UserDep, db: SessionDep, models: ModelRegistryDep):
    return await save_static_subagent(db, user.id, data, models, config_id=config_id)


@router.delete("/{config_id}", status_code=204)
async def remove_config(config_id: UUID, user: UserDep, db: SessionDep):
    await delete_static_subagent(db, user.id, config_id)
    return Response(status_code=204)
