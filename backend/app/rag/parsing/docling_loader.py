from collections import defaultdict
from functools import partial
from importlib.metadata import version
from io import BytesIO
from pathlib import Path
from unicodedata import normalize

from app.rag.runtime.identity import digest, file_digest
from app.rag.parsing.canonical import (
    Element,
    Evidence,
    OcrObservation,
    Relation,
    SourceSpan,
    Table,
    TableCell,
    TextRange,
)
from app.rag.parsing.loader import Loader, ParsedContent
from app.rag.parsing.text_loaders import MAX_ELEMENTS, MAX_TABLE_CELLS, ParseRejected
from app.assets.services.asset_validator import MAX_IMAGE_PIXELS, _check_office_package

FORMATS = {
    "pdf": "application/pdf",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
}
MAX_PAGES = 128
MAX_PAGE_AREA_PT = 2_500_000
_CAPTION_SEPARATORS = str.maketrans({"•": "·", "∙": "·", "‧": "·"})


def _ocr_text(value):
    return normalize("NFKC", "".join(value.split()))


def _overlap_fraction(reading, witness):
    x0, y0, x1, y1 = reading
    if x1 <= x0 or y1 <= y0:
        return 0
    a, b, c, d = witness
    width = max(0, min(x1, c) - max(x0, a))
    height = max(0, min(y1, d) - max(y0, b))
    return width * height / ((x1 - x0) * (y1 - y0))


def _ocr_matches(reading, witnesses):
    needle = _ocr_text(reading.text)
    if not needle:
        return False
    # 取原阅读的覆盖比例。跨行的词、同页角落里重名的字段均不能代替真实出处。
    matched_cells = set()
    for box, text, kind, identity in witnesses:
        if _overlap_fraction(reading.bbox, box) < 0.6:
            # 原生文字框通常比 OCR 紧。同字、中心仍在单元格且原生框几乎完整覆盖才可匹配。
            x0, y0, x1, y1 = reading.bbox
            if not (
                kind == "table"
                and needle == text
                and box[0] <= (x0 + x1) / 2 <= box[2]
                and box[1] <= (y0 + y1) / 2 <= box[3]
                and _overlap_fraction(box, reading.bbox) >= 0.8
            ):
                continue
        if kind == "caption":
            if needle.translate(_CAPTION_SEPARATORS) == text.translate(
                _CAPTION_SEPARATORS
            ):
                return True
        elif needle in text:
            if kind != "table":
                return True
            matched_cells.add(identity)
    return len(matched_cells) == 1


def _ocr_witnesses(document, elements, origins):
    witnesses = defaultdict(list)
    for element in elements:
        spans = [
            span for span in element.source_spans if span.page is not None and span.bbox
        ]
        if element.type != "table":
            if element.text:
                for span in spans:
                    witnesses[span.page].append(
                        (
                            span.bbox,
                            _ocr_text(element.text),
                            element.type,
                            element.element_id,
                        )
                    )
            continue
        # Cell 的 bbox 本身没有页号。只有原表确切落在一页时，才能把坐标绑定到该页。
        if len(spans) != 1 or len(element.source_spans) != 1:
            continue
        span = spans[0]
        size = document.pages[span.page].size
        native = origins[element.native_ref]
        for cell in native.data.table_cells:
            if cell.bbox is None or not cell.text.strip():
                continue
            bbox = cell.bbox.to_top_left_origin(size.height)
            if not (
                0 <= bbox.l < bbox.r <= size.width
                and 0 <= bbox.t < bbox.b <= size.height
            ):
                continue
            box = bbox.l, bbox.t, bbox.r, bbox.b
            if _overlap_fraction(box, span.bbox) < 0.6:
                continue
            identity = (
                element.element_id,
                cell.start_row_offset_idx,
                cell.start_col_offset_idx,
            )
            witnesses[span.page].append((box, _ocr_text(cell.text), "table", identity))
    return witnesses


