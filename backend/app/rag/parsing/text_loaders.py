import csv
import io
from dataclasses import dataclass

from app.rag.parsing.canonical import Element, SourceSpan, Table, TableCell, TextRange
from app.assets.services.asset_validator import decode_rag_text

MAX_TABLE_CELLS = 100_000
MAX_ELEMENTS = 20_000


class ParseRejected(ValueError):
    """失败码可记录，用户原文只保存在受控解析工件。"""


@dataclass
class SourceBuilder:
    elements: list[Element]

    def add(self, kind, start, end, text=None, *, literal=False, **details):
        if len(self.elements) >= MAX_ELEMENTS:
            raise ParseRejected("element_budget_exceeded")
        order = len(self.elements) + 1
        element_id = f"e{order:06d}"
        precision = "text_range" if literal and text else "element"
        item = Element(
            element_id=element_id,
            type=kind,
            order=order,
            text=text,
            source_spans=(
                SourceSpan(
                    element_id=element_id,
                    precision=precision,
                    text_range=TextRange(start=0, end=len(text))
                    if precision == "text_range"
                    else None,
                    line_start=start,
                    line_end=end,
                ),
            ),
            **details,
        )
        self.elements.append(item)


def load_txt(path):
    lines = decode_rag_text(path.read_bytes()).splitlines(keepends=True)
    builder = SourceBuilder([])
    start = 0
    for i, line in enumerate([*lines, ""], 1):
        if line.strip():
            start = start or i
        elif start:
            # 按原文本保留段内换行和缩进。映射针对最终文本的 Unicode 码点。
            builder.add(
                "paragraph",
                start,
                i - 1,
                "".join(lines[start - 1 : i - 1]),
                literal=True,
            )
            start = 0
    return builder.elements


def _table(headers, rows):
    width = len(headers)
    if not width or any(len(row) != width for row in rows):
        raise ParseRejected("table_shape_mismatch")
    if (1 + len(rows)) * width > MAX_TABLE_CELLS:
        raise ParseRejected("table_budget_exceeded")
    return Table(
        headers=tuple(headers),
        rows=tuple(tuple(row) for row in rows),
        row_count=1 + len(rows),
        column_count=width,
        cells=tuple(
            TableCell(row=i, column=j, value=value, value_type="text")
            for i, row in enumerate((headers, *rows), 1)
            for j, value in enumerate(row, 1)
        ),
    )


def load_delimited(path, *, delimiter):
    source = decode_rag_text(path.read_bytes())
    reader = csv.reader(
        io.StringIO(source, newline=""), delimiter=delimiter, strict=True
    )
    headers = next(reader, None)
    if not headers:
        raise ParseRejected("missing_table_header")
    rows = []
    for row in reader:
        if not row:
            continue
        if len(row) != len(headers):
            raise ParseRejected("table_shape_mismatch")
        if (len(rows) + 2) * len(headers) > MAX_TABLE_CELLS:
            raise ParseRejected("table_budget_exceeded")
        rows.append(row)
    builder = SourceBuilder([])
    builder.add("table", 1, reader.line_num, table=_table(headers, rows))
    return builder.elements


def _markdown_refs(token):
    return tuple(
        value
        for child in token.children or []
        for attr in ("src", "href")
        if child.type in {"image", "link_open"} and (value := child.attrGet(attr))
    )


def load_markdown(path):
    from markdown_it import MarkdownIt
    from markdown_it.rules_block.table import escapedSplit

    source = decode_rag_text(path.read_bytes())
    # 保留引用，解析阶段从不访问 URL 或执行用户 HTML。
    tokens = (
        MarkdownIt("commonmark", {"html": False, "maxNesting": 64})
        .enable("table")
        .parse(source)
    )
    builder = SourceBuilder([])
    source_lines = source.splitlines()
    headings = {}
    containers = []
    active_table = None
    row = None
    for i, token in enumerate(tokens):
        kind = token.type
        section = tuple(headings.values())
        if kind == "table_open":
            active_table = (token.map, [])
        elif kind == "tr_open":
            if active_table[1] and token.map:
                original = source_lines[token.map[0]].strip()
                while original.startswith(">"):
                    original = original[1:].lstrip()
                raw_cells = escapedSplit(original)
                if raw_cells and raw_cells[0] == "":
                    raw_cells.pop(0)
                if raw_cells and raw_cells[-1] == "":
                    raw_cells.pop()
                # CommonMark 会丢弃超出表头的单元格；导入保留完整性，改为显式失败。
                if len(raw_cells) > len(active_table[1][0]):
                    raise ParseRejected("markdown_table_width_loss")
            row = []
        elif kind == "tr_close":
            active_table[1].append(row)
            row = None
        elif kind == "table_close":
            lines, rows = active_table
            builder.add(
                "table",
                lines[0] + 1,
                lines[1],
                table=_table(rows[0], rows[1:]),
                section_path=section,
            )
            active_table = None
        elif active_table is not None:
            if kind == "inline":
                row.append(token.content)
        elif kind == "heading_open":
            level = int(token.tag[1])
            headings = {key: value for key, value in headings.items() if key < level}
            inline = tokens[i + 1]
            headings[level] = inline.content
            builder.add(
                "heading",
                token.map[0] + 1,
                token.map[1],
                inline.content,
                heading_level=level,
                section_path=tuple(headings.values()),
                references=_markdown_refs(inline),
            )
        elif kind in {"list_item_open", "blockquote_open"}:
            containers.append("list" if kind == "list_item_open" else "quote")
        elif kind in {"list_item_close", "blockquote_close"}:
            containers.pop()
        elif kind == "paragraph_open":
            inline = tokens[i + 1]
            builder.add(
                containers[-1] if containers else "paragraph",
                token.map[0] + 1,
                token.map[1],
                inline.content,
                section_path=section,
                references=_markdown_refs(inline),
            )
        elif kind in {"fence", "code_block"}:
            builder.add(
                "code",
                token.map[0] + 1,
                token.map[1],
                token.content,
                section_path=section,
            )
    return builder.elements
