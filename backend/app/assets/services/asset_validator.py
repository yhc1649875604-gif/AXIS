"""在独立子进程中对不可信文件做有界的格式与完整性检查。"""

import asyncio
import csv
import io
import json
from itertools import islice
import os
import re
import resource
import signal
import stat
import sys
import zipfile
from pathlib import Path, PurePosixPath
from tempfile import gettempdir
from xml.etree import ElementTree

MiB = 1024 * 1024
IMAGE_FORMATS = {
    "image/jpeg": "JPEG",
    "image/png": "PNG",
    "image/webp": "WEBP",
    "image/heic": "HEIF",
}
MEDIA_FORMATS = {
    "audio/mpeg": "mp3",
    "audio/wav": "wav",
    "audio/mp4": "mov",
    "video/mp4": "mov",
    "video/quicktime": "mov",
}
HEIC_BRANDS = {b"heic", b"heix", b"hevc", b"hevx", b"heim", b"heis", b"hevm", b"hevs"}
MP4_BRANDS = {
    b"isom",
    b"mp41",
    b"mp42",
    b"avc1",
    b"M4V ",
    *(f"iso{i}".encode() for i in range(2, 10)),
}
MAX_IMAGE_PIXELS = 24_000_000
MAX_VIDEO_PIXELS = 3840 * 2160


class InvalidAssetContent(Exception):
    """格式错误、内容损坏或超过已定义的本地策略。"""


class AssetValidatorUnavailable(Exception):
    """解析器缺失、被终止或发生未分类错误。"""


def _bmff_brands(path: Path, *, require_media_boxes: bool = False) -> set[bytes]:
    size = path.stat().st_size
    boxes = set()
    with path.open("rb") as file:
        header = file.read(8)
        length = int.from_bytes(header[:4], "big")
        if header[4:] != b"ftyp" or not 16 <= length <= min(4096, size) or length % 4:
            raise InvalidAssetContent
        payload = file.read(length - 8)
        brands = {payload[:4], *(payload[i : i + 4] for i in range(8, len(payload), 4))}
        if not require_media_boxes:
            return brands

        # 容器头看起来正确也可能截断。逐个核对顶层 box 的边界。
        end = length
        for _ in range(20_000):
            if end == size:
                break
            file.seek(end)
            header = file.read(8)
            if len(header) != 8:
                raise InvalidAssetContent
            length = int.from_bytes(header[:4], "big")
            minimum = 8
            if length == 1:
                length = int.from_bytes(file.read(8), "big")
                minimum = 16
            elif length == 0:
                length = size - end
            if length < minimum or end + length > size:
                raise InvalidAssetContent
            boxes.add(header[4:])
            end += length
        if end != size or not {b"moov", b"mdat"} <= boxes:
            raise InvalidAssetContent
    return brands


def _check_riff(path: Path, form: bytes) -> None:
    size = path.stat().st_size
    with path.open("rb") as file:
        header = file.read(12)
        if (
            header[:4] != b"RIFF"
            or header[8:12] != form
            or int.from_bytes(header[4:8], "little") + 8 != size
        ):
            raise InvalidAssetContent
        # 有些解码器会容忍内部块被截断，额外核对 RIFF 块边界。
        position = 12
        required = set()
        for _ in range(20_000):
            if position == size:
                break
            file.seek(position)
            chunk = file.read(8)
            if len(chunk) != 8:
                raise InvalidAssetContent
            length = int.from_bytes(chunk[4:], "little")
            position += 8 + length + length % 2
            if position > size:
                raise InvalidAssetContent
            if form == b"WAVE" and chunk[:4] in {b"fmt ", b"data"}:
                if chunk[:4] in required or not length:
                    raise InvalidAssetContent
                required.add(chunk[:4])
        if position != size or (form == b"WAVE" and required != {b"fmt ", b"data"}):
            raise InvalidAssetContent


