from sqlalchemy import select

from app.conversation.models.conversation_project import ConversationProject


async def list_projects(db, user_id):
    return (await db.scalars(select(ConversationProject).where(
        ConversationProject.user_id == user_id,
    ).order_by(ConversationProject.name, ConversationProject.id))).all()


async def owned_project(db, user_id, project_id, *, lock=False):
    query = select(ConversationProject).where(ConversationProject.user_id == user_id,
                                              ConversationProject.id == project_id)
    return await db.scalar(query.with_for_update() if lock else query)
