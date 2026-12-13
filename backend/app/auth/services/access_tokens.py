import jwt
from fastapi import HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.models.user import User
from app.auth.repositories.user_repository import get_user_by_id
from app.core.config import settings


async def authenticate_access_token(token: str | None, db: AsyncSession) -> User:
    # 1. 统一认证失败响应
    authentication_error = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="无效的登录凭证",
        headers={"WWW-Authenticate": "Bearer"},
    )

    # 2. 检查是否携带 Bearer Token
    if not token:
        raise authentication_error

    # 3. 验证 JWT
    try:
        payload = jwt.decode(
            token,
            settings.jwt_secret_key.get_secret_value(),
            algorithms=["HS256"],
            issuer=settings.jwt_issuer,
            audience=settings.jwt_audience,
            options={
                "require": ["sub", "iss", "aud", "iat"],
            },
        )

        user_id = int(payload["sub"])

        if user_id <= 0:
            raise ValueError("无效的用户 ID")

    except (jwt.InvalidTokenError, ValueError, TypeError) as exc:
        raise authentication_error from exc

    # 4. 从数据库查询当前用户
    user = await get_user_by_id(db, user_id)

    # 5. 检查账户是否存在且已启用
    if user is None or not user.is_active:
        raise authentication_error

    # 6. 返回当前登录用户
    # 认证完成即释放连接，避免同步聊天等待模型时占住请求级 Session。
    db.expunge(user)
    await db.rollback()
    return user