def _check_image(path: Path, mime: str) -> None:
    from PIL import Image, ImageFile

    image_format = IMAGE_FORMATS[mime]
    Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS
    ImageFile.LOAD_TRUNCATED_IMAGES = False
    if mime == "image/heic":
        from pillow_heif import register_heif_opener

        if not (_bmff_brands(path) & HEIC_BRANDS):
            raise InvalidAssetContent
        register_heif_opener()
    elif mime == "image/webp":
        _check_riff(path, b"WEBP")
    else:
        tail = (
            b"\xff\xd9"
            if mime == "image/jpeg"
            else b"\x00\x00\x00\x00IEND\xaeB\x60\x82"
        )
        if path.stat().st_size < len(tail):
            raise InvalidAssetContent
        with path.open("rb") as file:
            file.seek(-len(tail), 2)
            if file.read() != tail:
                raise InvalidAssetContent

    try:
        with path.open("rb") as stream, Image.open(stream, formats=[image_format]) as image:
            if (
                image.width * image.height > MAX_IMAGE_PIXELS
                or getattr(image, "n_frames", 1) != 1
            ):
                raise InvalidAssetContent
            image.verify()
        with path.open("rb") as stream, Image.open(stream, formats=[image_format]) as image:
            image.load()
    except (Image.DecompressionBombError, OSError, SyntaxError, ValueError) as exc:
        raise InvalidAssetContent from exc


def _check_pdf(path: Path) -> None:
    import pikepdf

    with path.open("rb") as file:
        if file.read(5) != b"%PDF-":
            raise InvalidAssetContent
    blocked_keys = {
        "/AA",
        "/AcroForm",
        "/AF",
        "/EF",
        "/EmbeddedFiles",
        "/JavaScript",
        "/JS",
        "/OpenAction",
        "/RichMedia",
        "/XFA",
    }
    blocked_actions = {"/Launch", "/GoToR", "/GoToE", "/ImportData", "/SubmitForm"}
    try:
        with path.open("rb") as stream, pikepdf.open(stream, attempt_recovery=False, suppress_warnings=True) as pdf:
            if (
                pdf.is_encrypted
                or not 1 <= len(pdf.pages) <= 500
                or len(pdf.objects) > 20_000
            ):
                raise InvalidAssetContent
            stack = [pdf.trailer]
            stack.extend(pdf.objects)
            seen = set()
            for _ in range(100_000):
                if not stack:
                    break
                obj = stack.pop()
                if not isinstance(
                    obj, (pikepdf.Dictionary, pikepdf.Stream, pikepdf.Array)
                ):
                    continue
                if obj.is_indirect:
                    if obj.objgen in seen:
                        continue
                    seen.add(obj.objgen)
                if isinstance(obj, pikepdf.Array):
                    stack.extend(obj)
                else:
                    if (
                        blocked_keys.intersection(obj.keys())
                        or str(obj.get("/S")) in blocked_actions
                    ):
                        raise InvalidAssetContent
                    stack.extend(value for _, value in obj.items())
            if stack or pdf.check_pdf_syntax():
                raise InvalidAssetContent
    except pikepdf.PdfError as exc:
        raise InvalidAssetContent from exc


def _check_media(path: Path, mime: str) -> None:
    import av

    container_format = MEDIA_FORMATS[mime]
    video = mime.startswith("video/")
    if container_format == "mov":
        brands = _bmff_brands(path, require_media_boxes=True)
        if mime == "video/quicktime":
            valid_brand = b"qt  " in brands
        else:
            valid_brand = (
                bool(brands & (MP4_BRANDS | {b"M4A "})) and b"qt  " not in brands
            )
        if not valid_brand:
            raise InvalidAssetContent
    elif container_format == "wav":
        _check_riff(path, b"WAVE")

    options = {"protocol_whitelist": "", "err_detect": "crccheck+explode"}
    if container_format == "mov":
        options.update(enable_drefs="0", use_absolute_path="0")

    def deny_secondary_input(url, flags, options):
        raise InvalidAssetContent

    try:
        # 使用文件句柄、限制 demuxer，并关闭 MOV 的外部数据引用。
        with (
            path.open("rb") as file,
            av.open(
                file,
                format=container_format,
                options=options,
                io_open=deny_secondary_input,
            ) as media,
        ):
            streams = tuple(media.streams)
            kinds = [stream.type for stream in streams]
            allowed_kinds = [["video"], ["audio", "video"]] if video else [["audio"]]
            if sorted(kinds) not in allowed_kinds:
                raise InvalidAssetContent
            max_seconds = 900 if video else 3600
            if (
                not media.duration
                or not 0 < media.duration <= max_seconds * av.time_base
            ):
                raise InvalidAssetContent

            decoded = {stream.index: 0 for stream in streams}
            for stream in streams:
                codec = stream.codec_context
                codec.thread_count = 1
                codec.options = {
                    "err_detect": "crccheck+explode",
                    "max_pixels": str(MAX_VIDEO_PIXELS),
                }
                if stream.type == "video":
                    if stream.disposition & av.stream.Disposition.attached_pic:
                        raise InvalidAssetContent
                    if not 0 < codec.width * codec.height <= MAX_VIDEO_PIXELS:
                        raise InvalidAssetContent
                elif not (
                    1 <= codec.channels <= 8 and 0 < codec.sample_rate <= 192_000
                ):
                    raise InvalidAssetContent
                if mime == "audio/mpeg" and codec.name not in {"mp3", "mp3float"}:
                    raise InvalidAssetContent

            for packet in media.demux(streams):
                if packet.is_corrupt:
                    raise InvalidAssetContent
                for frame in packet.decode():
                    if frame.is_corrupt:
                        raise InvalidAssetContent
                    index = packet.stream.index
                    if packet.stream.type == "video":
                        if not 0 < frame.width * frame.height <= MAX_VIDEO_PIXELS:
                            raise InvalidAssetContent
                        decoded[index] += frame.width * frame.height
                        limit = 120_000_000_000
                    else:
                        decoded[index] += frame.samples
                        limit = 192_000 * max_seconds
                    if decoded[index] > limit:
                        raise InvalidAssetContent
            if not all(decoded.values()):
                raise InvalidAssetContent
    except (av.error.InvalidDataError, av.error.EOFError) as exc:
        raise InvalidAssetContent from exc


