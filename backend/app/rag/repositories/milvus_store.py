import asyncio
import json
from datetime import UTC, datetime
from hashlib import sha256

from pydantic import Field

from app.rag.chunking.contract import ChunkType, SourceGroups
from app.core.rag_settings import COLLECTION_NAME
from app.rag.runtime.embedding import EmbeddingItem
from app.rag.runtime.identity import CollectionIdentity, RagDataError, RagUnavailable, digest
from app.rag.parsing.canonical import Contract, Digest, Positive
from app.rag.runtime.environment import (
    COLLECTION_DESCRIPTION,
    FIELD_DESCRIPTIONS,
    FIELDS,
    INDEXES,
    verify_schema,
    verify_schema_descriptions,
)
from app.rag.runtime.text import make_embedding_text

_SCOPED = ("knowledge_base_id", "document_id", "document_version_id")
_WRITE_IDENTITY = ("id", "chunk_id", *_SCOPED)


_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


class VectorRow(Contract):
    id: Digest
    chunk_id: Digest
    knowledge_base_id: str
    document_id: str
    document_version_id: str
    parent_chunk_id: Digest | None
    chunk_content: str
    parent_content: str | None
    chunk_type: ChunkType
    source_object_id: str | None
    dense_vector: tuple[float, ...] = Field(min_length=1024, max_length=1024)
    sparse_vector: dict[int, float] = Field(min_length=1)
    oss_object_key: str | None
    source_spans: SourceGroups
    created_at: Positive
    context_text: str | None


def _row_fields(chunk, created_at):
    fixed = created_at.astimezone(UTC) - _EPOCH
    created_ms = (
        fixed.days * 86400 + fixed.seconds
    ) * 1000 + fixed.microseconds // 1000
    return {
        "id": chunk.physical_id,
        "chunk_id": chunk.chunk_id,
        "knowledge_base_id": str(chunk.knowledge_base_id),
        "document_id": str(chunk.document_id),
        "document_version_id": str(chunk.document_version_id),
        "parent_chunk_id": chunk.parent_chunk_id,
        "chunk_content": chunk.chunk_content,
        "parent_content": chunk.parent_content,
        "chunk_type": chunk.chunk_type,
        "source_object_id": chunk.source_object_id,
        "oss_object_key": None,
        "source_spans": chunk.source_spans,
        "created_at": created_ms,
        "context_text": chunk.context_text,
    }


async def embed_rows(batch, created_at, invoke, deadline):
    items = []
    for chunk in batch:
        text = make_embedding_text(chunk.chunk_content, chunk.context_text)
        items.append(
            EmbeddingItem(
                chunk.chunk_id,
                chunk.physical_id,
                sha256(text.encode("utf-8")).hexdigest(),
                text,
                chunk.token_count,
            )
        )
    results = await invoke(items, deadline)
    rows = []
    for chunk, item, result in zip(batch, items, results, strict=True):
        if (result.chunk_id, result.physical_id, result.input_sha256) != (
            item.chunk_id,
            item.physical_id,
            item.input_sha256,
        ):
            raise RagDataError("向量输出与分块输入顺序不一致")
        rows.append(
            VectorRow(
                **_row_fields(chunk, created_at),
                dense_vector=result.dense_vector,
                sparse_vector=result.sparse_vector,
            )
        )
    return rows


def build_schema():
    from pymilvus import DataType, MilvusClient

    schema = MilvusClient.create_schema(
        auto_id=False, enable_dynamic_field=False, description=COLLECTION_DESCRIPTION
    )
    for name, dtype, capacity, nullable in FIELDS:
        params = dict((capacity,)) if capacity else {}
        if nullable:
            params["nullable"] = True
        if name == "id":
            params["is_primary"] = True
        schema.add_field(
            name, DataType[dtype], description=FIELD_DESCRIPTIONS[name], **params
        )
    return schema


def build_indexes():
    from pymilvus import MilvusClient

    definition = MilvusClient.prepare_index_params()
    for field, (name, metric) in INDEXES.items():
        options = {}
        if metric:
            options["metric_type"] = metric
        if field == "dense_vector":
            options["params"] = {"nlist": 128}
        index_name = {
            "dense_vector": "dense_index",
            "sparse_vector": "sparse_index",
        }.get(field, f"{field}_index")
        definition.add_index(
            field_name=field, index_name=index_name, index_type=name, **options
        )
    return definition


async def inspect_collection(client, config, *, require_descriptions=False):
    async with asyncio.timeout(config.timeout_seconds):
        if not await client.has_collection(
            COLLECTION_NAME, timeout=config.timeout_seconds
        ):
            raise RagUnavailable("milvus_collection_missing")
        description = await client.describe_collection(
            COLLECTION_NAME, timeout=config.timeout_seconds
        )
        index_names = await client.list_indexes(
            COLLECTION_NAME, timeout=config.timeout_seconds
        )
        if len(index_names) != len(INDEXES):
            raise RagUnavailable("milvus_indexes_mismatch")
        indexes = [
            await client.describe_index(
                COLLECTION_NAME, name, timeout=config.timeout_seconds
            )
            for name in index_names
        ]
        verify_schema(description, indexes)
        if require_descriptions:
            verify_schema_descriptions(description)
        return CollectionIdentity(
            endpoint_sha256=digest(config.milvus_uri),
            database=config.milvus_database,
            collection_id=description["collection_id"],
            created_timestamp=description["created_timestamp"],
        )