def _sources(item, element_id, document, format_name, text):
    if format_name == "docx":
        return (
            SourceSpan(
                element_id=element_id, precision="element", native_ref=item.self_ref
            ),
        )
    bounds = []
    for native in item.prov:
        page = document.pages.get(native.page_no)
        if page is None:
            raise ParseRejected("docling_missing_physical_page")
        start, end = native.charspan
        # 仅接受已知直接来自 Docling 原始序列且未经重写的 Unicode 区间。
        credible = (
            text
            and getattr(item, "orig", None) == text
            and 0 <= start < end <= len(text)
        )
        text_range = TextRange(start=start, end=end) if credible else None
        position = (
            {"slide": native.page_no}
            if format_name == "pptx"
            else {"page": native.page_no}
        )
        if format_name == "pdf":
            box = native.bbox.to_top_left_origin(page.size.height)
            if (
                0 <= box.l < box.r <= page.size.width
                and 0 <= box.t < box.b <= page.size.height
            ):
                position.update(
                    bbox=(box.l, box.t, box.r, box.b),
                    coordinate_system="pdf_top_left_pt",
                )
        bounds.append(
            SourceSpan(
                element_id=element_id,
                precision="text_range" if text_range else "element",
                text_range=text_range,
                native_ref=item.self_ref,
                **position,
            )
        )
    if not bounds:
        raise ParseRejected("docling_missing_physical_location")
    return tuple(bounds)


def _table(data):
    if not 0 < data.num_rows * data.num_cols <= MAX_TABLE_CELLS:
        raise ParseRejected("docling_table_dimensions_invalid")
    grid = [[None for _ in range(data.num_cols)] for _ in range(data.num_rows)]
    cells = []
    headings = set()
    occupied = set()
    for item in data.table_cells:
        row, col = item.start_row_offset_idx, item.start_col_offset_idx
        if not (
            0 <= row < item.end_row_offset_idx <= data.num_rows
            and 0 <= col < item.end_col_offset_idx <= data.num_cols
            and item.row_span == item.end_row_offset_idx - row
            and item.col_span == item.end_col_offset_idx - col
        ):
            raise ParseRejected("docling_cell_coordinates_invalid")
        merged = {
            (y, x)
            for y in range(row, item.end_row_offset_idx)
            for x in range(col, item.end_col_offset_idx)
        }
        if occupied & merged:
            raise ParseRejected("docling_table_cells_overlap")
        occupied.update(merged)
        grid[row][col] = item.text
        cells.append(
            TableCell(
                row=row + 1,
                column=col + 1,
                row_span=item.row_span,
                column_span=item.col_span,
                value=item.text,
                value_type="text",
            )
        )
        if (
            row == 0
            and item.column_header
            and item.row_span == 1
            and item.col_span == 1
        ):
            headings.add(col)
    headers = tuple(grid[0]) if len(headings) == data.num_cols else ()
    return Table(
        row_count=data.num_rows,
        column_count=data.num_cols,
        headers=headers,
        rows=grid[1:] if headers else grid,
        cells=cells,
    )


def _label(item):
    return {
        "title": "heading",
        "section_header": "heading",
        "text": "paragraph",
        "paragraph": "paragraph",
        "list_item": "list",
        "table": "table",
        "picture": "image",
        "code": "code",
        "formula": "formula",
        "caption": "caption",
        "page_header": "paragraph",
        "page_footer": "paragraph",
        "footnote": "paragraph",
        "reference": "paragraph",
    }.get(item.label.value)


