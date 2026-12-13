from fastapi import Request
from fastapi.responses import JSONResponse


class ConversationNotFoundError(Exception):
    pass


class ModelProviderError(Exception):
    """模型服务调用失败的基础异常。"""


class AuthenticationFailedError(Exception):
    """用户身份认证失败。"""


class UserConflictError(Exception):
    """用户名或邮箱已被占用。"""


class LLMResponseError(ModelProviderError):
    """模型响应不符合当前业务预期。"""


class ModelTimeoutError(ModelProviderError):
    """模型调用超时。"""


class ModelRateLimitError(ModelProviderError):
    """模型服务触发限流。"""


class ModelAuthenticationError(ModelProviderError):
    """模型服务认证失败。"""


class ChatRunError(Exception):
    def __init__(self, code: str, message: str, status: int = 409):
        super().__init__(message)
        self.code = code
        self.status = status
