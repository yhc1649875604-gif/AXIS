import hashlib
import json

from app.harness.schemas.chat_request import AgentChatRequest, ScopedAgentChatRequest
from app.rag.schemas.run_scope import RagScope


def build_chat_request_fingerprint(
    request: AgentChatRequest | ScopedAgentChatRequest,
    *,
    model_id: str,
) -> str:
    """生成版本化聊天请求指纹，用于后续幂等校验。"""

    # 不包含 client_request_id：
    # 它是请求身份，不是聊天内容本身。
    request_data = request.model_dump(
        mode="json",
        exclude={"client_request_id", "model_id"},
    )
    if not request_data.get("answer_only"):
        request_data.pop("answer_only", None)  # preserve existing durable request keys
    rag_scope = getattr(request, "rag_scope", None)
    # 模型也属于请求执行内容。
    # 当前只处理已经确定的模型 ID；
    # 后续如有温度等生成参数，也必须纳入指纹。
    payload = {
        "version": 2 if rag_scope is not None else 1,
        "model_id": model_id,
        "request": request_data,
    }

    # sort_keys 保证对象字段排序稳定。
    # 注意：不会改变 Content Blocks 数组的顺序。
    canonical_json = json.dumps(
        payload,
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    )

    # 使用 Python 标准库，不需要安装额外依赖。
    return hashlib.sha256(canonical_json.encode("utf-8")).hexdigest()


def recover_chat_request(*, model_id, request_id, content_blocks, fingerprint, rag_scope=None):
    """Reconstruct the planning mode and the persisted trusted scope."""
    from app.core.exceptions import ChatRunError

    request_type = ScopedAgentChatRequest if rag_scope is not None else AgentChatRequest
    common = {"client_request_id": request_id, "content_blocks": content_blocks}
    if rag_scope is not None:
        common["rag_scope"] = RagScope.model_validate(rag_scope)
    candidates = [request_type(**common, planning_mode=mode) for mode in ("auto", "required")]
    candidates.append(request_type(**common, planning_mode="auto", answer_only=True))
    matches = [item for item in candidates if build_chat_request_fingerprint(item, model_id=model_id) == fingerprint]
    if len(matches) != 1:
        raise ChatRunError("request_conflict", "原请求内容及规划模式无法核验")
    return matches[0]


def with_default_rag_scope(request: AgentChatRequest | ScopedAgentChatRequest) -> ScopedAgentChatRequest:
    if isinstance(request, ScopedAgentChatRequest):
        return request
    return ScopedAgentChatRequest.model_validate({
        **request.model_dump(mode="python"),
        "rag_scope": RagScope(),
    })
