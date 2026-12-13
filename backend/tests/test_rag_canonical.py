from hashlib import sha256
from uuid import uuid4

import pytest

from app.rag.runtime.identity import RagDataError
from app.rag.services.import_admission import ImportSource, ParseInput
from app.rag.parsing.canonical import read_canonical
from app.rag.parsing.loader import LoaderRegistry, text_loaders


@pytest.fixture
def registry():
    return LoaderRegistry(text_loaders(), config_version="canonical-text-test-v1")


def source_plan(path, payload, mime, registry):
    path.write_bytes(payload)
    return ParseInput(
        knowledge_base_id=uuid4(),
        document_id=uuid4(),
        document_version_id=uuid4(),
        source=ImportSource(
            id=uuid4(),
            bucket="synthetic",
            object_key="assets/1/rag/test",
            exact_version_id=None,
            etag='"test"',
            size_bytes=len(payload),
            mime_type=mime,
            sha256=sha256(payload).hexdigest(),
        ),
    )


def test_verified_utf16_source_and_temporary_result(tmp_path, registry):
    path = tmp_path / "object"
    text = "  原始𠮷\r\n续行\r\n\r\n另一段"
    plan = source_plan(path, text.encode("utf-16"), "text/plain", registry)
    parsed = registry.parse(path, plan)
    assert parsed.status == "parsed"
    assert [item.text for item in parsed.elements] == ["  原始𠮷\r\n续行\r\n", "另一段"]
    span = parsed.elements[0].source_spans[0]
    assert span.text_range.end == len(parsed.elements[0].text)
    assert (span.line_start, span.line_end) == (1, 2)
    payload = parsed.model_dump_json().encode()
    assert b"knowledge_base_id" not in payload
    assert (
        read_canonical(payload, plan.scope, plan.source.id, plan.source.sha256)
        == parsed
    )
    with pytest.raises(RagDataError):
        read_canonical(payload, plan.scope, uuid4(), plan.source.sha256)


def test_markdown_ast_keeps_structure_without_requesting_references(tmp_path, registry):
    path = tmp_path / "object"
    source = """# 制度

> 保留说明

- 条款一

```python
print('untrusted')
```

| 编号 | 金额 |
| --- | --- |
| 1 | 30 |

![示意图](https://example.invalid/diagram.png)
"""
    plan = source_plan(path, source.encode(), "text/markdown", registry)
    parsed = registry.parse(path, plan)
    assert [item.type for item in parsed.elements] == [
        "heading",
        "quote",
        "list",
        "code",
        "table",
        "paragraph",
    ]
    assert parsed.elements[4].table.headers == ("编号", "金额")
    assert parsed.elements[4].table.rows == (("1", "30"),)
    assert parsed.elements[-1].references == ("https://example.invalid/diagram.png",)
    assert all(item.section_path == ("制度",) for item in parsed.elements)


@pytest.mark.parametrize(
    ("mime", "separator"), [("text/csv", ","), ("text/tab-separated-values", "\t")]
)
def test_delimited_quotes_and_physical_line_range(tmp_path, registry, mime, separator):
    path = tmp_path / "object"
    source = f'编号{separator}内容\r\n1{separator}"第一行\r\n第二行"\r\n'
    plan = source_plan(path, source.encode("gb18030"), mime, registry)
    (actual,) = registry.parse(path, plan).elements
    assert actual.source_spans[0].line_end == 3
    assert actual.table.rows == (("1", "第一行\r\n第二行"),)


def test_parse_failure_cannot_go_to_chunking(tmp_path, registry):
    path = tmp_path / "object"
    plan = source_plan(path, b"a,b\n1,2,3\n", "text/csv", registry)
    failure = registry.parse(path, plan)
    assert failure.status == "failed"
    assert failure.warnings == ("table_shape_mismatch",)
    with pytest.raises(RagDataError):
        read_canonical(
            failure.model_dump_json().encode(),
            plan.scope,
            plan.source.id,
            plan.source.sha256,
        )
    path.write_bytes(b"a,b\n4,5,6\n")
    with pytest.raises(RagDataError):
        registry.parse(path, plan)


def test_markdown_refuses_silently_discarded_extra_table_cell(tmp_path, registry):
    path = tmp_path / "object"
    plan = source_plan(
        path,
        b"| A | B |\n| --- | --- |\n| one | two | important |\n",
        "text/markdown",
        registry,
    )
    parsed = registry.parse(path, plan)
    assert parsed.status == "failed"
    assert parsed.warnings == ("markdown_table_width_loss",)
