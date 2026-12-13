from uuid import UUID

from fastapi import APIRouter, Request, Response

from app.core.config import settings
from app.llm.services.model_registry import ModelRegistry
from app.rag.routers.knowledge_base_controller import (
    CurrentUser,
    Database,
    unavailable,
)
from app.rag.runtime.deployment import development_target, document_import_configured
from app.rag.runtime.worker_ipc import WorkerProtocolError, require_worker_socket
from app.rag.schemas.capabilities import (
    Capability,
    CapabilityReason,
    ModelCapability,
    RagCapabilities,
)
from app.rag.services.knowledge_base_service import (
    KnowledgeBaseUnavailable,
    capability_scope,
)
from app.rag.services.retrieval import SearchBinding

router = APIRouter(prefix="/api/rag", tags=["知识库能力"])


def feature(reason: CapabilityReason | None = None) -> Capability:
    return Capability(available=reason is None, reason_code=reason)


@router.get("/capabilities", response_model=RagCapabilities)
async def capabilities(
    request: Request,
    response: Response,
    user: CurrentUser,
    db: Database,
    knowledge_base_id: UUID | None = None,
):
    response.headers["Cache-Control"] = "no-store"
    available = development_target(settings)
    owned = active = True
    if available and knowledge_base_id is not None:
        # 停用库只给所有者展示恢复入口；不可区分不存在与越权。
        try:
            owned, active = await capability_scope(db, user.id, knowledge_base_id)
        except KnowledgeBaseUnavailable:
            raise unavailable() from None

    profile = settings.rag
    binding = getattr(request.app.state, "rag_search", None)
    retrieval_ready = isinstance(binding, SearchBinding)
    model_registry = getattr(request.app.state, "model_registry", None)
    catalog = (
        model_registry.list_models()
        if isinstance(model_registry, ModelRegistry)
        else []
    )
    # 受理可用仅说明 API 可以接单。真实 Worker 进度仍以文档状态为准。
    management = feature(None if owned else "owner_required")
    import_reason: CapabilityReason | None = None
    if not active:
        import_reason = "knowledge_base_disabled"
    elif not owned:
        import_reason = "owner_required"
    elif not document_import_configured(profile):
        import_reason = "import_unavailable"
    ingest = feature(import_reason)
    retrieval = feature(None if retrieval_ready else "retrieval_unavailable")
    if available and active and retrieval_ready:
        # 刷新时再核验通信入口，不触发推理；实际推理是否成功以本次检索为准。
        try:
            if not profile.model_socket:
                raise WorkerProtocolError("模型服务未配置")
            require_worker_socket(profile.model_socket)
        except (OSError, WorkerProtocolError):
            retrieval = feature("retrieval_worker_unavailable")
    if not active:
        retrieval = feature("knowledge_base_disabled")
    if not available:
        management = ingest = retrieval = feature(
            "rag_disabled" if profile.mode == "disabled" else "rag_not_configured"
        )

    agent = feature(
        retrieval.reason_code or (None if settings.harness_enabled else "agent_unavailable")
    )
    models = []
    for item in catalog:
        reason = agent.reason_code
        if reason is None and not item["supports_rag_context"]:
            reason = "model_incompatible"
        models.append(
            ModelCapability(
                model_id=item["id"],
                rag_compatible=reason is None,
                reason_code=reason,
            )
        )
    return RagCapabilities(
        knowledge_base_management=management,
        document_import=ingest,
        retrieval=retrieval,
        agent_rag=agent,
        models=models,
    )
