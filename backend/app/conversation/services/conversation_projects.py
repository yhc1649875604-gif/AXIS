from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.conversation.models.conversation import Conversation
from app.conversation.models.conversation_project import ConversationProject
from app.conversation.repositories.conversation_projects import owned_project
from app.conversation.schemas.conversation_project import ProjectView
from app.workspace.services.files import WorkspaceError


async def save_project(db, user_id, data, bridge, peer, project_id=None):
    project = await owned_project(db, user_id, project_id, lock=True) if project_id else None
    if project_id and project is None:
        raise HTTPException(404, '项目不存在。')
    if project is None:
        project = ConversationProject(user_id=user_id)
        db.add(project)
    grant = data.default_grant_id
    if grant is not None:
        if not peer:
            raise HTTPException(409, '请连接并验证当前桌面设备后绑定目录。')
        try:
            located = await bridge.locate(peer, {'grant': str(grant)})
            if located.get('authorized') is not True or located.get('project') != str(grant):
                raise WorkspaceError('authorization_changed')
        except WorkspaceError as exc:
            raise HTTPException(409, '目录授权无效或设备不可用，请重新选择。') from exc
    project.name = data.name
    project.default_device_id = peer.device_id if grant is not None else None
    project.default_grant_id = grant
    await db.flush()
    view = ProjectView.model_validate(project)
    await db.commit()
    return view


async def delete_project(db, user_id, project_id):
    project = await owned_project(db, user_id, project_id, lock=True)
    if project is None:
        raise HTTPException(404, '项目不存在。')
    if await db.scalar(select(Conversation.id).where(Conversation.user_id == user_id,
                                                       Conversation.project_id == project_id).limit(1)) is not None:
        raise HTTPException(409, '项目仍有会话，请先处理项目内的会话。')
    await db.delete(project)
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(409, '项目仍有会话。') from exc
