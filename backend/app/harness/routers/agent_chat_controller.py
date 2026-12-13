from typing import Annotated
from uuid import UUID, NAMESPACE_URL, uuid5

from fastapi import APIRouter, Depends, Header, Query, Request, Response
from fastapi.responses import JSONResponse

from app.core.exceptions import ChatRunError
from app.harness.dependencies.chat import AgentServiceDep
from app.auth.dependencies.current_user import get_current_user
from app.auth.models.user import User
from app.harness.repositories.agent_run_repository import RunScope
from app.harness.schemas.chat_request import AgentChatRequest, RunControlRequest, RunRetryRequest
from app.harness.schemas.chat_response import AgentChatResponse, QueueRequestResponse, RunControlResponse
from app.harness.schemas.interaction import InteractionResponse, InteractionReconsiderRequest
from app.harness.services.harness_events import event_cursor

router = APIRouter(prefix="/conversations", tags=["Agent 聊天"])
CurrentUser = Annotated[User, Depends(get_current_user)]


async def chat_run_error(request: Request, exc: ChatRunError) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status,
        headers={"Cache-Control": "no-store"},
        content={"code": exc.code, "message": str(exc)},
    )


async def origin_device(request, user_id):
    bridge = getattr(request.app.state, 'device_bridge', None)
    peer = await bridge.origin(request, user_id) if bridge else None
    return peer.device_id if peer else None


@router.post("/{conversation_id:int}/chat", response_model=AgentChatResponse | QueueRequestResponse)
async def agent_chat(
    conversation_id: int,
    data: AgentChatRequest,
    request: Request,
    response: Response,
    current_user: CurrentUser,
    agent_service: AgentServiceDep,
) -> AgentChatResponse | QueueRequestResponse:
    response.headers["Cache-Control"] = "no-store"
    response.status_code = 202
    return await agent_service.admit(RunScope(current_user.id, conversation_id), data,
                                     origin_device_id=await origin_device(request, current_user.id))


@router.post("/{conversation_id:int}/queue", response_model=AgentChatResponse | QueueRequestResponse, status_code=202)
async def queue_run(
    conversation_id: int,
    request: Request,
    data: AgentChatRequest,
    response: Response,
    current_user: CurrentUser,
    agent_service: AgentServiceDep,
):
    response.headers["Cache-Control"] = "no-store"
    return await agent_service.admit(RunScope(current_user.id, conversation_id), data, queue=True,
                                     origin_device_id=await origin_device(request, current_user.id))


@router.get("/{conversation_id:int}/queue", response_model=list[QueueRequestResponse])
async def list_queue_requests(conversation_id: int, response: Response,
                              current_user: CurrentUser, agent_service: AgentServiceDep):
    response.headers["Cache-Control"] = "no-store"
    return await agent_service.requests.list_queue(RunScope(current_user.id, conversation_id))


@router.get("/{conversation_id:int}/queue/{request_id}", response_model=QueueRequestResponse)
async def query_queue_request(
    conversation_id: int,
    request_id: UUID,
    response: Response,
    current_user: CurrentUser,
    agent_service: AgentServiceDep,
):
    response.headers["Cache-Control"] = "no-store"
    return await agent_service.requests.query_queue(RunScope(current_user.id, conversation_id), request_id)


@router.post("/{conversation_id:int}/queue/{request_id}/cancel", response_model=QueueRequestResponse)
async def cancel_queue_request(
    conversation_id: int,
    request_id: UUID,
    response: Response,
    current_user: CurrentUser,
    agent_service: AgentServiceDep,
):
    response.headers["Cache-Control"] = "no-store"
    return await agent_service.requests.query_queue(RunScope(current_user.id, conversation_id), request_id, cancel=True)


@router.get("/{conversation_id:int}/runs/active", response_model=AgentChatResponse | None)
async def active_harness_run(
    conversation_id: int, response: Response, current_user: CurrentUser,
    agent_service: AgentServiceDep,
):
    response.headers["Cache-Control"] = "no-store"
    return await agent_service.runs.active_harness_run(RunScope(current_user.id, conversation_id))


@router.get(
    "/{conversation_id:int}/runs/by-request/{request_id}",
    response_model=AgentChatResponse,
)
async def run_by_request(
    conversation_id: int,
    request_id: UUID,
    response: Response,
    current_user: CurrentUser,
    agent_service: AgentServiceDep,
    page_long_reply: bool = False,
):
    response.headers["Cache-Control"] = "no-store"
    return await agent_service.runs.query(
        RunScope(current_user.id, conversation_id), request_id=request_id, page_long_reply=page_long_reply
    )


@router.get(
    "/{conversation_id:int}/runs/{run_id:int}", response_model=AgentChatResponse
)
async def get_run(
    conversation_id: int,
    run_id: int,
    response: Response,
    current_user: CurrentUser,
    agent_service: AgentServiceDep,
    page_long_reply: bool = False,
):
    response.headers["Cache-Control"] = "no-store"
    return await agent_service.runs.query(
        RunScope(current_user.id, conversation_id), run_id=run_id, page_long_reply=page_long_reply
    )


@router.get("/{conversation_id:int}/runs/{run_id:int}/reply")
async def recovered_reply(conversation_id: int, run_id: int, response: Response,
                          current_user: CurrentUser, agent_service: AgentServiceDep,
                          offset: int = Query(default=0, ge=0, le=32 * 1024**2),
                          version: UUID | None = None):
    response.headers["Cache-Control"] = "no-store"
    return await agent_service.runs.reply_page(RunScope(current_user.id, conversation_id), run_id, offset,
                                               str(version) if version else None)