def _elements(document, format_name, models, observed):
    from docling_core.types.doc import ContentLayer

    output = []
    origins = {}
    ocr_engine = None
    headings = {}
    warnings = set()
    for item, _ in document.iterate_items(
        traverse_pictures=True, included_content_layers=set(ContentLayer)
    ):
        if len(output) >= MAX_ELEMENTS:
            raise ParseRejected("element_budget_exceeded")
        kind = _label(item)
        text = getattr(item, "text", None)
        if not kind:
            if not text:
                continue
            warnings.add("docling_unmapped_structure_type")
            kind = "paragraph"
        if kind not in {"table", "image"} and not (text and text.strip()):
            continue
        element_id = f"e{len(output) + 1:06d}"
        data = {}
        if kind == "heading":
            level = getattr(item, "level", 1)
            if not 1 <= level <= 6:
                warnings.add("docling_heading_level_unverified")
                kind = "paragraph"
            else:
                headings = {
                    number: title
                    for number, title in headings.items()
                    if number < level
                }
                headings[level] = text
                data["heading_level"] = level
        elif kind == "table":
            data["table"] = _table(item.data)
        sources = _sources(item, element_id, document, format_name, text)
        if kind == "image":
            data["image_ref"] = item.self_ref
            if format_name == "pdf":
                lines = [
                    (reading.text, reading.confidence)
                    for span in sources
                    if span.bbox is not None
                    for reading in observed.get(span.page, ())
                    if span.bbox[0] <= reading.bbox[0] < reading.bbox[2] <= span.bbox[2]
                    and span.bbox[1]
                    <= reading.bbox[1]
                    < reading.bbox[3]
                    <= span.bbox[3]
                ]
                # PDF OCR 正文已经按 Docling 读序产出。图片锚点保留，OCR 仍可从本页证据核对。
                if not lines:
                    warnings.add("embedded_image_content_quality_unverified")
            else:
                lines, ocr_engine = _office_picture_lines(
                    item, document, models, ocr_engine
                )
                if not lines:
                    warnings.add("embedded_image_content_quality_unverified")
                else:
                    data["ocr_text"] = "\n".join(line[0] for line in lines)
                    data["ocr_confidence"] = min(line[1] for line in lines)
                    if data["ocr_confidence"] < 0.75:
                        warnings.add("embedded_image_ocr_low_confidence")
        origins[item.self_ref] = item
        output.append(
            Element(
                element_id=element_id,
                type=kind,
                order=len(output) + 1,
                text=text,
                section_path=tuple(headings.values()),
                native_ref=item.self_ref,
                source_spans=sources,
                **data,
            )
        )
    by_ref = {element.native_ref: element for element in output}
    relations = []
    for source in output:
        for reference in getattr(origins[source.native_ref], "captions", ()):
            target = by_ref.get(reference.cref)
            if (
                source.type not in {"table", "image"}
                or target is None
                or target.type not in {"caption", "paragraph"}
            ):
                warnings.add("docling_caption_unverified")
                continue
            resolved = reference.resolve(document)
            if (
                resolved.self_ref != target.native_ref
                or getattr(resolved, "text", None) != target.text
            ):
                warnings.add("docling_caption_unverified")
                continue
            relations.append(
                Relation(
                    from_element_id=source.element_id,
                    to_element_id=target.element_id,
                    kind="caption",
                    status="confirmed",
                    evidence=(
                        Evidence(
                            kind="native_structure",
                            ref=f"docling:{source.native_ref}#caption:{target.native_ref}",
                            source_spans=(*source.source_spans, *target.source_spans),
                        ),
                    ),
                )
            )
    if observed:
        witnesses = _ocr_witnesses(document, output, origins)
        if any(
            not _ocr_matches(reading, witnesses[page])
            for page, readings in observed.items()
            for reading in readings
        ):
            warnings.add("ocr_content_not_mapped_to_element")
    return tuple(output), tuple(relations), warnings


def _office_picture_lines(item, document, models, ocr_engine):
    from PIL import ImageOps

    from app.rag.parsing.image_loader import build_rapid_ocr

    if models is None:
        return [], ocr_engine
    image = item.get_image(document)
    if image is None:
        return [], ocr_engine
    if not 0 < image.width * image.height <= MAX_IMAGE_PIXELS:
        raise ParseRejected("embedded_image_pixel_budget_exceeded")
    engine = ocr_engine or build_rapid_ocr(models)
    with ImageOps.exif_transpose(image).convert("RGB") as normalized:
        result = engine(normalized)
    texts, scores = result.txts, result.scores
    if texts is None or scores is None:
        return [], engine
    return [
        (text, float(score)) for text, score in zip(texts, scores, strict=True)
    ], engine


