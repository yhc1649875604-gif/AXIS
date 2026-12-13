from typing import Annotated

from fastapi import Depends, Request

from app.llm.services.model_registry import ModelRegistry


def get_model_registry(request: Request) -> ModelRegistry:
    return request.app.state.model_registry


ModelRegistryDep = Annotated[
    ModelRegistry,
    Depends(get_model_registry),
]
