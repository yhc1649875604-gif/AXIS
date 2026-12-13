from collections import defaultdict
from typing import Annotated, Literal
from uuid import UUID

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    FiniteFloat,
    ValidationError,
    model_validator,
)

from app.rag.runtime.identity import DocumentScope, RagDataError
from app.rag.runtime.source_ranges import _cell_rectangle, _contains

Digest = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
Positive = Annotated[int, Field(strict=True, gt=0)]
ElementType = Literal[
    "heading",
    "paragraph",
    "list",
    "table",
    "image",
    "code",
    "formula",
    "clause",
    "step",
    "quote",
    "caption",
]
RelationKind = Literal[
    "heading",
    "caption",
    "explanation",
    "variable_definition",
    "unit",
    "condition",
    "header",
    "note",
    "continues",
]
Scalar = str | int | float | bool | None


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)


class TextRange(Contract):
    start: Annotated[int, Field(strict=True, ge=0)]
    end: Positive

    @model_validator(mode="after")
    def check_bounds(self):
        if self.start >= self.end:
            raise ValueError("来源区间必须左闭右开且非空")
        return self


class SourceSpan(Contract):
    element_id: str
    precision: Literal["text_range", "element"]
    text_range: TextRange | None = None
    page: Positive | None = None
    slide: Positive | None = None
    frame: Positive | None = None
    sheet: str | None = None
    cell_range: str | None = None
    line_start: Positive | None = None
    line_end: Positive | None = None
    bbox: tuple[FiniteFloat, FiniteFloat, FiniteFloat, FiniteFloat] | None = None
    coordinate_system: Literal["pdf_top_left_pt", "image_top_left_px"] | None = None
    native_ref: str | None = None

    @model_validator(mode="after")
    def check_locator(self):
        if (self.precision == "text_range") != (self.text_range is not None):
            raise ValueError("来源粒度与 Unicode 区间冲突")
        if (self.bbox is None) != (self.coordinate_system is None):
            raise ValueError("坐标与坐标系必须成对出现")
        if self.bbox is not None:
            x0, y0, x1, y1 = self.bbox
            if x0 < 0 or y0 < 0 or x1 <= x0 or y1 <= y0:
                raise ValueError("来源坐标超界或倒置")
        if self.coordinate_system == "pdf_top_left_pt" and self.page is None:
            raise ValueError("PDF 坐标必须绑定物理页")
        if self.cell_range is not None:
            if not self.sheet:
                raise ValueError("Excel 单元格范围必须绑定原工作表")
            _cell_rectangle(self.cell_range)
        if (self.line_start is None) != (self.line_end is None) or (
            self.line_start is not None and self.line_start > self.line_end
        ):
            raise ValueError("来源行号范围不完整")
        return self


class TableCell(Contract):
    row: Positive
    column: Positive
    row_span: Positive = 1
    column_span: Positive = 1
    value: Scalar = None
    value_type: str | None = None
    formula: str | None = None
    cached: Scalar = None
    cache_missing: bool = False
    address: str | None = None
    unit: str | None = None


class Table(Contract):
    title: str | None = None
    row_count: Positive
    column_count: Positive
    headers: tuple[str, ...] = ()
    rows: tuple[tuple[Scalar, ...], ...] = ()
    cells: tuple[TableCell, ...] = ()

    @model_validator(mode="after")
    def check_shape(self):
        if self.headers and len(self.headers) != self.column_count:
            raise ValueError("表头宽度与原表不一致")
        if len(self.rows) + bool(self.headers) != self.row_count or any(
            len(row) != self.column_count for row in self.rows
        ):
            raise ValueError("表格行列与原表尺寸不匹配")
        if any(
            cell.row + cell.row_span - 1 > self.row_count
            or cell.column + cell.column_span - 1 > self.column_count
            for cell in self.cells
        ):
            raise ValueError("结构化表格单元格超出原范围")
        return self


class Element(Contract):
    element_id: str
    type: ElementType
    order: Positive
    text: str | None = None
    heading_level: Annotated[int, Field(strict=True, ge=1, le=6)] | None = None
    section_path: tuple[str, ...] = ()
    source_spans: tuple[SourceSpan, ...]
    table: Table | None = None
    image_ref: str | None = None
    ocr_text: str | None = None
    description: str | None = None
    ocr_confidence: Annotated[FiniteFloat, Field(ge=0, le=1)] | None = None
    native_ref: str | None = None
    references: tuple[str, ...] = ()

    @model_validator(mode="after")
    def check_structure(self):
        if not self.element_id or not self.source_spans:
            raise ValueError("元素必须有稳定 ID 和可回查的原始来源")
        if (self.type == "table") != (self.table is not None):
            raise ValueError("表格不得丢失原行列契约")
        if self.type == "heading" and self.heading_level is None:
            raise ValueError("标题缺少层级")
        for span in self.source_spans:
            if span.element_id != self.element_id or (
                span.text_range and span.text_range.end > len(self.text or "")
            ):
                raise ValueError("来源与元素身份或文本区间不匹配")
        return self


