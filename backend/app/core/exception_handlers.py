from fastapi import Request, status
from fastapi.responses import JSONResponse

from app.core.exceptions import (
    AuthenticationFailedError,
    ConversationNotFoundError,
    ModelAuthenticationError,
    ModelProviderError,
    ModelRateLimitError,
    ModelTimeoutError,
    UserConflictError,
)


async def handle_not_found(
    request: Request,
    exc: ConversationNotFoundError,
) -> JSONResponse:
    return JSONResponse(
        status_code=404,
        content={"detail": str(exc)},
    )


async def handle_model_provider_error(
    request: Request,
    exc: ModelProviderError,
) -> JSONResponse:

    if isinstance(exc, ModelTimeoutError):
        status_code = status.HTTP_504_GATEWAY_TIMEOUT
        code = "MODEL_TIMEOUT"
        message = "模型响应超时"

    elif isinstance(exc, ModelRateLimitError):
        status_code = status.HTTP_503_SERVICE_UNAVAILABLE
        code = "MODEL_RATE_LIMIT"
        message = "模型服务暂时繁忙"

    elif isinstance(exc, ModelAuthenticationError):
        status_code = status.HTTP_502_BAD_GATEWAY
        code = "MODEL_AUTH_ERROR"
        message = "模型服务暂不可用"

    else:
        status_code = status.HTTP_502_BAD_GATEWAY
        code = "MODEL_PROVIDER_ERROR"
        message = "模型服务调用失败"

    return JSONResponse(
        status_code=status_code,
        content={
            "code": code,
            "message": message,
        },
    )


async def handle_user_conflict(
    request: Request,
    exc: UserConflictError,
) -> JSONResponse:
    return JSONResponse(
        status_code=status.HTTP_409_CONFLICT,
        content={
            "code": "USER_CONFLICT",
            "message": str(exc),
        },
    )


async def handle_authentication_failed(
    request: Request,
    exc: AuthenticationFailedError,
) -> JSONResponse:
    return JSONResponse(
        status_code=status.HTTP_401_UNAUTHORIZED,
        content={
            "code": "AUTHENTICATION_FAILED",
            "message": "用户名或密码错误",
        },
        headers={
            "WWW-Authenticate": "Bearer",
        },
    )
