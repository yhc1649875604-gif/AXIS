import re
from datetime import date, time, timedelta
from importlib.metadata import version
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile, ZipFile

from app.rag.parsing.canonical import (
    Element,
    Evidence,
    Relation,
    SourceSpan,
    Table,
    TableCell,
)
from app.rag.parsing.loader import Loader, ParsedContent
from app.rag.parsing.text_loaders import MAX_TABLE_CELLS, ParseRejected
from app.assets.services.asset_validator import _check_office_package, _package_xml

XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
MAX_SHEETS = 64
_NOTE_RANGE = re.compile(
    r"^\s*(\$?[A-Z]{1,3}\$?[1-9]\d{0,6}:\$?[A-Z]{1,3}\$?[1-9]\d{0,6})(?=\s|[：:])"
)


def _scalar(value):
    if value is None or isinstance(value, (str, int, float)):
        return value
    if isinstance(value, (date, time)):
        return value.isoformat()
    if isinstance(value, timedelta):
        return str(value)
    if hasattr(value, "text"):
        return value.text
    raise ParseRejected("unsupported_spreadsheet_cell_type")


def _local_cell(cell, cached, row, column, merge):
    value, formula = _scalar(cell.value), None
    cached_value = None
    if cell.data_type == "f":
        formula = value
        value = None
        cached_value = _scalar(cached.value)
    return TableCell(
        row=row,
        column=column,
        row_span=merge[0],
        column_span=merge[1],
        value=value,
        formula=formula,
        cached=cached_value,
        cache_missing=formula is not None and cached_value is None,
        value_type=cell.data_type,
        address=cell.coordinate if hasattr(cell, "coordinate") else None,
    )


def _parts(sheet):
    from openpyxl.utils.cell import get_column_letter, range_boundaries

    if sheet.tables:
        ranges = [(table.ref, table) for table in sheet.tables.values()]
        return sorted(ranges, key=lambda item: range_boundaries(item[0])[1::-1])
    # 空白行可以分隔连续区域。没有结构化表定义时不把第一行假定为表头。
    regions = []
    first, last, left, right = None, None, None, None
    for i, row in enumerate(sheet.iter_rows(values_only=True), 1):
        columns = [index for index, value in enumerate(row, 1) if value is not None]
        if columns:
            first = i if first is None else first
            last = i
            left = min(left, columns[0]) if left is not None else columns[0]
            right = max(right, columns[-1]) if right is not None else columns[-1]
        elif first is not None:
            regions.append(
                (
                    f"{get_column_letter(left)}{first}:{get_column_letter(right)}{last}",
                    None,
                )
            )
            first, last, left, right = None, None, None, None
    if first is not None:
        regions.append(
            (f"{get_column_letter(left)}{first}:{get_column_letter(right)}{last}", None)
        )
    return regions


def _table_cells(sheet, cached_sheet, area):
    from openpyxl.utils.cell import range_boundaries

    x0, y0, x1, y1 = range_boundaries(area)
    cells, matrix = [], []
    merges = {}
    for merge in sheet.merged_cells.ranges:
        if (
            merge.min_row <= y1
            and merge.max_row >= y0
            and merge.min_col <= x1
            and merge.max_col >= x0
        ):
            if not (
                x0 <= merge.min_col <= merge.max_col <= x1
                and y0 <= merge.min_row <= merge.max_row <= y1
            ):
                raise ParseRejected("spreadsheet_merge_crosses_table_region")
            merges[merge.min_row, merge.min_col] = (
                merge.max_row - merge.min_row + 1,
                merge.max_col - merge.min_col + 1,
            )
    cache_rows = cached_sheet.iter_rows(min_row=y0, max_row=y1, min_col=x0, max_col=x1)
    for row_number, cached_row in enumerate(cache_rows, 1):
        row_values = []
        for column_number, cached in enumerate(cached_row, 1):
            source_y, source_x = y0 + row_number - 1, x0 + column_number - 1
            cell = _local_cell(
                sheet.cell(source_y, source_x),
                cached,
                row_number,
                column_number,
                merges.get((source_y, source_x), (1, 1)),
            )
            cells.append(cell)
            row_values.append(cell.cached if cell.formula else cell.value)
        matrix.append(tuple(row_values))
    return tuple(cells), tuple(matrix)


