from pathlib import Path
from types import SimpleNamespace
from zipfile import ZipFile

import pytest

from app.assets.clients.asset_oss_reader import AssetObjectUnsupported
from app.core.asset_policy import MODEL_MEDIA_RULES, RAG_UPLOAD_RULES, UPLOAD_RULES
from app.assets.services.asset_validator import (
    RAG_OPEN_XML,
    InvalidAssetContent,
    validate_local_file,
)
from app.assets.services.asset_verification_service import AssetVerificationService


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mime", "body"),
    [
        ("text/plain", "报销规则\n".encode("gb18030")),
        ("text/markdown", "\ufeff## 条款\n".encode()),
        ("text/csv", "金额,单位\r\n800,元".encode()),
        ("text/tab-separated-values", "金额\t单位\n800\t元".encode()),
    ],
)
async def test_rag_text_formats_validated_in_process(tmp_path, mime, body):
    sample = tmp_path / "object"
    sample.write_bytes(body)
    await validate_local_file(sample, mime)
    sample.write_bytes(b"\x00\xff\x06")
    with pytest.raises(InvalidAssetContent):
        await validate_local_file(sample, mime)


def prepare_office(path: Path, mime: str, extra=None, *, declarations=None):
    entry, content_type, root = RAG_OPEN_XML[mime]
    if declarations is None:
        declarations = f'<Override PartName="/{entry}" ContentType="{content_type}"/>'
    with ZipFile(path, "w") as zip_file:
        zip_file.writestr(
            "[Content_Types].xml",
            f'<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">{declarations}</Types>',
        )
        zip_file.writestr(
            "_rels/.rels",
            f'<Relationships><Relationship Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="{entry}"/></Relationships>',
        )
        zip_file.writestr(entry, f"<{root}/>")
        if extra:
            zip_file.writestr(*extra)


@pytest.mark.asyncio
@pytest.mark.parametrize("mime", RAG_OPEN_XML)
async def test_office_container_matches_mime_and_excludes_active_payloads(
    tmp_path, mime
):
    sample = tmp_path / "object"
    prepare_office(sample, mime)
    await validate_local_file(sample, mime)
    with pytest.raises(InvalidAssetContent):
        await validate_local_file(
            sample, next(item for item in RAG_OPEN_XML if item != mime)
        )
    for extra in (
        ("../escape", "bad"),
        ("word/vbaProject.bin", "bad"),
        (
            "doc/_rels/reader.rels",
            '<Relationships><Relationship TargetMode="External" Type="data"/></Relationships>',
        ),
        ("doc/_rels/reader.rels", '<!DOCTYPE x [<!ENTITY local "ignored">]><x/>'),
    ):
        prepare_office(sample, mime, extra)
        with pytest.raises(InvalidAssetContent):
            await validate_local_file(sample, mime)


@pytest.mark.asyncio
async def test_xlsx_default_declaration_and_override_precedence(tmp_path):
    mime = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    entry, good, _ = RAG_OPEN_XML[mime]
    sample = tmp_path / "book.xlsx"
    default = f'<Default Extension="XML" ContentType="{good}"/>'
    correct = f'<Override PartName="/{entry}" ContentType="{good}"/>'
    incorrect = f'<Override PartName="/{entry}" ContentType="application/xml"/>'
    for declaration in (
        default,
        '<Default Extension="xml" ContentType="application/xml"/>' + correct,
    ):
        prepare_office(sample, mime, declarations=declaration)
        await validate_local_file(sample, mime)
    for declaration in (
        default + incorrect,
        default + default.replace("XML", "xml"),
        correct + incorrect,
        default.replace("XML", "rels"),
    ):
        prepare_office(sample, mime, declarations=declaration)
        with pytest.raises(InvalidAssetContent):
            await validate_local_file(sample, mime)
    prepare_office(sample, mime, ("../escape", "blocked"), declarations=default)
    with pytest.raises(InvalidAssetContent):
        await validate_local_file(sample, mime)


@pytest.mark.asyncio
async def test_tiff_validator_and_unchanged_p3_mime_contract(tmp_path):
    from PIL import Image

    path = tmp_path / "object"
    Image.new("RGB", (6, 7)).save(path, format="TIFF")
    await validate_local_file(path, "image/tiff")
    path.write_bytes(b"not an image")
    with pytest.raises(InvalidAssetContent):
        await validate_local_file(path, "image/tiff")
    assert "image/tiff" not in UPLOAD_RULES
    assert "image/tiff" not in MODEL_MEDIA_RULES["image"][0]
    assert "text/plain" not in UPLOAD_RULES
    assert "text/plain" in RAG_UPLOAD_RULES
    verify = AssetVerificationService(
        session_factory=None,
        lock_engine=None,
        reader=SimpleNamespace(bucket="original"),
    )
    asset = SimpleNamespace(
        user_id=1,
        bucket="original",
        object_key="assets/1/rag/fixture.txt",
        mime_type="text/plain",
        size_bytes=10,
    )
    verify._check_scope(asset)
    asset.object_key = "assets/1/fixture.txt"
    with pytest.raises(AssetObjectUnsupported):
        verify._check_scope(asset)
    asset.object_key = "assets/1/rag/fixture.csv"
    with pytest.raises(AssetObjectUnsupported):
        verify._check_scope(asset)