async def initialize_new_collection(client, config):
    # 初始化仅独立运维入口使用。既有同名集合保留给审查，从不覆盖或重建。
    async with asyncio.timeout(config.timeout_seconds):
        if await client.has_collection(COLLECTION_NAME, timeout=config.timeout_seconds):
            raise RagUnavailable("milvus_collection_exists_review_required")
        await client.create_collection(
            collection_name=COLLECTION_NAME,
            schema=build_schema(),
            index_params=build_indexes(),
            consistency_level="Strong",
            timeout=config.timeout_seconds,
        )
    return await inspect_collection(client, config, require_descriptions=True)


def _scope_filter(scope):
    # 类型化的受信三元组才进入过滤表达式。没有用户自定义表达式参数。
    return " and ".join(
        f"{name} == {json.dumps(str(getattr(scope, name)))}" for name in _SCOPED
    )


def _check_capacity(row):
    from pymilvus.client.entity_helper import convert_to_json

    for name, kind, capacity, nullable in FIELDS:
        if kind != "VARCHAR":
            continue
        value = getattr(row, name)
        if value is None and nullable:
            continue
        if (
            not isinstance(value, str)
            or not value.strip()
            or len(value.encode("utf-8")) > capacity[1]
        ):
            raise RagDataError("向量写入行的文本字段超出冻结字节容量")
    # 用当前锁定 SDK 的实际序列化函数检查容量，包含中文和跨页来源。
    if len(convert_to_json(row.source_spans.model_dump(mode="json"))) > 61440:
        raise RagDataError("向量写入行的实际 JSON 来源字节超过 60 KiB")


class MilvusRepository:
    def __init__(self, client, *, timeout, page_size=32):
        if not 1 <= page_size <= 128 or timeout <= 0:
            raise ValueError("Milvus 读取页和调用期限须有界")
        self._client = client
        self._timeout = timeout
        self._page_size = page_size

    async def _matched(self, scope, rows):
        result = set()
        base = _scope_filter(scope)
        ordered = tuple(rows)
        for start in range(0, len(ordered), self._page_size):
            subset = ordered[start : start + self._page_size]
            by_id = {row.id: row for row in subset}
            query = f"{base} and id in {json.dumps(tuple(by_id))}"
            async with asyncio.timeout(self._timeout):
                response = await self._client.query(
                    collection_name=COLLECTION_NAME,
                    filter=query,
                    output_fields=list(_WRITE_IDENTITY),
                    consistency_level="Strong",
                    timeout=self._timeout,
                    limit=len(by_id),
                )
            for actual in response:
                physical = actual.get("id")
                if (
                    physical in result
                    or physical not in by_id
                    or any(
                        actual.get(field) != getattr(by_id[physical], field)
                        for field in _WRITE_IDENTITY
                    )
                ):
                    raise RagDataError("Milvus 强读出现重复或身份不符")
                result.add(physical)
        return result

    async def _scope_count(self, scope):
        async with asyncio.timeout(self._timeout):
            result = await self._client.query(
                collection_name=COLLECTION_NAME,
                filter=_scope_filter(scope),
                output_fields=["count(*)"],
                consistency_level="Strong",
                timeout=self._timeout,
            )
        if (
            len(result) != 1
            or type(result[0].get("count(*)")) is not int
            or result[0]["count(*)"] < 0
        ):
            raise RagDataError("Strong 版本范围计数未取得可信结果")
        return result[0]["count(*)"]

    async def write_batch(self, scope, rows):
        ids = {row.id for row in rows}
        if (
            not ids
            or len(ids) != len(rows)
            or any(
                tuple(getattr(row, name) for name in _SCOPED)
                != tuple(str(getattr(scope, name)) for name in _SCOPED)
                for row in rows
            )
        ):
            raise RagDataError("向量批次包含重复或范围不一致的行")
        for row in rows:
            _check_capacity(row)
        async with asyncio.timeout(self._timeout):
            receipt = await self._client.upsert(
                collection_name=COLLECTION_NAME,
                data=[row.model_dump(mode="python") for row in rows],
                timeout=None,
                retry_times=0,
                retry_on_rate_limit=False,
            )
        if (
            receipt.get("upsert_count") != len(rows)
            or set(receipt.get("ids", ())) != ids
        ):
            raise RagDataError("Milvus 写入回执数量或主键不符")
        if await self._matched(scope, rows) != ids:
            raise RagDataError("Milvus 批量写入与强读结果不一致")

    async def verify_count(self, scope, expected):
        if expected <= 0 or await self._scope_count(scope) != expected:
            raise RagDataError("Milvus 版本范围行数与已确认批次不一致")

    async def verify_search_ready(self, scope, witness):
        async with asyncio.timeout(self._timeout):
            state = await self._client.get_load_state(
                COLLECTION_NAME, timeout=self._timeout
            )
            if getattr(state.get("state"), "name", None) != "Loaded":
                raise RagUnavailable("milvus_collection_not_loaded")
            for field, query, options in (
                ("dense_vector", list(witness.dense_vector), {"nprobe": 16}),
                ("sparse_vector", witness.sparse_vector, {"drop_ratio_search": 0.0}),
            ):
                result = await self._client.search(
                    collection_name=COLLECTION_NAME,
                    anns_field=field,
                    data=[query],
                    filter=_scope_filter(scope),
                    limit=1,
                    output_fields=["id"],
                    search_params={"metric_type": "IP", "params": options},
                    consistency_level="Strong",
                    timeout=self._timeout,
                )
                if len(result) != 1 or not result[0]:
                    raise RagUnavailable("milvus_ann_probe_unavailable")

    async def clear_version(self, scope):
        async with asyncio.timeout(self._timeout):
            await self._client.delete(
                collection_name=COLLECTION_NAME,
                filter=_scope_filter(scope),
                timeout=None,
                retry_times=0,
                retry_on_rate_limit=False,
            )
        if await self._scope_count(scope) != 0:
            raise RagDataError("版本物理清理后仍有 Milvus 行")