def _styled_headers(sheet, area):
    """只处理有明确叶表头及连续原生横向合并头的逻辑区域。"""
    from openpyxl.utils.cell import get_column_letter, range_boundaries

    left, top, right, bottom = range_boundaries(area)
    if left == right:
        return None
    paths = [[] for _ in range(left, right + 1)]
    prefix, title = [], None
    for row in range(top, min(top + 4, bottom)):
        cells = [sheet.cell(row, column) for column in range(left, right + 1)]
        values = [cell.value for cell in cells]
        styles = {cell.style_id for cell in cells}
        if (
            len(styles) == 1
            and all(isinstance(v, str) and 0 < len(v.strip()) <= 48 for v in values)
            and len({v.strip() for v in values}) == len(values)
            and all(
                cell.font.bold
                and cell.fill.patternType == "solid"
                and cell.data_type != "f"
                for cell in cells
            )
            and all(
                sheet.cell(row + 1, col).style_id not in styles
                for col in range(left, right + 1)
            )
        ):
            headings = tuple(
                " / ".join([*parent, value])
                for parent, value in zip(paths, values, strict=True)
            )
            data_range = (
                f"{get_column_letter(left)}{row}:{get_column_letter(right)}{bottom}"
            )
            return data_range, headings, title or sheet.title, tuple(prefix)

        merges = sorted(
            (
                item
                for item in sheet.merged_cells.ranges
                if item.min_row == item.max_row == row
            ),
            key=lambda item: item.min_col,
        )
        # 必须无空洞地覆盖整行，禁止把普通邻近说明推断为全表标题。
        covered = [
            col for item in merges for col in range(item.min_col, item.max_col + 1)
        ]
        if covered != list(range(left, right + 1)):
            return None
        for item in merges:
            anchor = sheet.cell(row, item.min_col)
            if (
                not isinstance(anchor.value, str)
                or not anchor.value.strip()
                or anchor.data_type == "f"
                or not anchor.font.bold
            ):
                return None
            prefix.append(str(item))
            if len(merges) == 1 and row == top:
                title = anchor.value
            else:
                for column in range(item.min_col, item.max_col + 1):
                    paths[column - left].append(anchor.value)
    return None


def _sheet_elements(sheet, cached, elements, relations, warnings):
    from openpyxl.utils.cell import range_boundaries

    def append_element(kind, area, *, header_areas=(), **data):
        order = len(elements) + 1
        element_id = f"e{order:06d}"
        source = SourceSpan(
            element_id=element_id,
            precision="element",
            sheet=sheet.title,
            cell_range=area,
        )
        item = Element(
            element_id=element_id,
            type=kind,
            order=order,
            source_spans=(
                source,
                *(
                    source.model_copy(
                        update={
                            "cell_range": header_area,
                            "native_ref": "xlsx:verified_merged_header",
                        }
                    )
                    for header_area in header_areas
                ),
            ),
            **data,
        )
        elements.append(item)
        return item

    areas = _parts(sheet)
    rectangles = [range_boundaries(area) for area, _ in areas]
    tables_by_range = {}
    for i, (area, native_table) in enumerate(areas):
        styled = _styled_headers(sheet, area) if native_table is None else None
        data_range, headers, title, header_areas = styled or (area, (), None, ())
        cells, matrix = _table_cells(sheet, cached, data_range)
        if any(cell.cache_missing for cell in cells):
            warnings.add("spreadsheet_formula_cache_missing")
        if native_table is not None and native_table.headerRowCount not in (0, 1):
            raise ParseRejected("spreadsheet_unsupported_table_header")
        if native_table is not None and native_table.headerRowCount == 1:
            headers = tuple(str(item) if item is not None else "" for item in matrix[0])
            if headers != tuple(column.name for column in native_table.tableColumns):
                raise ParseRejected("spreadsheet_native_header_mismatch")
        table = append_element(
            "table",
            data_range,
            header_areas=header_areas,
            table=Table(
                title=native_table.displayName if native_table is not None else title,
                headers=headers,
                rows=matrix[1:] if headers else matrix,
                row_count=len(matrix),
                column_count=len(matrix[0]),
                cells=cells,
            ),
        )
        tables_by_range[area.upper()] = table
        if headers and native_table is not None:
            x0, y0, x1, _ = rectangles[i]
            from openpyxl.utils.cell import get_column_letter

            reference = f"table:{native_table.displayName}:{area}#header"
            header = append_element(
                "paragraph",
                f"{get_column_letter(x0)}{y0}:{get_column_letter(x1)}{y0}",
                text=" | ".join(headers),
                native_ref=reference,
            )
            relations.append(
                Relation(
                    from_element_id=table.element_id,
                    to_element_id=header.element_id,
                    kind="header",
                    status="confirmed",
                    evidence=(
                        Evidence(
                            kind="native_structure",
                            ref=reference,
                            source_spans=(*table.source_spans, *header.source_spans),
                        ),
                    ),
                )
            )

    if sheet.tables:
        # 结构化表之外的原文仍要保留。位置可核对，但不能凭邻接归给某张表。
        for row in sheet.iter_rows():
            for cell in row:
                if cell.value is not None and not any(
                    x0 <= cell.column <= x1 and y0 <= cell.row <= y1
                    for x0, y0, x1, y1 in rectangles
                ):
                    text = str(_scalar(cell.value))
                    note = append_element("paragraph", cell.coordinate, text=text)
                    direct = _NOTE_RANGE.match(text)
                    target = (
                        tables_by_range.get(direct[1].replace("$", ""))
                        if direct
                        else None
                    )
                    if target is None or cell.data_type == "f":
                        warnings.add("spreadsheet_unassigned_outside_table_content")
                        continue
                    relations.append(
                        Relation(
                            from_element_id=target.element_id,
                            to_element_id=note.element_id,
                            kind="note",
                            status="confirmed",
                            evidence=(
                                Evidence(
                                    kind="explicit_source",
                                    ref=direct[1],
                                    source_spans=(
                                        *target.source_spans,
                                        *note.source_spans,
                                    ),
                                ),
                            ),
                        )
                    )


