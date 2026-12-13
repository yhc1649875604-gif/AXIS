from typing import Annotated

from fastapi import Query, Request
from pydantic import ValidationError

from app.core.exceptions import ChatRunError

RevisionQuery = Annotated[int, Query(ge=1, lt=2**31 - 1)]


async def read_source(request: Request, model, *, limit=16_384):
    # Credentials and uploaded source are excluded from FastAPI's error echoes.
    content = bytearray()
    async for block in request.stream():
        if len(block) + len(content) > limit:
            raise ChatRunError("extension_input_too_large", "扩展配置超出大小限制。", 413)
        content.extend(block)
    try:
        return model.model_validate_json(content)
    except ValidationError:
        raise ChatRunError("extension_input_invalid", "扩展配置字段或参数格式无效。", 422) from None