class SnapshotInput:
    """Read-only inherited descriptor. Every parser open starts at byte zero."""

    def __init__(self, fd):
        self.fd = fd

    def open(self, mode):
        stream = os.fdopen(os.dup(self.fd), mode)
        stream.seek(0)
        return stream

    def stat(self):
        return os.fstat(self.fd)

    def read_bytes(self):
        with self.open("rb") as stream:
            return stream.read()


async def validate_local_file(path: Path, mime: str) -> None:
    path = path.resolve()
    await _validate(str(path), mime, cwd=path.parent)


async def validate_snapshot(stream, mime):
    fd = stream.fileno()
    await _validate(f"fd:{fd}", mime, cwd=gettempdir(), pass_fds=(fd,))


async def _validate(source, mime, *, cwd, pass_fds=()):
    # 子进程只取得只读文件描述符，不继承应用凭证环境。
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-I", str(Path(__file__).resolve()), source, mime,
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
        env={}, cwd=cwd, pass_fds=pass_fds,
    )
    try:
        async with asyncio.timeout(45):
            code = await process.wait()
    except TimeoutError:
        raise AssetValidatorUnavailable from None
    finally:
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
            await process.wait()
    if code == 2:
        raise InvalidAssetContent
    if code != 0:
        raise AssetValidatorUnavailable


RAG_OPEN_XML = {
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": (
        "word/document.xml",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml",
        "document",
    ),
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": (
        "ppt/presentation.xml",
        "application/vnd.openxmlformats-officedocument.presentationml.presentation.main+xml",
        "presentation",
    ),
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": (
        "xl/workbook.xml",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml",
        "workbook",
    ),
}
RAG_TEXT = {"text/plain", "text/markdown", "text/csv", "text/tab-separated-values"}


def _package_xml(archive, name, limit):
    with archive.open(name) as stream:
        data = stream.read(limit + 1)
    markers = data.replace(b"\x00", b"").upper()
    if len(data) > limit or b"<!DOCTYPE" in markers or b"<!ENTITY" in markers:
        raise InvalidAssetContent
    return ElementTree.fromstring(data)


def _office_content_type(types, entry):
    namespace = "{http://schemas.openxmlformats.org/package/2006/content-types}"
    if types.tag != namespace + "Types":
        raise InvalidAssetContent
    overrides, defaults = {}, {}
    for item in types:
        if item.tag == namespace + "Override":
            target, mapping = item.get("PartName"), overrides
            if not target or not target.startswith("/"):
                raise InvalidAssetContent
        elif item.tag == namespace + "Default":
            target, mapping = item.get("Extension"), defaults
            if not target or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", target):
                raise InvalidAssetContent
        else:
            raise InvalidAssetContent
        content_type = item.get("ContentType")
        key = target.casefold()
        if not content_type or key in mapping:
            raise InvalidAssetContent
        mapping[key] = content_type
    return overrides.get("/" + entry.casefold(), defaults.get(entry.rsplit(".", 1)[-1]))


