from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import PlainTextResponse

from app.auth.dependencies.current_user import get_current_user
from app.auth.models.user import User
from app.core.exceptions import ChatRunError
from app.extensions.routers.source_body import RevisionQuery, read_source
from app.extensions.schemas.remote_mcp import (
    MCPAuthorizationStart,
    MCPAuthorizationStatus,
    RemoteMCPReplacement,
    RemoteMCPSource,
    RemoteMCPSummary,
    RemoteMCPSwitch,
)

router = APIRouter(prefix="/api/extensions/mcp", tags=["MCP"])
CurrentUser = Annotated[User, Depends(get_current_user)]


def get_admission(request: Request, response: Response):
    admission = getattr(request.app.state, "remote_mcp", None)
    if admission is None:
        raise ChatRunError("mcp_unavailable", "当前后端暂未开放远程 MCP 管理。", 404)
    response.headers["Cache-Control"] = "no-store"
    return admission


Admission = Annotated[Any, Depends(get_admission)]


@router.get("", response_model=list[RemoteMCPSummary])
async def list_remote(user: CurrentUser, admission: Admission):
    return await admission.list(user.id)


@router.post("", response_model=RemoteMCPSummary, status_code=201)
async def add_remote(request: Request, user: CurrentUser, admission: Admission):
    return await admission.put(user.id, await read_source(request, RemoteMCPSource))


@router.put("/{extension_id}", response_model=RemoteMCPSummary)
async def replace_remote(extension_id: UUID, request: Request, user: CurrentUser, admission: Admission):
    source = await read_source(request, RemoteMCPReplacement)
    result = await admission.put(user.id, source, extension_id=extension_id)
    oauth = getattr(request.app.state, "mcp_oauth", None)
    if oauth is not None:
        await oauth.cancel(user.id, extension_id)
    return result


@router.patch("/{extension_id}", response_model=RemoteMCPSummary)
async def switch_remote(extension_id: UUID, change: RemoteMCPSwitch, user: CurrentUser, admission: Admission):
    return await admission.switch(user.id, extension_id, change)


@router.delete("/{extension_id}/authorization", response_model=RemoteMCPSummary)
async def revoke_remote(extension_id: UUID, revision: RevisionQuery, user: CurrentUser, admission: Admission, request: Request):
    result = await admission.revoke(user.id, extension_id, revision)
    oauth = getattr(request.app.state, "mcp_oauth", None)
    if oauth is not None:
        await oauth.cancel(user.id, extension_id)
    return result


@router.delete("/{extension_id}", status_code=204)
async def delete_remote(extension_id: UUID, revision: RevisionQuery, user: CurrentUser, admission: Admission, request: Request):
    await admission.remove(user.id, extension_id, revision)
    oauth = getattr(request.app.state, "mcp_oauth", None)
    if oauth is not None:
        await oauth.cancel(user.id, extension_id)


@router.post("/{extension_id}/oauth", response_model=MCPAuthorizationStatus, status_code=202)
async def start_oauth(extension_id: UUID, request: Request, user: CurrentUser, _admission: Admission):
    oauth = getattr(request.app.state, "mcp_oauth", None)
    if oauth is None:
        raise ChatRunError("oauth_unavailable", "当前环境未配置远程授权回调。", 404)
    return await oauth.start(user.id, extension_id, await read_source(request, MCPAuthorizationStart))


@router.get("/{extension_id}/oauth", response_model=MCPAuthorizationStatus)
async def oauth_status(extension_id: UUID, request: Request, user: CurrentUser, _admission: Admission):
    oauth = getattr(request.app.state, "mcp_oauth", None)
    if oauth is None:
        raise ChatRunError("oauth_unavailable", "当前环境未配置远程授权回调。", 404)
    return await oauth.status(user.id, extension_id)


@router.get("/oauth/callback", include_in_schema=False)
async def oauth_callback(request: Request):
    oauth = getattr(request.app.state, "mcp_oauth", None)
    try:
        valid = oauth is not None and await oauth.callback(request.query_params)
    except Exception:
        # A callback URL contains a one-time code. Do not send it to the ASGI error logger.
        valid = False
    return PlainTextResponse(
        "授权响应已收到，请返回 AXIS 查看结果。" if valid else "授权响应无效或已过期。",
        200 if valid else 400, headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
    )
