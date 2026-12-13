import asyncio

from app.core.config import BASE_DIR, settings
from app.rag.clients.remote_models import RemoteBgeEncoder, RemoteReranker
from app.rag.runtime.deployment import development_target
from app.rag.runtime.embedding import BgeEncoder
from app.rag.runtime.identity import (
    EmbeddingManifest,
    RagUnavailable,
    RerankerManifest,
    bound_tokenizer,
    load_manifest,
    model_snapshot,
)
from app.rag.runtime.rerank import Reranker
from app.rag.runtime.retrieval_ipc import model_runner
from app.rag.workers.rag_worker import serve_model_worker


async def main():

    root = BASE_DIR
    rag = settings.rag
    if (not development_target(settings)) or not rag.model_socket:
        raise RagUnavailable("rag_model_worker_not_configured")
    embedding_path = rag.embedding_path or settings.bge_m3_model_path
    if not embedding_path or not rag.reranker_path:
        raise RagUnavailable("rag_model_path_missing")

    def build_models():
        embedding = load_manifest(rag.embedding_manifest, EmbeddingManifest, root)
        pair = load_manifest(rag.reranker_manifest, RerankerManifest, root)
        embed_path, pair_path = root / embedding_path, root / rag.reranker_path
        embed_tokenizer = bound_tokenizer(embed_path, embedding)
        pair_tokenizer = bound_tokenizer(pair_path, pair)
        if rag.embedding_api is None:
            if (
                model_snapshot(embed_path, "embedding")
                != embedding.evidence.model_files
            ):
                raise RagUnavailable("rag_model_snapshot_mismatch")
            encoder = BgeEncoder.load_local(
                embed_path,
                tokenizer=embed_tokenizer,
                document_limit=embedding.document_limit,
                query_limit=embedding.query_limit,
                device=embedding.evidence.device,
            )
        else:
            encoder = RemoteBgeEncoder(
                rag.embedding_api,
                embed_tokenizer,
                document_limit=embedding.document_limit,
                query_limit=embedding.query_limit,
                timeout=rag.timeout_seconds,
            )
        if rag.reranker_api is None:
            if model_snapshot(pair_path, "reranker") != pair.evidence.model_files:
                raise RagUnavailable("rag_model_snapshot_mismatch")
            reranker = Reranker.load_local(pair_path, pair, pair_tokenizer)
        else:
            reranker = RemoteReranker(
                rag.reranker_api,
                pair_tokenizer,
                pair.budget(),
                timeout=rag.timeout_seconds,
            )
        return model_runner(
            encoder,
            reranker,
            rag.embedding_manifest.sha256,
            rag.reranker_manifest.sha256,
        )

    await serve_model_worker(rag.model_socket, build_models)


if __name__ == "__main__":
    asyncio.run(main())
