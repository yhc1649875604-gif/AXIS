from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from app.core.exceptions import AuthenticationFailedError, UserConflictError
from app.core.security import create_access_token, hash_password, verify_password
from app.auth.models.user import User
from app.auth.repositories.user_repository import (
    create_user,
    get_user_by_username,
)
from app.auth.schemas.login import UserLoginRequest
from app.auth.schemas.registration import (
    UserRegisterRequest,
)


async def register_user(
    db: AsyncSession,
    data: UserRegisterRequest,
) -> User:
    # 1. 计算密码哈希，避免阻塞事件循环
    password_hash = await run_in_threadpool(
        hash_password,
        data.password,
    )

    try:
        # 2. 开启注册事务
        async with db.begin():
            # 3. 检查用户名是否存在
            existing_user = await get_user_by_username(
                db,
                data.username,
            )

            if existing_user is not None:
                raise UserConflictError("用户名已被使用")

            # 4. 创建用户
            user = await create_user(
                db=db,
                username=data.username,
                password_hash=password_hash,
                email=str(data.email) if data.email else None,
            )

    except IntegrityError as exc:
        # PostgreSQL 唯一约束冲突
        if getattr(exc.orig, "sqlstate", None) == "23505":
            raise UserConflictError("用户名或邮箱已被使用") from exc
        raise

    # 5. 事务成功提交后返回 ORM 对象
    return user


async def login_user(
    db: AsyncSession,
    data: UserLoginRequest,
) -> str:
    # 1. 根据用户名查询数据库
    user = await get_user_by_username(
        db,
        data.username,
    )

    if user is None:
        raise AuthenticationFailedError("用户名或密码错误")

    # 2. 验证密码
    password_valid = await run_in_threadpool(
        verify_password,
        data.password,
        user.password_hash,
    )

    if not password_valid:
        raise AuthenticationFailedError("用户名或密码错误")

    # 3. 检查账户状态
    if not user.is_active:
        raise AuthenticationFailedError("用户名或密码错误")

    # 4. 签发 JWT
    access_token = create_access_token(user.id)

    return access_token
