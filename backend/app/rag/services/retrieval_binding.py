import asyncio

from app.llm.services.deepseek_tokenizer import DEEPSEEK_TOKENIZER_SHA256, deepseek_token_counter
from app.rag.runtime.identity import (
    RagUnavailable,
    bound_tokenizer,
    digest,
    local_tokenizer,
    tokenizer_identity,
)
from app.rag.services.recall import RecallService
from app.rag.services.retrieval import EvidenceBudget, RetrievalService, SearchBinding
from app.rag.runtime.retrieval_ipc import OnlineModelCalls


async def build_search_binding(sessions, settings, runtime, root):
    group = settings.rag
    profile = group.retrieval_profile
    if profile is None or runtime.status != "metadata_verified":
        return None
    if not group.model_socket or not group.reranker_path:
        raise RagUnavailable("retrieval_model_not_configured")
    embedding_path = group.embedding_path or settings.bge_m3_model_path
    if not embedding_path:
        raise RagUnavailable("retrieval_embedding_path_missing")

    def verify():
        embed = bound_tokenizer(root / embedding_path, runtime.embedding)
        pair = bound_tokenizer(root / group.reranker_path, runtime.reranker)
        if profile.consumer_tokenizer_mode == "deepseek":
            if settings.deepseek_tokenizer_path is None:
                raise RagUnavailable("evidence_consumer_tokenizer_missing")
            actual_count = deepseek_token_counter(settings.deepseek_tokenizer_path)
            expected = DEEPSEEK_TOKENIZER_SHA256
        else:
            consumer = local_tokenizer(root / profile.consumer_tokenizer_path)
            expected = digest(tokenizer_identity(consumer))

            def actual_count(serialized):
                return len(
                    consumer.encode(
                        serialized,
                        add_special_tokens=True,
                        truncation=False,
                        verbose=False,
                    )
                )

        if expected != profile.consumer_tokenizer_sha256:
            raise RagUnavailable("evidence_consumer_tokenizer_mismatch")
        return embed, pair, actual_count

    embed, pair, actual_count = await asyncio.to_thread(verify)

    worker = OnlineModelCalls(
        group.model_socket,
        group.embedding_manifest.sha256,
        group.reranker_manifest.sha256,
    )
    recall = RecallService(
        sessions,
        runtime.milvus,
        query_encoder=worker.query,
        tokenizer=embed,
        query_limit=runtime.embedding.query_limit,
        max_filter_bytes=profile.max_filter_bytes,
    )
    service = RetrievalService(
        sessions,
        runtime.milvus,
        recall,
        rerank_tokenizer=pair,
        rerank_budget=runtime.reranker.budget(),
        scorer=worker.rerank,
        threshold=profile.threshold,
    )
    return SearchBinding(
        service,
        EvidenceBudget(profile.evidence_tokens, profile.evidence_bytes, actual_count),
        profile.request_seconds,
    )
