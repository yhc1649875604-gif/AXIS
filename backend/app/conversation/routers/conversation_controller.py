from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.dependencies.current_user import get_current_user
from app.auth.models.user import User
from app.conversation.repositories.conversation_projects import list_projects
from app.conversation.schemas.conversation_project import ProjectSettings, ProjectView
from app.conversation.schemas.conversation_request import (
    ConversationCreate,
    ConversationModelUpdate,
    ConversationResponse,
    ConversationUpdate,
    LibraryPage,
    LibraryQuery,
    NameRequest,
)
from app.conversation.services import conversation_projects, conversation_service
from app.db.session import get_session
from app.llm.dependencies.models import ModelRegistryDep

router = APIRouter(prefix="/conversations", tags=["会话管理"])


@router.get("/conversation", response_model=list[ConversationResponse])
async def get_conversations(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_session)],
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=10, ge=1, le=100),
):
    return await conversation_service.get_user_conversations(
        db=db,
        user_id=current_user.id,
        page=page,
        page_size=page_size,
    )


@router.post('/library', response_model=LibraryPage)
async def library(data: LibraryQuery, response: Response,
                  current_user: Annotated[User, Depends(get_current_user)],
                  db: Annotated[AsyncSession, Depends(get_session)]):
    response.headers['Cache-Control'] = 'no-store'
    return await conversation_service.browse_library(db, current_user.id, data)


@router.get('/projects', response_model=list[ProjectView])
async def get_projects(current_user: Annotated[User, Depends(get_current_user)],
                       db: Annotated[AsyncSession, Depends(get_session)]):
    return await list_projects(db, current_user.id)


async def save_project(data, request, current_user, db, project_id=None):
    bridge = getattr(request.app.state, 'device_bridge', None)
    peer = await bridge.origin(request, current_user.id) if bridge and data.default_grant_id else None
    return await conversation_projects.save_project(db, current_user.id, data, bridge, peer, project_id)


@router.post('/projects', response_model=ProjectView, status_code=201)
async def create_project(data: ProjectSettings, request: Request,
                         current_user: Annotated[User, Depends(get_current_user)],
                         db: Annotated[AsyncSession, Depends(get_session)]):
    return await save_project(data, request, current_user, db)


@router.put('/projects/{project_id}', response_model=ProjectView)
async def update_project(project_id: UUID, data: ProjectSettings, request: Request,
                         current_user: Annotated[User, Depends(get_current_user)],
                         db: Annotated[AsyncSession, Depends(get_session)]):
    return await save_project(data, request, current_user, db, project_id)


@router.delete('/projects/{project_id}', status_code=204)
async def delete_project(project_id: UUID, current_user: Annotated[User, Depends(get_current_user)],
                         db: Annotated[AsyncSession, Depends(get_session)]):
    await conversation_projects.delete_project(db, current_user.id, project_id)


@router.post(
    "",
    response_model=ConversationResponse,
    status_code=201,
)
async def add_conversations(
    data: ConversationCreate,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_session)],
):
    return await conversation_service.add_conversations_s(
        data=data,
        user_id=current_user.id,
        db=db,
    )


@router.patch("/{id:int}", response_model=ConversationResponse)
async def update_conversation(
    id: int,
    conversation: ConversationUpdate,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_session)],
):
    return await conversation_service.update_conversations(
        id=id,
        user_id=current_user.id,
        conversation=conversation,
        db=db,
    )


@router.delete(
    "/{id:int}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def delete_conversation(
    id: int,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_session)],
):
    await conversation_service.delete_conversation(
        db=db,
        conversation_id=id,
        user_id=current_user.id,
    )


@router.patch(
    "/{id:int}/model",
    response_model=ConversationResponse,
)
async def update_conversation_model(
    id: int,
    data: ConversationModelUpdate,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_session)],
    registry: ModelRegistryDep,
):
    # 模型白名单校验：禁止前端选择未注册的模型
    try:
        model = registry.get_entry(data.model_id)
        registry.get_model(model.model_id)
    except ValueError as exc:
        raise HTTPException(
            status_code=422,
            detail="不支持的模型",
        ) from exc

    # 使用 JWT 验证得到的用户 ID，而不是客户端提供的用户 ID
    return await conversation_service.update_conversation_model(
        db=db,
        conversation_id=id,
        user_id=current_user.id,
        model_id=model.model_id,
    )


@router.post('/{id:int}/name')
async def name_conversation(id: int, data: NameRequest, response: Response,
                            current_user: Annotated[User, Depends(get_current_user)],
                            db: Annotated[AsyncSession, Depends(get_session)], registry: ModelRegistryDep):
    from app.conversation.services.conversation_titles import name_chat
    response.headers['Cache-Control'] = 'no-store'
    return await name_chat(db, current_user.id, id, data, registry)