def _document_pipeline(models):
    from docling.datamodel.pipeline_options import (
        AcceleratorDevice,
        AcceleratorOptions,
        OcrMode,
        PdfPipelineOptions,
        RapidOcrOptions,
    )
    from docling.document_converter import PdfFormatOption
    from docling.models.stages.ocr.rapid_ocr_model import RapidOcrModel
    from docling.pipeline.standard_pdf_pipeline import StandardPdfPipeline
    from docling_core.types.doc import BoundingBox, CoordOrigin

    class AuditedRapidOcr(RapidOcrModel):
        def get_ocr_rects(self, page):
            layout = super().get_ocr_rects(page)
            if page.size is None or page._backend is None:
                return layout
            if not any(cell.text.strip() for cell in page.cells):
                return [
                    BoundingBox(
                        l=0,
                        t=0,
                        r=page.size.width,
                        b=page.size.height,
                        coord_origin=CoordOrigin.TOPLEFT,
                    )
                ]
            # 版面模型可能漏掉嵌入图像里的文字。与 PDF 后端的实际图像定位取并集。
            regions = list(page._backend.get_bitmap_rects())
            if len(regions) > 128:
                raise ParseRejected("pdf_bitmap_region_budget_exceeded")
            if not regions:
                return layout
            return self._deduplicate_rects(page.size, [*layout, *regions])[1]

        def post_process_cells(self, ocr_cells, page, conv_res, priority=None):
            if page.size is None:
                raise ParseRejected("docling_page_size_unavailable")
            # 在 SDK 按区域去重前核对文字，冲突时阻止进入分块。
            native_cells = [
                (cell, cell.rect.to_bounding_box().to_top_left_origin(page.size.height))
                for cell in page.cells
                if cell.text.strip()
            ]
            observations = []
            for reading in ocr_cells:
                rect = reading.rect.to_bounding_box().to_top_left_origin(
                    page.size.height
                )
                overlaps = tuple(
                    native.text
                    for native, native_rect in native_cells
                    if rect.overlaps(native_rect)
                )
                if any(
                    _ocr_text(native) != _ocr_text(reading.text) for native in overlaps
                ):
                    conv_res.input._rag_ocr_conflict = True
                observations.append(
                    OcrObservation(
                        page=page.page_no,
                        text=reading.text,
                        bbox=(rect.l, rect.t, rect.r, rect.b),
                        confidence=reading.confidence,
                        overlapping_native=overlaps,
                    )
                )
            if observations:
                if not hasattr(conv_res.input, "_rag_ocr_observations"):
                    conv_res.input._rag_ocr_observations = {}
                conv_res.input._rag_ocr_observations[page.page_no] = tuple(observations)
            if ocr_cells and any(cell.confidence < 0.75 for cell in ocr_cells):
                conv_res.input._rag_low_ocr_confidence = True
            return super().post_process_cells(ocr_cells, page, conv_res, priority)

    class AuditedPdfPipeline(StandardPdfPipeline):
        def _make_ocr_model(self, art_path):
            return AuditedRapidOcr(
                enabled=True,
                artifacts_path=art_path,
                options=self.pipeline_options.ocr_options,
                accelerator_options=self.pipeline_options.accelerator_options,
            )

    opts = RapidOcrOptions(
        lang=["ch"],
        backend="onnxruntime",
        model_size="small",
        text_score=0.5,
        mode=OcrMode.PDF_AWARE_LAYOUT_REGIONS,
        replace_broken_text_layer=True,
        detect_orientation=True,
        use_cls=True,
    )
    pipeline = PdfPipelineOptions(
        artifacts_path=models,
        ocr_options=opts,
        enable_remote_services=False,
        allow_external_plugins=False,
        do_ocr=True,
        do_table_structure=True,
        accelerator_options=AcceleratorOptions(
            device=AcceleratorDevice.CPU, num_threads=2
        ),
    )
    return PdfFormatOption(pipeline_cls=AuditedPdfPipeline, pipeline_options=pipeline)


