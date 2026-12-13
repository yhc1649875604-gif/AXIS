from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Request, WebSocket, WebSocketDisconnect
from sqlalchemy.exc import SQLAlchemyError

from app.auth.dependencies.current_user import get_current_user
from app.auth.models.user import User
from app.core.exceptions import ChatRunError
from app.workspace.services.device_bridge import DeviceDenied
from app.workspace.services.files import WorkspaceError
from app.workspace.repositories.client_devices import authorized_device

router = APIRouter(prefix="/api/workspace/devices", tags=["Workspace"])


@router.websocket("/connect")
async def connect_device(socket: WebSocket):
    service = getattr(socket.app.state, "device_bridge", None)
    # Desktop main connects directly. Browser pages cannot open this channel.
    if service is None or "origin" in socket.headers:
        await socket.close(code=1008)
        return
    await socket.accept()
    try:
        await service.serve(socket)
    except WebSocketDisconnect:
        return
    except (DeviceDenied, ValueError, KeyError, TimeoutError):
        await socket.close(code=1008)
    except SQLAlchemyError:
        await socket.close(code=1011)


@router.delete("/{device_id}", status_code=204)
async def revoke_device(device_id: UUID, user: Annotated[User, Depends(get_current_user)], request: Request):
    service = getattr(request.app.state, "device_bridge", None)
    if service is None or not await service.revoke(user.id, device_id):
        raise ChatRunError("device_not_found", "设备不存在或当前账号无权管理该设备。", 404)


@router.get("/{device_id}/runs/{run_id}/terminal")
async def device_run_terminal(device_id: UUID, run_id: int, user: Annotated[User, Depends(get_current_user)], request: Request):
    service = getattr(request.app.state, "device_bridge", None)
    if service is None:
        raise ChatRunError("device_not_found", "设备未启用。", 404)
    async with service.sessions() as db:
        if not await authorized_device(db, user.id, device_id):
            raise ChatRunError("device_not_found", "没有当前设备授权。", 404)
    try:
        return await service.terminal(user.id, run_id)
    except DeviceDenied:
        raise ChatRunError("run_not_found", "原任务不存在。", 404) from None


@router.post("/{device_id}/runs/{run_id}/reconcile")
async def reconcile_device_run(device_id: UUID, run_id: int, user: Annotated[User, Depends(get_current_user)], request: Request):
    service = getattr(request.app.state, "device_bridge", None)
    if service is None:
        raise ChatRunError("device_not_found", "设备未启用。", 404)
    try:
        return await service.reconcile(user.id, device_id, run_id)
    except DeviceDenied:
        raise ChatRunError("run_not_found", "任务或设备不可用。", 404) from None
    except WorkspaceError as exc:
        raise ChatRunError(exc.code, "暂时无法核查原设备执行结果。", 409) from None


@router.post("/{device_id}/runs/{run_id}/backup-release", status_code=204)
async def confirm_device_backup_release(device_id: UUID, run_id: int, user: Annotated[User, Depends(get_current_user)], request: Request):
    service = getattr(request.app.state, "device_bridge", None)
    if service is None:
        raise ChatRunError("device_not_found", "设备未启用。", 404)
    try:
        await service.confirm_backup_release(user.id, device_id, run_id)
    except DeviceDenied:
        raise ChatRunError("run_not_found", "任务或设备不可用。", 404) from None
    except WorkspaceError as exc:
        raise ChatRunError(exc.code, "暂时无法确认原设备的备份释放状态。", 409) from None
