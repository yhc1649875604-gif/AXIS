from pathlib import Path
from wave import open as open_wave

import pytest

from app.core.asset_policy import UPLOAD_RULES
from app.assets.services.asset_validator import InvalidAssetContent, validate_local_file


@pytest.fixture(scope="module")
def samples(tmp_path_factory):
    from PIL import Image
    from pillow_heif import register_heif_opener

    register_heif_opener()
    directory = tmp_path_factory.mktemp("asset-formats")
    files = {
        mime: directory / (mime.replace("/", "-") + rule[0])
        for mime, rule in UPLOAD_RULES.items()
    }
    for mime, encoder in {
        "image/jpeg": "JPEG",
        "image/png": "PNG",
        "image/webp": "WEBP",
        "image/heic": "HEIF",
    }.items():
        Image.new("RGB", (64, 64), "blue").save(files[mime], format=encoder)

    import pikepdf

    with pikepdf.new() as pdf:
        pdf.add_blank_page()
        pdf.save(files["application/pdf"])

    with open_wave(str(files["audio/wav"]), "wb") as audio:
        audio.setparams((1, 2, 44_100, 0, "NONE", "not compressed"))
        audio.writeframes(bytes(8820))

    import av

    for mime, container, encoder in [
        ("audio/mpeg", "mp3", "libmp3lame"),
        ("audio/mp4", "ipod", "aac"),
    ]:
        with av.open(str(files[mime]), mode="w", format=container) as media:
            stream = media.add_stream(encoder, rate=44_100)
            for _ in range(8):
                frame = av.AudioFrame(format="fltp", layout="stereo", samples=1152)
                frame.sample_rate = 44_100
                for plane in frame.planes:
                    plane.update(bytes(plane.buffer_size))
                media.mux(stream.encode(frame))
            media.mux(stream.encode())

    for mime, container in [("video/mp4", "mp4"), ("video/quicktime", "mov")]:
        with av.open(str(files[mime]), mode="w", format=container) as media:
            stream = media.add_stream("mpeg4", rate=24)
            stream.width = stream.height = 64
            stream.pix_fmt = "yuv420p"
            for _ in range(5):
                frame = av.VideoFrame(64, 64, "yuv420p")
                for plane in frame.planes:
                    plane.update(bytes(plane.buffer_size))
                media.mux(stream.encode(frame))
            media.mux(stream.encode())
    return files


@pytest.mark.asyncio
@pytest.mark.parametrize("mime", UPLOAD_RULES)
async def test_valid_format_and_forged_content(samples, tmp_path, mime):
    await validate_local_file(samples[mime], mime)
    forged = tmp_path / "fake"
    forged.write_bytes(b"<html><script>alert(1)</script></html>")
    with pytest.raises(InvalidAssetContent):
        await validate_local_file(forged, mime)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mime",
    [
        "image/png",
        "image/jpeg",
        "image/webp",
        "image/heic",
        "audio/wav",
        "video/mp4",
        "application/pdf",
    ],
)
async def test_truncated_file(samples, tmp_path, mime):
    path = tmp_path / "truncated"
    payload = samples[mime].read_bytes()
    path.write_bytes(payload[: len(payload) // 2])
    with pytest.raises(InvalidAssetContent):
        await validate_local_file(path, mime)


@pytest.mark.asyncio
async def test_audio_and_video_are_not_interchangeable(samples):
    for path, mime in [
        (samples["video/mp4"], "audio/mp4"),
        (samples["audio/mp4"], "video/mp4"),
        (samples["video/quicktime"], "video/mp4"),
        (samples["video/mp4"], "video/quicktime"),
    ]:
        with pytest.raises(InvalidAssetContent):
            await validate_local_file(path, mime)


@pytest.mark.asyncio
async def test_pdf_active_content(tmp_path: Path):
    import pikepdf

    path = tmp_path / "action.pdf"
    with pikepdf.new() as pdf:
        pdf.add_blank_page()
        pdf.Root.OpenAction = pikepdf.Dictionary(
            S=pikepdf.Name.JavaScript, JS="app.alert('test')"
        )
        pdf.save(path)
    with pytest.raises(InvalidAssetContent):
        await validate_local_file(path, "application/pdf")


@pytest.mark.asyncio
async def test_image_pixel_limit(tmp_path: Path):
    from PIL import Image

    path = tmp_path / "oversized.png"
    Image.new("1", (5000, 5000)).save(path)
    with pytest.raises(InvalidAssetContent):
        await validate_local_file(path, "image/png")


@pytest.mark.asyncio
async def test_wave_internal_chunk_length_mismatch(samples, tmp_path):
    payload = bytearray(samples["audio/wav"].read_bytes())
    index = payload.index(b"data") + 4
    payload[index : index + 4] = len(payload).to_bytes(4, "little")
    path = tmp_path / "corrupt.wav"
    path.write_bytes(payload)
    with pytest.raises(InvalidAssetContent):
        await validate_local_file(path, "audio/wav")
