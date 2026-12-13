"""限时子进程。只处理已经通过 OSS 完整验证的本地临时文件。"""

import resource
import sys
from pathlib import Path


def pdf_text(path):
    from pypdf import PdfReader

    reader = PdfReader(path, strict=True)
    if reader.is_encrypted or not 1 <= len(reader.pages) <= 10:
        raise ValueError
    output = []
    for number, page in enumerate(reader.pages, 1):
        data = page.get_contents()
        if data is None or len(data.get_data()) > 1_048_576:
            raise ValueError
        text = page.extract_text().strip()
        if text:
            output.append(f"[第 {number} 页]\n{text}")
    encoded = "\n".join(output).encode("utf-8")
    if not encoded or len(encoded) > 3072:
        raise ValueError
    sys.stdout.buffer.write(encoded)


def inspect_media(path, kind, mime):
    if kind == "image":
        from PIL import Image

        with Image.open(path, formats=["JPEG", "PNG", "WEBP"]) as image:
            if (
                image.width * image.height > 4_000_000
                or getattr(image, "n_frames", 1) != 1
            ):
                raise ValueError
        return

    import av

    def deny_external(*args):
        raise ValueError

    container = {"audio/wav": "wav", "audio/mpeg": "mp3", "video/mp4": "mov"}[mime]
    options = {"protocol_whitelist": "", "err_detect": "crccheck+explode"}
    if kind == "video":
        options.update(enable_drefs="0", use_absolute_path="0")
    with (
        Path(path).open("rb") as file,
        av.open(
            file,
            format=container,
            options=options,
            io_open=deny_external,
        ) as media,
    ):
        duration = media.duration
        if (
            not duration
            or not 0 < duration <= (60 if kind == "audio" else 30) * av.time_base
        ):
            raise ValueError
        if kind == "audio":
            if len(media.streams) != 1 or len(media.streams.audio) != 1:
                raise ValueError
            audio = media.streams.audio[0].codec_context
            if (
                audio.name not in {"pcm_s16le", "mp3", "mp3float"}
                or audio.channels not in (1, 2)
                or not 8_000 <= audio.sample_rate <= 48_000
            ):
                raise ValueError
        else:
            if len(media.streams.video) != 1:
                raise ValueError
            video = media.streams.video[0].codec_context
            if video.name != "h264" or not 0 < video.width * video.height <= 2_073_600:
                raise ValueError


if __name__ == "__main__":
    path, kind, mime = sys.argv[1:]
    resource.setrlimit(resource.RLIMIT_CPU, (4, 4))
    if sys.platform == "linux":
        resource.setrlimit(resource.RLIMIT_AS, (768 * 1024**2, 768 * 1024**2))
    if kind == "file":
        pdf_text(path)
    else:
        inspect_media(path, kind, mime)
