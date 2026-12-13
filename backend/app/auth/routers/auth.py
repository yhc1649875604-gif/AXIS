from typing import Annotated

from fastapi import APIRouter, Depends, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import get_session
from app.auth.schemas.login import UserLoginRequest
from app.auth.schemas.registration import (
    UserRegisterRequest,
)
from app.auth.schemas.token import TokenResponse
from app.auth.schemas.user import UserResponse
from app.auth.services.auth_service import login_user, register_user

router = APIRouter(
    prefix="/api/auth",
    tags=["Authentication"],
)


@router.post(
    "/register",
    response_model=UserResponse,
    status_code=status.HTTP_201_CREATED,
)
async def register(
    data: UserRegisterRequest,
    db: Annotated[AsyncSession, Depends(get_session)],
) -> UserResponse:

    user = await register_user(
        db=db,
        data=data,
    )

    return UserResponse.model_validate(user)


@router.post(
    "/login",
    response_model=TokenResponse,
    status_code=status.HTTP_200_OK,
)
async def login(
    data: UserLoginRequest,
    db: Annotated[AsyncSession, Depends(get_session)],
) -> TokenResponse:

    access_token = await login_user(
        db=db,
        data=data,
    )

    return TokenResponse(
        access_token=access_token,
    )