def _check_expansion_ranges(path):
    from openpyxl.utils.cell import coordinate_to_tuple, range_boundaries

    total = 0
    verified = {}
    with ZipFile(path) as archive:
        for name in archive.namelist():
            if not name.endswith(".xml") or not name.startswith(
                ("xl/worksheets/", "xl/tables/")
            ):
                continue
            document = _package_xml(archive, name, 32 * 1024**2)
            if name.startswith("xl/tables/"):
                x0, y0, x1, y1 = range_boundaries(document.attrib["ref"])
                if not (
                    1 <= x0 <= x1 <= 16384
                    and 1 <= y0 <= y1 <= 1048576
                    and (x1 - x0 + 1) * (y1 - y0 + 1) <= MAX_TABLE_CELLS
                ):
                    raise ParseRejected("spreadsheet_declared_table_budget_exceeded")
                continue
            width, height = 1, 1
            for node in document.iter():
                local_name = node.tag.rsplit("}", 1)[-1]
                if local_name == "mergeCell":
                    x0, y0, column, row = range_boundaries(node.attrib["ref"])
                    if not (1 <= x0 <= column and 1 <= y0 <= row):
                        raise ParseRejected("spreadsheet_merge_coordinates_invalid")
                elif local_name == "c":
                    row, column = coordinate_to_tuple(node.attrib["r"])
                else:
                    continue
                if not (1 <= column <= 16384 and 1 <= row <= 1048576):
                    raise ParseRejected("spreadsheet_cell_coordinates_invalid")
                width, height = max(width, column), max(height, row)
                if total + width * height > MAX_TABLE_CELLS:
                    raise ParseRejected("spreadsheet_xml_cell_budget_exceeded")
            total += width * height
            verified[name] = height, width
    return verified


def load_xlsx(path):
    from openpyxl import load_workbook
    from openpyxl.utils.exceptions import InvalidFileException

    _check_office_package(path, XLSX_MIME)
    try:
        verified = _check_expansion_ranges(path)
    except (KeyError, ParseError, ValueError):
        raise ParseRejected("spreadsheet_source_range_invalid") from None
    # 先流式核对工作表范围。合并格和已命名表经过容量限制后才从完整工作簿读取。
    with path.open("rb") as raw:
        try:
            discovery = load_workbook(raw, read_only=True, keep_links=False)
        except (BadZipFile, InvalidFileException, KeyError, ValueError):
            raise ParseRejected("spreadsheet_invalid_container") from None
        try:
            sizes = []
            for sheet in discovery.worksheets:
                extent = verified.get(sheet._worksheet_path)
                if extent is None:
                    raise ParseRejected("spreadsheet_source_range_invalid")
                # 合法 OOXML 可以省略 dimension。用已检查的 XML 坐标校验，而不是遍历一个无界网格。
                sizes.append(
                    max(sheet.max_row or 0, extent[0])
                    * max(sheet.max_column or 0, extent[1])
                )
            if len(discovery.worksheets) > MAX_SHEETS or sum(sizes) > MAX_TABLE_CELLS:
                raise ParseRejected("spreadsheet_cell_budget_exceeded")
        finally:
            discovery.close()

    with path.open("rb") as raw, path.open("rb") as cached_raw:
        structure = load_workbook(raw, keep_links=False)
        try:
            cached = load_workbook(
                cached_raw, data_only=True, read_only=True, keep_links=False
            )
            try:
                if (
                    sum(
                        sheet.max_row * sheet.max_column
                        for sheet in structure.worksheets
                    )
                    > MAX_TABLE_CELLS
                ):
                    raise ParseRejected("spreadsheet_actual_cell_budget_exceeded")
                elements, relations, warnings = [], [], set()
                for sheet in structure.worksheets:
                    _sheet_elements(
                        sheet, cached[sheet.title], elements, relations, warnings
                    )
            finally:
                cached.close()
        finally:
            structure.close()
    return ParsedContent(
        tuple(elements), tuple(relations), tuple(sorted(warnings)), bool(warnings)
    )


def spreadsheet_loader():
    return Loader(
        "xlsx",
        "openpyxl",
        version("openpyxl"),
        load_xlsx,
        options={
            "max_cells": MAX_TABLE_CELLS,
            "header_projection": "native-or-styled-rectangles-v2",
        },
    )
