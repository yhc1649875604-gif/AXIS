from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.models.user import User


async def get_user_by_username(
    db: AsyncSession,
    username: str,
) -> User | None:
    stmt = select(User).where(User.username == username)

    result = await db.execute(stmt)

    return result.scalar_one_or_none()


async def create_user(
    db: AsyncSession,
    username: str,
    password_hash: str,
    email: str | None = None,
) -> User:
    user = User(
        username=username,
        password_hash=password_hash,
        email=email,
    )

    db.add(user)
    await db.flush()

    return user


async def get_user_by_id(
    db: AsyncSession,
    user_id: int,
) -> User | None:
    stmt = select(User).where(User.id == user_id)

    result = await db.execute(stmt)

    return result.scalar_one_or_none()
