from typing import Literal

from pydantic import BaseModel

CapabilityReason = Literal[
    "rag_disabled",
    "rag_not_configured",
    "retrieval_worker_unavailable",
    "owner_required",
    "knowledge_base_disabled",
    "import_unavailable",
    "retrieval_unavailable",
    "agent_unavailable",
    "model_incompatible",
]


class Capability(BaseModel):
    available: bool
    reason_code: CapabilityReason | None


class ModelCapability(BaseModel):
    model_id: str
    rag_compatible: bool
    reason_code: CapabilityReason | None


class RagCapabilities(BaseModel):
    knowledge_base_management: Capability
    document_import: Capability
    retrieval: Capability
    agent_rag: Capability
    models: list[ModelCapability]