def _check_office_package(path: Path, mime: str) -> None:
    entry, content_type, root_local_name = RAG_OPEN_XML[mime]
    if path.stat().st_size > 50 * MiB:
        raise InvalidAssetContent
    try:
        with path.open("rb") as stream:
            if stream.read(4) != b"PK\x03\x04":
                raise InvalidAssetContent
        with path.open("rb") as stream, zipfile.ZipFile(stream) as archive:
            files = archive.infolist()
            if (
                len(files) > 4096
                or sum(info.file_size for info in files) > 160 * MiB
                or len({info.filename.casefold() for info in files}) != len(files)
            ):
                raise InvalidAssetContent
            for info in files:
                raw_name = info.filename
                name = raw_name.casefold()
                parts = PurePosixPath(raw_name).parts
                # 始终检查容器条目；不解包到文件系统，也不执行宏或嵌入对象。
                if (
                    not parts
                    or raw_name.startswith("/")
                    or "\\" in raw_name
                    or ".." in parts
                    or ":" in raw_name
                    or info.flag_bits & 1
                    or stat.S_ISLNK(info.external_attr >> 16)
                    or info.file_size > 32 * MiB
                    or any(
                        marker in name
                        for marker in (
                            "vbaproject",
                            "/activex/",
                            "/embeddings/",
                            "/externallinks/",
                        )
                    )
                    or name.endswith((".exe", ".js", ".vbs", ".ps1", ".bat"))
                ):
                    raise InvalidAssetContent
                if raw_name.endswith(".rels"):
                    rels = _package_xml(archive, raw_name, 2 * MiB)
                    if any(
                        rel.get("TargetMode", "").lower() == "external"
                        and not rel.get("Type", "").endswith("/hyperlink")
                        for rel in rels
                    ):
                        raise InvalidAssetContent
            types = _package_xml(archive, "[Content_Types].xml", 2 * MiB)
            if _office_content_type(types, entry) != content_type:
                raise InvalidAssetContent
            package = _package_xml(archive, "_rels/.rels", 2 * MiB)
            if not any(
                rel.get("Type", "").endswith("/officeDocument")
                and rel.get("Target", "").lstrip("/") == entry
                for rel in package
            ):
                raise InvalidAssetContent
            root = _package_xml(archive, entry, 32 * MiB)
            if (
                root.tag.rsplit("}", 1)[-1] != root_local_name
                or archive.testzip() is not None
            ):
                raise InvalidAssetContent
    except (
        zipfile.BadZipFile,
        ElementTree.ParseError,
        KeyError,
        RuntimeError,
        NotImplementedError,
        ValueError,
    ):
        raise InvalidAssetContent from None


def decode_rag_text(raw: bytes) -> str:
    if not 0 < len(raw) <= 20 * MiB:
        raise InvalidAssetContent
    try:
        if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
            content = raw.decode("utf-16")
        else:
            try:
                content = raw.decode("utf-8-sig")
            except UnicodeDecodeError:
                content = raw.decode("gb18030")
    except UnicodeError:
        raise InvalidAssetContent from None
    if not content.strip() or any(
        (ord(char) < 32 and char not in "\n\t\r") or 127 <= ord(char) <= 159
        for char in content
    ):
        raise InvalidAssetContent
    return content


def _check_rag_text(path: Path, mime: str) -> None:
    content = decode_rag_text(path.read_bytes())
    if mime in ("text/csv", "text/tab-separated-values"):
        delimiter = "," if mime == "text/csv" else "\t"
        try:
            for _ in csv.reader(
                io.StringIO(content, newline=""), delimiter=delimiter, strict=True
            ):
                pass
        except csv.Error:
            raise InvalidAssetContent from None


def _check_tiff(path: Path) -> None:
    from PIL import Image

    try:
        with path.open("rb") as stream, Image.open(stream, formats=["TIFF"]) as image:
            total_pixels = 0
            for index in range(image.n_frames):
                if index >= 64:
                    raise InvalidAssetContent
                image.seek(index)
                total_pixels += image.width * image.height
                if not 0 < total_pixels <= MAX_IMAGE_PIXELS:
                    raise InvalidAssetContent
                image.load()
    except (OSError, ValueError, Image.DecompressionBombError):
        raise InvalidAssetContent from None


