import zipfile

import pytest

from app.assets.services.asset_validator import InvalidAssetContent, preview_table

EXCEL = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


@pytest.mark.asyncio
async def test_csv_preview_limits_rows_columns_and_long_cells(tmp_path):
    source = tmp_path / "report.csv"
    source.write_text(('a,' * 21 + 'last\n') * 101 + 'b' * 100, encoding='utf-8')
    result = await preview_table(source, "text/csv")
    assert result["truncated"] and len(result["rows"]) == 100
    assert all(len(row) == 20 for row in result["rows"])
    source.write_text('x' * 120, encoding='utf-8')
    assert await preview_table(source, "text/csv") == {"rows": [["x" * 64]], "sheet": "CSV", "truncated": True}


@pytest.mark.asyncio
async def test_xlsx_preview_rejects_expanded_size_before_parsing(tmp_path):
    source = tmp_path / "compressed.xlsx"
    with zipfile.ZipFile(source, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("xl/worksheets/sheet1.xml", b'a' * (8 * 1024**2 + 1))
    with pytest.raises(InvalidAssetContent):
        await preview_table(source, EXCEL)
