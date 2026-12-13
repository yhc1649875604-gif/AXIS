import pytest
from langchain_core.messages import AIMessage
from PIL import Image

from app.core.exceptions import ChatRunError
from app.llm.adapters.provider_adapter import _inspect
from app.conversation.services.agent_output_mapper import normalize_assistant_content_blocks


@pytest.mark.asyncio
async def test_provider_media_worker_limits_images(tmp_path):
    image = tmp_path / "image"
    Image.new("RGB", (320, 200)).save(image, "PNG")
    assert await _inspect(image, "image", "image/png") == ""
    Image.new("RGB", (2100, 2100)).save(image, "PNG")
    with pytest.raises(ChatRunError, match="附件格式"):
        await _inspect(image, "image", "image/png")


@pytest.mark.asyncio
async def test_provider_media_worker_extracts_text_pdf_and_rejects_scans(tmp_path):
    pytest.importorskip("pypdf")
    from pypdf import PdfWriter
    from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

    path = tmp_path / "document.pdf"
    writer = PdfWriter()
    page = writer.add_blank_page(width=300, height=300)
    writer.write(path)
    with pytest.raises(ChatRunError, match="附件格式"):
        await _inspect(path, "file", "application/pdf")

    font = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        }
    )
    page[NameObject("/Resources")] = DictionaryObject(
        {
            NameObject("/Font"): DictionaryObject({NameObject("/F1"): font}),
        }
    )
    content = DecodedStreamObject()
    content.set_data(b"BT /F1 12 Tf 12 90 Td (SYNTHETIC CODE 6481) Tj ET")
    page[NameObject("/Contents")] = writer._add_object(content)
    writer.write(path)
    assert (
        await _inspect(path, "file", "application/pdf")
        == "[第 1 页]\nSYNTHETIC CODE 6481"
    )


def test_provider_output_excludes_reasoning_and_rejects_media():
    assert normalize_assistant_content_blocks(
        AIMessage(
            "<think>内部推理</think>可见结果",
        )
    ) == [{"type": "text", "text": "可见结果"}]
    with pytest.raises(ValueError, match="未经启用"):
        normalize_assistant_content_blocks(
            AIMessage(
                content=[
                    {"type": "text", "text": "已生成"},
                    {"type": "image", "url": "https://synthetic.invalid/ephemeral.png"},
                ]
            )
        )
