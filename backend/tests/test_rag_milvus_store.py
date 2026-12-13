import re
from copy import deepcopy
from uuid import uuid4

import pytest

from app.core.rag_settings import COLLECTION_NAME
from app.rag.runtime.identity import DocumentScope, RagDataError, RagUnavailable, digest
from app.rag.repositories.milvus_store import (
    MilvusRepository,
    VectorRow,
    build_indexes,
    build_schema,
)
from app.rag.runtime.environment import FIELDS, verify_schema, verify_schema_descriptions


def make_row(scope, *, chunk_id="a" * 64):
    ids = [
        str(scope.knowledge_base_id),
        str(scope.document_id),
        str(scope.document_version_id),
    ]
    return VectorRow(
        id=digest([*ids, chunk_id]),
        chunk_id=chunk_id,
        knowledge_base_id=ids[0],
        document_id=ids[1],
        document_version_id=ids[2],
        parent_chunk_id=None,
        chunk_content="员工制度与财务复核",
        parent_content=None,
        chunk_type="text",
        source_object_id=None,
        dense_vector=(1.0,) + (0.0,) * 1023,
        sparse_vector={2: 0.25, 50: 0.5},
        oss_object_key=None,
        source_spans={
            "chunk": (
                {
                    "element_id": "e1",
                    "precision": "element",
                    "sheet": "中文报销",
                    "cell_range": "A2:B3",
                },
            ),
        },
        created_at=1795540000123,
        context_text=None,
    )


def test_frozen_schema_and_actual_pymilvus_row_serialization():
    from pymilvus.client.prepare import Prepare

    schema = build_schema().to_dict()
    indexes = [index.to_dict() for index in build_indexes()]
    schema["collection_name"] = COLLECTION_NAME
    verify_schema(schema, indexes)
    verify_schema_descriptions(schema)
    missing_description = deepcopy(schema)
    missing_description["fields"][0]["description"] = ""
    with pytest.raises(RagUnavailable, match="descriptions_mismatch"):
        verify_schema_descriptions(missing_description)
    # 既有集合的兼容校验和本轮验收快照继续使用结构与索引匹配。
    verify_schema(missing_description, indexes)
    assert not schema["auto_id"] and not schema["enable_dynamic_field"]
    assert len(schema["fields"]) == len(FIELDS) == 16 and len(indexes) == 5
    broken = deepcopy(schema)
    broken["enable_dynamic_field"] = True
    with pytest.raises(RagUnavailable):
        verify_schema(broken, indexes)
    broken_indexes = deepcopy(indexes)
    broken_indexes[0]["nlist"] = 256
    with pytest.raises(RagUnavailable):
        verify_schema(schema, broken_indexes)

    row = make_row(DocumentScope(uuid4(), uuid4(), uuid4()))
    request = Prepare.row_upsert_param(
        collection_name=COLLECTION_NAME,
        entities=[row.model_dump(mode="python")],
        partition_name="",
        fields_info=schema["fields"],
    )
    assert set(field.field_name for field in request.fields_data) == {
        field[0] for field in FIELDS
    }
    by_field = {field.field_name: field for field in request.fields_data}
    assert by_field["sparse_vector"].vectors.sparse_float_vector.contents
    assert "中文报销".encode() in by_field["source_spans"].scalars.json_data.data[0]


class InMemoryMilvus:
    def __init__(self, rows):
        self.rows = {row.id: row.model_dump(mode="python") for row in rows}

    async def query(self, **kwargs):
        assert kwargs["collection_name"] == COLLECTION_NAME
        assert kwargs["consistency_level"] == "Strong"
        pairs = re.findall(r'(\w+) == "([^"]+)"', kwargs["filter"])
        assert [key for key, _ in pairs] == [
            "knowledge_base_id",
            "document_id",
            "document_version_id",
        ]
        apply = [
            row
            for row in self.rows.values()
            if all(row[key] == val for key, val in pairs)
        ]
        if kwargs["output_fields"] == ["count(*)"]:
            return [{"count(*)": len(apply)}]
        bounded = (
            apply
            if "id in" not in kwargs["filter"]
            else [row for row in apply if f'"{row["id"]}"' in kwargs["filter"]]
        )
        return bounded[: kwargs["limit"]]


@pytest.mark.asyncio
async def test_current_write_readback_checks_receipt_identity_and_version_count():
    scope = DocumentScope(uuid4(), uuid4(), uuid4())
    original = make_row(scope)
    other = make_row(
        DocumentScope(uuid4(), scope.document_id, scope.document_version_id)
    )

    class Writer(InMemoryMilvus):
        fault = None

        async def upsert(self, *, collection_name, data, **_options):
            assert collection_name == COLLECTION_NAME
            for row in data:
                record = deepcopy(row)
                if self.fault == "changed":
                    record["chunk_id"] = "c" * 64
                if self.fault != "missing":
                    self.rows[row["id"]] = record
            return {"upsert_count": len(data), "ids": [r["id"] for r in data]}

    store = Writer([other])
    repo = MilvusRepository(store, timeout=1, page_size=1)
    await repo.write_batch(scope, [original])
    await repo.verify_count(scope, 1)
    store.fault = "changed"
    with pytest.raises(RagDataError, match="身份不符"):
        await repo.write_batch(scope, [original])
    store.rows.pop(original.id)
    store.fault = "missing"
    with pytest.raises(RagDataError, match="强读"):
        await repo.write_batch(scope, [original])
    extra = make_row(scope, chunk_id="b" * 64)
    store.rows.update(
        {row.id: row.model_dump(mode="python") for row in (original, extra)}
    )
    with pytest.raises(RagDataError, match="版本范围行数"):
        await repo.verify_count(scope, 1)