def _precheck_pdf(path):
    from pypdfium2 import PdfDocument
    from pypdfium2._helpers.misc import PdfiumError

    try:
        with PdfDocument(path) as pdf:
            if not 0 < len(pdf) <= MAX_PAGES:
                raise ParseRejected("pdf_page_budget_exceeded")
            for i in range(len(pdf)):
                width, height = pdf.get_page_size(i)
                if not (
                    0 < width * height <= MAX_PAGE_AREA_PT
                    and max(width, height) <= 2500
                ):
                    raise ParseRejected("pdf_render_budget_exceeded")
    except PdfiumError:
        raise ParseRejected("pdf_damaged_or_encrypted") from None


def load_docling(path, *, format_name, models=None):
    from docling.datamodel.base_models import (
        ConversionStatus,
        DocumentStream,
        InputFormat,
    )
    from docling.document_converter import DocumentConverter

    if format_name == "pdf":
        if models is None:
            raise ParseRejected("pdf_required_offline_models_unavailable")
        _precheck_pdf(path)
    else:
        _check_office_package(path, FORMATS[format_name])
    kind = InputFormat(format_name)
    options = (
        {kind: _document_pipeline(models)}
        if models is not None and format_name == "pdf"
        else {}
    )
    converter = DocumentConverter(allowed_formats=[kind], format_options=options)
    with BytesIO(path.read_bytes()) as stream:
        result = converter.convert(
            DocumentStream(name=f"source.{format_name}", stream=stream),
            max_num_pages=MAX_PAGES,
            max_file_size=50 * 1024**2,
            raises_on_error=False,
        )
    if result.status not in {
        ConversionStatus.SUCCESS,
        ConversionStatus.PARTIAL_SUCCESS,
    }:
        raise ParseRejected("docling_conversion_failed")
    observed = getattr(result.input, "_rag_ocr_observations", {})
    elements, relations, warnings = _elements(
        result.document, format_name, models, observed
    )
    if result.status == ConversionStatus.PARTIAL_SUCCESS or result.errors:
        warnings.add("docling_incomplete_conversion")
    if getattr(result.input, "_rag_ocr_conflict", False):
        warnings.add("ocr_native_text_conflict")
    if getattr(result.input, "_rag_low_ocr_confidence", False):
        warnings.add("ocr_low_confidence")
    if format_name == "pdf":
        supported = {
            span.page
            for item in elements
            if item.type != "image"
            for span in item.source_spans
        }
        if set(result.document.pages) - supported:
            warnings.add("pdf_page_text_unverified")
    return ParsedContent(
        elements,
        relations,
        ocr_observations=tuple(
            item for page in sorted(observed) for item in observed[page]
        ),
        warnings=tuple(sorted(warnings)),
        needs_review=bool(warnings),
    )


def model_files_sha256(models: Path):
    entries = {
        path.relative_to(models).as_posix(): file_digest(path)
        for path in sorted(models.rglob("*"))
        if path.is_file()
        and ".cache" not in path.relative_to(models).parts
        and path.suffix in {".onnx", ".safetensors", ".json", ".pt", ".txt"}
    }
    if not entries or not any(name.startswith("RapidOcr/") for name in entries):
        raise ParseRejected("pdf_required_offline_models_unavailable")
    return digest(entries)


def docling_loaders(models=None):
    packages = {
        name: version(name)
        for name in (
            "docling",
            "docling-core",
            "docling-parse",
            "rapidocr",
            "onnxruntime",
        )
    }
    model_identity = model_files_sha256(models) if models else None
    return {
        FORMATS[kind]: Loader(
            kind,
            "docling",
            packages["docling"],
            partial(
                load_docling,
                format_name=kind,
                models=models,
            ),
            options={
                "dependencies": packages,
                "local_models_sha256": model_identity,
                **(
                    {"ocr_reconciliation": "page-cell-bbox-v2"} if kind == "pdf" else {}
                ),
            },
        )
        for kind in ("docx", "pptx", "pdf")
        if kind != "pdf" or models is not None
    }
