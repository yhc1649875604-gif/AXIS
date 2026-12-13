from sqlalchemy import select

from app.conversation.models.chat_memory import SharedChatMemory

PROTOCOL_VERSION = 3
ROUND_PROTOCOL_VERSION = 4


async def find_memory(db, scope, *, protocol_version=PROTOCOL_VERSION):
    query = select(SharedChatMemory).where(
        SharedChatMemory.conversation_id == scope.conversation_id,
        SharedChatMemory.user_id == scope.user_id,
        SharedChatMemory.protocol_version == protocol_version,
    )
    return await db.scalar(query)
