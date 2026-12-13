import asyncio
import logging
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from app.core.rag_settings import COLLECTION_NAME, RagSettings
from app.rag.runtime.identity import (
    CollectionIdentity,
    EmbeddingManifest,
    RagUnavailable,
    RerankerManifest,
    digest,
    load_manifest,
)

logger = logging.getLogger(__name__)
# 每条为名称、类型、容量键值、可空。启动只核验既有集合，创建脚本由 R10 管理。
FIELDS = (
    ("id", "VARCHAR", ("max_length", 64), False),
    ("chunk_id", "VARCHAR", ("max_length", 64), False),
    ("knowledge_base_id", "VARCHAR", ("max_length", 36), False),
    ("document_id", "VARCHAR", ("max_length", 36), False),
    ("document_version_id", "VARCHAR", ("max_length", 36), False),
    ("parent_chunk_id", "VARCHAR", ("max_length", 64), True),
    ("chunk_content", "VARCHAR", ("max_length", 65535), False),
    ("parent_content", "VARCHAR", ("max_length", 65535), True),
    ("chunk_type", "VARCHAR", ("max_length", 32), False),
    ("source_object_id", "VARCHAR", ("max_length", 256), True),
    ("dense_vector", "FLOAT_VECTOR", ("dim", 1024), False),
    ("sparse_vector", "SPARSE_FLOAT_VECTOR", None, False),
    ("oss_object_key", "VARCHAR", ("max_length", 1024), True),
    ("source_spans", "JSON", None, False),
    ("created_at", "INT64", None, False),
    ("context_text", "VARCHAR", ("max_length", 65535), True),
)
INDEXES = {
    "dense_vector": ("IVF_FLAT", "IP"),
    "sparse_vector": ("SPARSE_INVERTED_INDEX", "IP"),
    "knowledge_base_id": ("INVERTED", None),
    "document_id": ("INVERTED", None),
    "document_version_id": ("INVERTED", None),
}
COLLECTION_DESCRIPTION = "保存知识库文档版本的检索块、稠密和稀疏向量及来源定位。可检索范围由 PostgreSQL 按当前发布版本和用户权限判定。"
FIELD_DESCRIPTIONS = {
    "id": "物理主键；知识库、文档、版本及逻辑块标识组成的规范 JSON 数组的 SHA-256 小写十六进制摘要。",
    "chunk_id": "分块阶段生成的逻辑块标识；随固定候选交接，用于来源与幂等对账。",
    "knowledge_base_id": "所属知识库的 UUID；与 PostgreSQL 授权范围共同过滤。",
    "document_id": "所属业务文档的 UUID；与知识库、版本标识共同限定检索和清理范围。",
    "document_version_id": "导入受理固定的技术版本 UUID；仅当前已发布版本可检索。",
    "parent_chunk_id": "可选父块逻辑标识；与父块正文同时存在或同时为空，独立块为空。",
    "chunk_content": "当前检索块正文；非空，保留完整可核验的内容和结构。",
    "parent_content": "可选父块正文快照；需要时由检索回填，与父块标识同有同无。",
    "chunk_type": "块类型；text 正文、list 列表、table 表格、image 图像、code 代码、formula 公式、clause 条款、step 步骤、quote 引用。",
    "source_object_id": "可选的 Canonical 来源对象标识；定位原始表格、图片等对象。",
    "dense_vector": "BGE-M3 的 1024 维 Float32 稠密向量；L2 归一化，以 IP 度量。",
    "sparse_vector": "BGE-M3 的稀疏词项权重；非空，词项 ID 为整数，权重为有限正数，以 IP 度量。",
    "oss_object_key": "可选的已登记内部来源工件路径；用于来源回查，访问仍需核验版本与权限。",
    "source_spans": "来源定位 JSON；chunk、context、parent 分别对应正文、补充、父块。PDF 物理页从 1 起，文本区间使用 Unicode 码点左闭右开。",
    "created_at": "导入受理固定的创建时间；UTC Unix 时间戳，单位毫秒，同版本重试沿用原值。",
    "context_text": "检索块的可选补充上下文；用于说明已核验的适用范围、单位或限定条件，空表示无需补充。",
}


@dataclass(frozen=True)
class RagRuntime:
    status: str
    milvus: object | None = None
    embedding: EmbeddingManifest | None = None
    reranker: RerankerManifest | None = None


def new_milvus_client(config: RagSettings):
    from pymilvus import AsyncMilvusClient

    tls = urlsplit(config.milvus_uri or "").scheme == "https"
    options = {}
    if tls:
        # SDK 按地址和令牌复用连接，TLS 客户端使用独立通道保证按当前信任配置握手。
        options["dedicated"] = True
    if ca_file := config.milvus_tls_ca_file:
        if not tls:
            raise RagUnavailable("milvus_tls_requires_https")
        if not ca_file.is_absolute() or not ca_file.is_file():
            raise RagUnavailable("milvus_tls_ca_unavailable")
        # SDK 以此 PEM 作为服务端信任根，服务端身份仍按 URI 主机校验。
        options["server_pem_path"] = str(ca_file)

    return AsyncMilvusClient(
        uri=config.milvus_uri,
        db_name=config.milvus_database,
        token=config.milvus_token.get_secret_value() if config.milvus_token else "",
        timeout=config.timeout_seconds,
        **options,
    )


