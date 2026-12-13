from typing import Annotated

from fastapi import Depends, Request

from app.core.exceptions import ChatRunError
from app.harness.services.harness_chat import HarnessChat


def get_agent_service(request: Request) -> HarnessChat:
    # 从应用状态获取已初始化的共享 HarnessChat
    # 避免在每次 HTTP 请求时重新构建服务
    service = getattr(request.app.state, "agent_service", None)
    if service is None:
        raise ChatRunError("harness_unavailable", "当前环境未启用 Harness", 404)
    return service


AgentServiceDep = Annotated[
    HarnessChat,
    Depends(get_agent_service),
]