class Evidence(Contract):
    kind: Literal["native_structure", "explicit_source", "layout_hint"]
    source_spans: tuple[SourceSpan, ...]
    ref: str | None = None


class Relation(Contract):
    from_element_id: str
    to_element_id: str
    kind: RelationKind
    status: Literal["confirmed", "candidate", "unconfirmed"]
    evidence: tuple[Evidence, ...]


def location_index(elements):
    locations = defaultdict(list)
    for element in elements:
        keys = set()
        for span in element.source_spans:
            for name in ("page", "slide", "frame", "sheet"):
                if (number := getattr(span, name)) is not None:
                    keys.add(f"{name}:{number}")
        for key in sorted(keys):
            locations[key].append(element.element_id)
    return {key: tuple(values) for key, values in locations.items()}


class OcrObservation(Contract):
    page: Positive
    text: str
    bbox: tuple[FiniteFloat, FiniteFloat, FiniteFloat, FiniteFloat]
    confidence: Annotated[FiniteFloat, Field(ge=0, le=1)]
    overlapping_native: tuple[str, ...] = ()


class CanonicalDocument(Contract):
    document_id: UUID
    document_version_id: UUID
    source_asset_id: UUID
    source_sha256: Digest
    source_type: Literal[
        "txt", "markdown", "csv", "tsv", "xlsx", "pdf", "docx", "pptx", "image"
    ]
    parser_name: str
    parser_version: str
    parser_config_version: str
    parser_config_sha256: Digest
    ocr_model_sha256: Digest | None = None
    ocr_observations: tuple[OcrObservation, ...] = ()
    status: Literal["parsed", "needs_review", "failed"]
    elements: tuple[Element, ...] = ()
    element_relations: tuple[Relation, ...] = ()
    warnings: tuple[str, ...] = ()
    element_index: dict[str, int]
    location_index: dict[str, tuple[str, ...]]
    native_artifact_sha256: Digest | None = None

    @model_validator(mode="after")
    def check_structure(self):
        items = {element.element_id: element for element in self.elements}
        if (
            len(items) != len(self.elements)
            or [element.order for element in self.elements]
            != list(range(1, len(items) + 1))
            or self.element_index != {key: i for i, key in enumerate(items)}
            or self.location_index != location_index(self.elements)
        ):
            raise ValueError("Canonical 元素顺序、定位索引或元素 ID 不一致")
        if self.status == "parsed" and not self.elements:
            raise ValueError("空白文档不能通过解析验收")
        if self.status != "parsed" and not self.warnings:
            raise ValueError("解析未准入时必须保留诊断原因")
        links = set()
        for link in self.element_relations:
            source, target = link.from_element_id, link.to_element_id
            key = (source, target, link.kind)
            if (
                source not in items
                or target not in items
                or source == target
                or key in links
            ):
                raise ValueError("结构关系端点无效或重复")
            links.add(key)
            strong = False
            for evidence in link.evidence:
                evidence_ids = set()
                for span in evidence.source_spans:
                    element = items.get(span.element_id)
                    if element is None or not any(
                        _contains(
                            origin.model_dump(mode="json"),
                            span.model_dump(mode="json"),
                            len(element.text or ""),
                        )
                        for origin in element.source_spans
                    ):
                        raise ValueError("结构关联缺少可回放的来源")
                    evidence_ids.add(span.element_id)
                strong |= bool(
                    evidence.kind != "layout_hint"
                    and evidence.ref
                    and {source, target} <= evidence_ids
                )
            if link.status == "confirmed" and not strong:
                raise ValueError("仅有布局或缺少两端可核验证据时不能确认关系")
        return self


def read_canonical(
    payload: bytes,
    scope: DocumentScope,
    source_asset_id: UUID,
    source_sha256: str,
    *,
    require_parsed: bool = True,
):
    try:
        doc = CanonicalDocument.model_validate_json(payload)
        if (
            doc.document_id,
            doc.document_version_id,
            doc.source_asset_id,
            doc.source_sha256,
        ) != (
            scope.document_id,
            scope.document_version_id,
            source_asset_id,
            source_sha256,
        ):
            raise RagDataError("Canonical 工件版本、字节或规范化摘要不匹配")
    except (ValueError, ValidationError):
        raise RagDataError("Canonical 工件格式或来源校验失败") from None
    if require_parsed and doc.status != "parsed":
        raise RagDataError("解析质量状态阻止分块交接")
    return doc