@router.post("/{conversation_id:int}/chat/stream")
async def stream_chat(
    conversation_id: int,
    data: AgentChatRequest,
    current_user: CurrentUser,
    agent_service: AgentServiceDep,
):
    raise ChatRunError("legacy_stream_disabled", "请使用 Run 事件订阅", 409)


@router.post(
    "/{conversation_id:int}/runs/{run_id:int}/stop", response_model=AgentChatResponse | RunControlResponse
)
async def stop_run(
    conversation_id: int,
    run_id: int,
    response: Response,
    current_user: CurrentUser,
    agent_service: AgentServiceDep,
):
    response.headers["Cache-Control"] = "no-store"
    response.status_code = 202
    scope = RunScope(current_user.id, conversation_id)
    request_id = uuid5(NAMESPACE_URL, f"harness:stop:{scope.user_id}:{scope.conversation_id}:{run_id}")
    return await agent_service.requests.register_control(scope, run_id, request_id, "cancel")


@router.get("/{conversation_id:int}/runs/{run_id:int}/controls/{request_id}", response_model=RunControlResponse)
async def query_harness_control(conversation_id: int, run_id: int, request_id: UUID,
                                response: Response, current_user: CurrentUser, agent_service: AgentServiceDep):
    response.headers["Cache-Control"] = "no-store"
    return await agent_service.requests.query_control(RunScope(current_user.id, conversation_id), run_id, request_id)


@router.post("/{conversation_id:int}/runs/{run_id:int}/controls", response_model=RunControlResponse, status_code=202)
async def control_harness_run(
    conversation_id: int, run_id: int, data: RunControlRequest, response: Response,
    current_user: CurrentUser, agent_service: AgentServiceDep,
):
    response.headers["Cache-Control"] = "no-store"
    return await agent_service.requests.register_control(
        RunScope(current_user.id, conversation_id), run_id, data.client_request_id, data.kind
    )


@router.post(
    "/{conversation_id:int}/runs/{run_id:int}/retry", response_model=RunControlResponse,
    status_code=202,
)
async def retry_harness_execution(
    conversation_id: int, run_id: int, data: RunRetryRequest, response: Response,
    current_user: CurrentUser, agent_service: AgentServiceDep,
):
    response.headers["Cache-Control"] = "no-store"
    return await agent_service.requests.retry(RunScope(current_user.id, conversation_id), run_id, data)


@router.post("/{conversation_id:int}/runs/{run_id:int}/steer", response_model=RunControlResponse, status_code=202)
async def steer_harness_run(
    conversation_id: int, run_id: int, data: AgentChatRequest, response: Response,
    current_user: CurrentUser, agent_service: AgentServiceDep,
):
    response.headers["Cache-Control"] = "no-store"
    return await agent_service.requests.steer(RunScope(current_user.id, conversation_id), run_id, data)


@router.get("/{conversation_id:int}/runs/{run_id:int}/inspection")
async def inspect_harness_run(
    conversation_id: int,
    run_id: int,
    response: Response,
    current_user: CurrentUser,
    agent_service: AgentServiceDep,
    before: Annotated[int | None, Query(ge=1, le=2**63 - 1)] = None,
):
    response.headers["Cache-Control"] = "no-store"
    return await agent_service.events.inspection(
        RunScope(current_user.id, conversation_id), run_id, before=before
    )


@router.get("/{conversation_id:int}/runs/{run_id:int}/events")
async def subscribe_harness_run(
    conversation_id: int,
    run_id: int,
    current_user: CurrentUser,
    agent_service: AgentServiceDep,
    last_event_id: Annotated[str | None, Header()] = None,
    cursor: str | None = None,
):
    from app.harness.routers.chat_stream import ChatStreamResponse, harness_frames

    scope = RunScope(current_user.id, conversation_id)
    await agent_service.events.authorize(scope, run_id)
    after = event_cursor(last_event_id)
    if after is None:
        after = event_cursor(cursor)
    return ChatStreamResponse(
        harness_frames(agent_service.events, scope, run_id, after),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )


@router.get("/{conversation_id:int}/runs/{run_id:int}/approvals")
async def list_harness_approvals(
    conversation_id: int, run_id: int, response: Response,
    current_user: CurrentUser, agent_service: AgentServiceDep,
):
    response.headers["Cache-Control"] = "no-store"
    return await agent_service.approvals.list(RunScope(current_user.id, conversation_id), run_id)


@router.post("/{conversation_id:int}/runs/{run_id:int}/approvals/{approval_id:int}/response")
async def respond_harness_approval(
    conversation_id: int, run_id: int, approval_id: int, data: InteractionResponse,
    response: Response, current_user: CurrentUser, agent_service: AgentServiceDep,
):
    response.headers["Cache-Control"] = "no-store"
    return await agent_service.approvals.respond(RunScope(current_user.id, conversation_id), run_id, approval_id, data)


@router.post("/{conversation_id:int}/runs/{run_id:int}/approvals/{approval_id:int}/reconsider")
async def reconsider_harness_approval(
    conversation_id: int, run_id: int, approval_id: int, data: InteractionReconsiderRequest,
    response: Response, current_user: CurrentUser, agent_service: AgentServiceDep,
):
    response.headers["Cache-Control"] = "no-store"
    return await agent_service.approvals.reconsider(
        RunScope(current_user.id, conversation_id), run_id, approval_id, data.request_hash,
    )
