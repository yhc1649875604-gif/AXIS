from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Request, Response

from app.auth.dependencies.current_user import get_current_user
from app.auth.models.user import User
from app.core.exceptions import ChatRunError
from app.extensions.routers.source_body import RevisionQuery, read_source
from app.extensions.schemas.python_tool import PythonToolReplacement, PythonToolSource, PythonToolSummary
from app.extensions.schemas.remote_mcp import RemoteMCPSwitch

router = APIRouter(prefix="/api/extensions/python-tools", tags=["Python Tools"])
CurrentUser = Annotated[User, Depends(get_current_user)]


def get_python_tools(request: Request, response: Response):
    service = getattr(request.app.state, "python_tools", None)
    if service is None:
        raise ChatRunError("python_tools_unavailable", "此环境暂未开放隔离 Python 工具。", 404)
    response.headers["Cache-Control"] = "no-store"
    return service


Tools = Annotated[Any, Depends(get_python_tools)]


@router.get("", response_model=list[PythonToolSummary])
async def list_tools(user: CurrentUser, tools: Tools):
    return await tools.list(user.id)


@router.post("", response_model=PythonToolSummary, status_code=201)
async def add_tool(request: Request, user: CurrentUser, tools: Tools):
    source = await read_source(request, PythonToolSource, limit=131_072)
    return await tools.put(user.id, source)


@router.put("/{tool_id}", response_model=PythonToolSummary)
async def replace_tool(tool_id: UUID, request: Request, user: CurrentUser, tools: Tools):
    source = await read_source(request, PythonToolReplacement, limit=131_072)
    return await tools.put(user.id, source, extension_id=tool_id)


@router.patch("/{tool_id}", response_model=PythonToolSummary)
async def switch_tool(tool_id: UUID, change: RemoteMCPSwitch, user: CurrentUser, tools: Tools):
    return await tools.switch(user.id, tool_id, change)


@router.delete("/{tool_id}", status_code=204)
async def remove_tool(tool_id: UUID, revision: RevisionQuery, user: CurrentUser, tools: Tools):
    await tools.remove(user.id, tool_id, revision)
