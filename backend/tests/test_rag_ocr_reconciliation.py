from app.rag.parsing.canonical import OcrObservation
from app.rag.parsing.docling_loader import _ocr_matches, _ocr_text


def reading(text, bbox=(10, 10, 34, 25)):
    return OcrObservation(page=2, text=text, bbox=bbox, confidence=0.99)


def test_ocr_reconciles_only_with_citable_cell():
    rect = (12, 12, 32, 22)
    cell = (rect, _ocr_text("批次号"), "table", ("table1", 0, 0))
    assert _ocr_matches(reading("批次号"), [cell])
    assert not _ocr_matches(reading("批次号", (10, 26, 34, 41)), [cell])
    assert not _ocr_matches(reading("物料号"), [cell])
    assert not _ocr_matches(reading("批次号"), [cell, (*cell[:3], ("table1", 1, 0))])
    assert not _ocr_matches(
        reading("批次号"), [(rect, "另一字段：批次号", "table", cell[3])]
    )


def test_caption_normalization_has_narrow_scope_and_keeps_location():
    rect = (10, 10, 34, 25)
    witness = (rect, _ocr_text("图 1 · 流转路径"), "caption", "figure-note")
    assert _ocr_matches(reading("图1• 流转路径"), [witness])
    assert not _ocr_matches(reading("图2• 流转路径"), [witness])
    assert not _ocr_matches(reading("图1• 流转路径", (40, 40, 55, 55)), [witness])
    assert not _ocr_matches(reading("图1→流转路径"), [witness])
    assert not _ocr_matches(
        reading("图1•流转路径"), [(*witness[:2], "paragraph", witness[3])]
    )
