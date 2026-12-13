"""Start the document import worker for its configured database."""

import asyncio
import logging
import signal
from functools import partial
from pathlib import Path

from app.assets.clients.asset_oss_reader import rag_source_reader
from app.core.asset_policy import RAG_UPLOAD_RULES
from app.core.config import BASE_DIR, settings
from app.db.session import Async_session, async_engine
from app.rag.chunking.strategy import ChunkConfig, Chunker
from app.rag.runtime.deployment import development_target
from app.rag.runtime.identity import RagUnavailable, bound_tokenizer
from app.rag.repositories.milvus_store import MilvusRepository
from app.rag.parsing.isolated import run_isolated_parser
from app.rag.runtime.pipeline import run_import_pipeline
from app.rag.runtime.retrieval_ipc import OnlineModelCalls
from app.rag.runtime.environment import open_rag_runtime
from app.assets.services.asset_verification_service import AssetVerificationService
from app.rag.workers.rag_worker import (
    poll_import_once,
    run_import_worker,
)

ROOT = BASE_DIR
ISOLATOR = (
    "/usr/bin/sandbox-exec",
    "-p",
    "(version 1) (allow default) (deny network*)",
)


def build_chunker(runtime, embed, pair):
    rerank = runtime.reranker.budget()
    limit = runtime.embedding.document_limit
    return Chunker(
        ChunkConfig(
            strategy_version="canonical-structure-v1-r15-table",
            structural_limit=limit,
            embedding_limit=limit,
            pair_limit=rerank.pair_limit,
            query_reserved=rerank.query_limit,
            shard_count_limit=4,
            shard_token_limit=8192,
        ),
        embed,
        pair,
    )


async def parse_source(parser, source, task, *, seconds=100):
    return await run_isolated_parser(
        source,
        task,
        python=ROOT / parser.python,
        models=ROOT / parser.models,
        config_version=parser.config_version,
        wall_seconds=seconds,
        cpu_seconds=80,
        rss_bytes=4 * 1024**3,
        os_isolator=ISOLATOR,
    )


async def serve_imports(config, runtime, embed_path, stop):
    embed = await asyncio.to_thread(
        bound_tokenizer, ROOT / embed_path, runtime.embedding
    )
    pair = await asyncio.to_thread(
        bound_tokenizer, ROOT / config.reranker_path, runtime.reranker
    )
    milvus = MilvusRepository(
        runtime.milvus,
        timeout=15,
    )
    socket = OnlineModelCalls(
        config.model_socket,
        config.embedding_manifest.sha256,
        config.reranker_manifest.sha256,
    )
    job = partial(
        run_import_pipeline,
        assets=AssetVerificationService(
            session_factory=Async_session,
            lock_engine=async_engine,
            reader=rag_source_reader(),
        ),
        parser=partial(parse_source, config.import_parser),
        chunker=build_chunker(runtime, embed, pair),
        milvus=milvus,
        embed=socket.embed_documents,
        source_bucket=settings.oss_bucket,
        allowed_types=RAG_UPLOAD_RULES.keys(),
    )
    await run_import_worker(
        partial(
            poll_import_once,
            Async_session,
            async_engine,
            job,
            milvus,
            settings.oss_bucket,
            RAG_UPLOAD_RULES.keys(),
        ),
        stop,
        poll_seconds=1,
    )


async def main():
    config = settings.rag
    embed_path = config.embedding_path or settings.bge_m3_model_path
    if (
        not development_target(settings)
        or not all(
            (
                config.import_parser,
                embed_path,
                config.reranker_path,
                config.model_socket,
            )
        )
        or not Path(ISOLATOR[0]).is_file()
        or not config.model_socket.is_socket()
    ):
        raise RagUnavailable("import_worker_not_configured")
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    try:
        async with open_rag_runtime(config, ROOT) as runtime:
            if runtime.status != "metadata_verified":
                raise RagUnavailable("import_milvus_unavailable")
            await serve_imports(config, runtime, embed_path, stop)
    finally:
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.remove_signal_handler(sig)
        await async_engine.dispose()


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s"
    )
    asyncio.run(main())
