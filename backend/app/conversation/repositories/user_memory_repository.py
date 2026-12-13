from sqlalchemy import select

from app.auth.models.user import User
from app.conversation.models.user_memory import UserMemory
from app.core.exceptions import ChatRunError


async def lock_memory_user(db, user_id):
    """Serialize receives, user edits and maintenance for the same active account."""
    user = await db.scalar(select(User.id).where(User.id == user_id, User.is_active.is_(True)).with_for_update())
    if user is None:
        raise ChatRunError("memory_user_unavailable", "用户记忆归属已失效", 403)


async def find_user_memory(db, user_id):
    return await db.get(UserMemory, user_id, populate_existing=True)


async def reception_generation(db, user_id):
    # The lock must be obtained before allocating the accepted user message ID.
    await lock_memory_user(db, user_id)
    document = await find_user_memory(db, user_id)
    return document.generation if document is not None else 0
