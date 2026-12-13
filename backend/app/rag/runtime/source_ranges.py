import re

from app.rag.runtime.identity import RagDataError

_CELL = re.compile(r"\$?([A-Z]{1,3})\$?([1-9][0-9]{0,6})")


def _cell_coordinates(address):
    match = _CELL.fullmatch(address)
    if match is None:
        raise RagDataError("来源单元格坐标非法")
    column = 0
    for char in match[1]:
        column = column * 26 + ord(char) - ord("A") + 1
    row = int(match[2])
    if column > 16384 or row > 1048576:
        raise RagDataError("来源单元格超出 Excel 物理范围")
    return column, row


def _cell_rectangle(cell_range):
    start, separator, end = cell_range.partition(":")
    if separator and not end:
        raise RagDataError("来源单元格范围不完整")
    x1, y1 = _cell_coordinates(start)
    x2, y2 = _cell_coordinates(end or start)
    if x2 < x1 or y2 < y1:
        raise RagDataError("来源单元格范围倒置")
    return x1, y1, x2, y2


def _contains(witness, requested, text_length):
    # 页码、工作表、坐标精度及未知格式限定必须能在同一条 Canonical 来源核对。
    range_keys = {"text_range", "cell_range", "precision"}
    if any(
        witness.get(key) != requested.get(key)
        for key in (witness.keys() | requested.keys()) - range_keys
    ):
        return False
    precision = requested.get("precision")
    segment = requested.get("text_range")
    if precision == "text_range":
        origin = witness.get("text_range")
        if witness.get("precision") != "text_range" or not isinstance(origin, dict):
            return False
        if not isinstance(segment, dict) or any(
            type(value) is not int
            for value in (
                origin.get("start"),
                origin.get("end"),
                segment.get("start"),
                segment.get("end"),
            )
        ):
            return False
        if (
            not 0
            <= origin["start"]
            <= segment["start"]
            < segment["end"]
            <= origin["end"]
            <= text_length
        ):
            return False
    elif precision != "element" or segment is not None:
        return False
    reference_cells, requested_cells = (
        witness.get("cell_range"),
        requested.get("cell_range"),
    )
    if reference_cells is None or requested_cells is None:
        return reference_cells == requested_cells
    if not isinstance(reference_cells, str) or not isinstance(requested_cells, str):
        return False
    x1, y1, x2, y2 = _cell_rectangle(reference_cells)
    a1, b1, a2, b2 = _cell_rectangle(requested_cells)
    return x1 <= a1 <= a2 <= x2 and y1 <= b1 <= b2 <= y2
