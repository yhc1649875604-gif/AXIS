from typing import Annotated

from app.auth.dependencies.current_user import get_current_user
from fastapi import APIRouter, Depends

from app.auth.models.user import User
from app.auth.schemas.user import UserResponse
from app.conversation.schemas.user_memory import UserMemoryEdit, UserMemoryView
from app.conversation.services.user_memory_service import read_user_memory, edit_user_memory
from app.db.session import get_session
from sqlalchemy.ext.asyncio import AsyncSession

router = APIRouter(
    prefix="/api/users",
    tags=["Users"],
)


@router.get(
    "/me",
    response_model=UserResponse,
)
async def get_my_profile(
    current_user: Annotated[
        User,
        Depends(get_current_user),
    ],
) -> UserResponse:

    return UserResponse.model_validate(current_user)


@router.get("/me/memory", response_model=UserMemoryView)
async def get_my_memory(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_session)],
):
    return await read_user_memory(db, current_user.id)


@router.put("/me/memory", response_model=UserMemoryView)
async def update_my_memory(
    data: UserMemoryEdit,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_session)],
):
    return await edit_user_memory(db, current_user.id, data)