async def preview_table(path: Path, mime: str) -> dict:
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-I", str(Path(__file__).resolve()), str(path), mime, "table",
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL, env={}, cwd=path.parent,
    )
    try:
        async with asyncio.timeout(12):
            try:
                await process.stdout.readexactly(512 * 1024 + 1)
            except asyncio.IncompleteReadError as end:
                code = await process.wait()
                if code == 2:
                    raise InvalidAssetContent
                if code != 0:
                    raise AssetValidatorUnavailable
                return json.loads(end.partial)
            raise InvalidAssetContent
    except (TimeoutError, ValueError):
        raise AssetValidatorUnavailable from None
    finally:
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
            await process.communicate()


def _table(path: Path, mime: str) -> dict:
    if mime == "text/csv":
        if path.stat().st_size > MiB:
            raise InvalidAssetContent
        with path.open(encoding="utf-8-sig", newline="") as stream:
            return _table_rows(csv.reader(stream), "CSV")
    if mime != "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet":
        raise InvalidAssetContent
    with zipfile.ZipFile(path) as book:
        entries = book.infolist()
        if len(entries) > 512 or sum(part.file_size for part in entries) > 8 * MiB:
            raise InvalidAssetContent
        for part in entries:
            if part.filename.lower().endswith((".xml", ".rels")):
                # Reject XML entities before handing the package to the library.
                with book.open(part) as stream:
                    xml = stream.read(8 * MiB + 1).replace(b"\x00", b"").upper()
                if len(xml) > 8 * MiB or b"<!DOCTYPE" in xml or b"<!ENTITY" in xml:
                    raise InvalidAssetContent
    _check_office_package(path, mime)
    from openpyxl import load_workbook

    with path.open("rb") as stream:
        workbook = load_workbook(stream, read_only=True, data_only=True, keep_links=False)
        try:
            sheet = workbook.worksheets[0]
            table = _table_rows(sheet.iter_rows(max_row=101, max_col=21, values_only=True), sheet.title)
            table["truncated"] |= len(workbook.worksheets) > 1 or (sheet.max_column or 0) > 20 or (sheet.max_row or 0) > 100
            return table
        finally:
            workbook.close()


def _table_rows(source, name):
    rows, truncated = [], False
    for row in islice(source, 101):
        if len(rows) == 100:
            truncated |= any(cell is not None and cell != "" for cell in row)
            break
        raw = [str(cell) if cell is not None else "" for cell in row[:21]]
        if len(raw) > 20 and any(raw[20:]):
            truncated = True
        if any(len(cell) > 64 for cell in raw[:20]):
            truncated = True
        rows.append([cell[:64] for cell in raw[:20]])
    while rows and not any(rows[-1]):
        rows.pop()
    return {"sheet": name, "rows": rows, "truncated": truncated}


def _run(path: Path, mime: str) -> None:
    signal.alarm(45)
    resource.setrlimit(resource.RLIMIT_CPU, (40, 45))
    if sys.platform.startswith("linux"):
        resource.setrlimit(resource.RLIMIT_AS, (768 * MiB, 768 * MiB))
    if mime in IMAGE_FORMATS:
        _check_image(path, mime)
    elif mime in MEDIA_FORMATS:
        _check_media(path, mime)
    elif mime == "application/pdf":
        _check_pdf(path)
    elif mime in RAG_OPEN_XML:
        _check_office_package(path, mime)
    elif mime in RAG_TEXT:
        _check_rag_text(path, mime)
    elif mime == "image/tiff":
        _check_tiff(path)
    else:
        raise InvalidAssetContent


if __name__ == "__main__":
    try:
        source = sys.argv[1]
        path = SnapshotInput(int(source[3:])) if source.startswith("fd:") else Path(source)
        if len(sys.argv) == 4 and sys.argv[3] == "table":
            signal.alarm(10)
            resource.setrlimit(resource.RLIMIT_CPU, (8, 10))
            if sys.platform.startswith("linux"):
                resource.setrlimit(resource.RLIMIT_AS, (512 * MiB, 512 * MiB))
            try:
                print(json.dumps(_table(path, sys.argv[2]), ensure_ascii=False))
            except (ValueError, OSError, csv.Error, zipfile.BadZipFile, ElementTree.ParseError, KeyError, IndexError):
                raise InvalidAssetContent from None
        else:
            _run(path, sys.argv[2])
    except InvalidAssetContent:
        sys.exit(2)
