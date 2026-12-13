from fastapi import APIRouter, Depends, Request

from app.auth.dependencies.current_user import get_current_user
from app.llm.dependencies.models import ModelRegistryDep

router = APIRouter(
    prefix="/api/models",
    tags=["模型管理"],
    dependencies=[Depends(get_current_user)],
)


@router.get("")
async def list_models(
    registry: ModelRegistryDep,
    request: Request,
):
    harness = getattr(request.app.state, "agent_service", None) is not None
    return [dict(model, harness_enabled=harness) for model in registry.list_models()]