def verify_schema(description: dict, indexes: list[dict]) -> None:
    from pymilvus import DataType

    if (
        description.get("collection_name") != COLLECTION_NAME
        or description.get("auto_id") is not False
        or description.get("enable_dynamic_field") is not False
        or description.get("functions")
        or description.get("struct_array_fields")
    ):
        raise RagUnavailable("milvus_schema_mismatch")
    fields = description["fields"]
    actual = {field["name"]: field for field in fields}
    if len(fields) != len(FIELDS) or set(actual) != {row[0] for row in FIELDS}:
        raise RagUnavailable("milvus_schema_mismatch")
    for name, dtype, capacity, nullable in FIELDS:
        field = actual[name]
        if (
            field["type"] != DataType[dtype]
            or field.get("nullable", False) != nullable
            or field.get("is_primary", False) != (name == "id")
            or field.get("default_value") is not None
            or any(
                field.get(key)
                for key in (
                    "auto_id",
                    "is_dynamic",
                    "is_partition_key",
                    "is_clustering_key",
                    "is_function_output",
                )
            )
        ):
            raise RagUnavailable("milvus_schema_mismatch")
        if capacity is not None:
            key, value = capacity
            if str(field.get("params", {}).get(key)) != str(value):
                raise RagUnavailable("milvus_schema_mismatch")
    if (
        len(indexes) != len(INDEXES)
        or {
            row["field_name"]: (row["index_type"], row.get("metric_type") or None)
            for row in indexes
        }
        != INDEXES
    ):
        raise RagUnavailable("milvus_indexes_mismatch")
    dense = next(index for index in indexes if index["field_name"] == "dense_vector")
    if str(dense.get("nlist")) != "128":
        raise RagUnavailable("milvus_indexes_mismatch")


def verify_schema_descriptions(description: dict) -> None:
    if (
        description.get("description") != COLLECTION_DESCRIPTION
        or {field["name"]: field.get("description") for field in description["fields"]}
        != FIELD_DESCRIPTIONS
    ):
        raise RagUnavailable("milvus_schema_descriptions_mismatch")


async def verify_milvus(
    client, config: RagSettings, expected: CollectionIdentity
) -> None:
    async with asyncio.timeout(config.timeout_seconds):
        if not await client.has_collection(
            COLLECTION_NAME, timeout=config.timeout_seconds
        ):
            raise RagUnavailable("milvus_collection_missing")
        description = await client.describe_collection(
            COLLECTION_NAME, timeout=config.timeout_seconds
        )
        # 同名或同 Schema 都不足以证明集合身份，必须匹配部署固定的实际集合。
        if (
            description["collection_id"] != expected.collection_id
            or description["created_timestamp"] != expected.created_timestamp
        ):
            raise RagUnavailable("milvus_collection_identity_mismatch")
        names = await client.list_indexes(
            COLLECTION_NAME, timeout=config.timeout_seconds
        )
        if len(names) != len(INDEXES):
            raise RagUnavailable("milvus_indexes_mismatch")
        indexes = [
            await client.describe_index(
                COLLECTION_NAME, name, timeout=config.timeout_seconds
            )
            for name in names
        ]
        verify_schema(description, indexes)


async def _close_milvus(client, timeout: float) -> None:
    try:
        async with asyncio.timeout(timeout):
            await client.close()
    except Exception:
        logger.warning("rag_milvus_close_failed")


@asynccontextmanager
async def open_rag_runtime(config: RagSettings, root: Path):
    if config.mode == "disabled":
        yield RagRuntime("disabled")
        return

    client = None
    try:
        try:
            embedding = load_manifest(
                config.embedding_manifest, EmbeddingManifest, root
            )
            reranker = load_manifest(config.reranker_manifest, RerankerManifest, root)
            if not config.milvus_uri or not config.milvus_database:
                raise RagUnavailable("milvus_target_missing")
            if (
                embedding.collection.endpoint_sha256 != digest(config.milvus_uri)
                or embedding.collection.database != config.milvus_database
            ):
                raise RagUnavailable("milvus_target_mismatch")
            client = new_milvus_client(config)
            await verify_milvus(client, config, embedding.collection)
            runtime = RagRuntime("metadata_verified", client, embedding, reranker)
        except Exception as error:
            if client is not None:
                await _close_milvus(client, config.timeout_seconds)
                client = None
            # 外部 SDK 异常可能包含 URI 或凭据。关闭 RAG，保留现有聊天与上传。
            if isinstance(error, RagUnavailable):
                reason = str(error)
            elif isinstance(error, ImportError):
                reason = "milvus_sdk_missing"
            else:
                reason = "milvus_probe_failed"
            logger.warning("rag_unavailable reason=%s", reason)
            runtime = RagRuntime(reason)
        yield runtime
    finally:
        if client is not None:
            await _close_milvus(client, config.timeout_seconds)
