"""Read bounded standard Skill bundles without extracting archive paths."""

import base64
import binascii
import json
import re
import stat
import zlib
from dataclasses import dataclass
from hashlib import sha256
from io import BytesIO
from pathlib import PurePosixPath
from unicodedata import normalize
from zipfile import BadZipFile, ZipFile, ZIP_DEFLATED, ZIP_STORED

from app.extensions.runtime.skill_script import SCRIPT_PACKAGE_BYTES, SCRIPT_SUFFIXES
from app.skills.services.skill_document import InvalidSkill, SKILL_DOCUMENT_BYTES, SkillDocument, parse_skill_document

PACKAGE_BYTES = 512 * 1024
PACKAGE_FILES = 48
COMPONENT = re.compile(r"[^/\\:\x00-\x1f\x7f]{1,100}")
BINARY_SUFFIXES = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".pdf", ".ttf", ".otf", ".woff2", ".xlsx", ".docx", ".pptx"}
TEXT_SUFFIXES = {".md", ".txt", ".json", ".csv", ".yaml", ".yml", ".xml", ".html", ".tsv"}


def package_path(path):
    parts = path.split("/")
    if (len(path.encode()) > 360 or len(parts) > 8 or
            any(not COMPONENT.fullmatch(part) or part.startswith(".") or part.endswith((".", " ")) for part in parts)):
        raise InvalidSkill("技能包包含不受支持的路径")
    return parts


@dataclass(frozen=True)
class SkillPackage:
    main: SkillDocument
    files: dict[str, str | dict[str, str]]

    @property
    def scripts(self):
        return {path: content for path, content in self.files.items() if path.startswith("scripts/")}

    def serialize(self):
        return json.dumps(self.files, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()

    @property
    def content_sha256(self):
        if len(self.files) == 1:
            return self.main.content_sha256
        return sha256(self.serialize()).hexdigest()


def binary_asset(path):
    return path.startswith("assets/") and PurePosixPath(path).suffix.lower() in BINARY_SUFFIXES


def asset_bytes(content):
    try:
        if set(content) != {"base64"} or len(content["base64"]) > 699052:
            raise ValueError
        data = base64.b64decode(content["base64"], validate=True)
        if base64.b64encode(data).decode() != content["base64"]:
            raise ValueError
        return data
    except (TypeError, ValueError, binascii.Error):
        raise InvalidSkill("二进制技能资源编码无效") from None


def validate_package(directory, files):
    if not isinstance(files, dict) or not 1 <= len(files) <= PACKAGE_FILES or "SKILL.md" not in files:
        raise InvalidSkill("技能包必须包含 SKILL.md，且文件数量须符合限制")
    seen, total = set(), 0
    for path, content in files.items():
        if not isinstance(path, str):
            raise InvalidSkill("技能资源路径无效")
        parts = package_path(path)
        key = normalize("NFC", path).casefold()
        if key in seen:
            raise InvalidSkill("技能包包含重复或别名路径")
        seen.add(key)
        if path not in {"SKILL.md", "LICENSE", "LICENSE.txt", "LICENSE.md"}:
            suffix = PurePosixPath(path).suffix
            if parts[0] == "scripts":
                if len(parts) < 2 or suffix not in SCRIPT_SUFFIXES:
                    raise InvalidSkill("脚本技能仅支持独立校验的 Python 或 POSIX Shell 文件")
            elif len(parts) < 2 or parts[0] not in {"references", "assets"} or (suffix.lower() not in TEXT_SUFFIXES and not binary_asset(path)):
                raise InvalidSkill("技能资源应保存在 references、assets 或 scripts 对应目录")
        if isinstance(content, dict) and binary_asset(path):
            total += len(asset_bytes(content))
        elif isinstance(content, str) and "\0" not in content and not binary_asset(path):
            total += len(content.encode())
        else:
            raise InvalidSkill("技能资源类型与目录或格式不匹配")
        if total > PACKAGE_BYTES:
            raise InvalidSkill("技能包超出容量限制")
    if any(str(parent) in seen for normalized in seen for parent in PurePosixPath(normalized).parents):
        raise InvalidSkill("技能包中文件名与目录名冲突")
    main = parse_skill_document(files["SKILL.md"].encode(), directory)
    if not main.instructions.strip():
        raise InvalidSkill("SKILL.md 缺少指导正文")
    package = SkillPackage(main, files)
    if package.scripts:
        text_files = {path: value for path, value in files.items() if isinstance(value, str)}
        if len(json.dumps(text_files, ensure_ascii=False).encode()) > SCRIPT_PACKAGE_BYTES:
            raise InvalidSkill("技能包脚本及文本超出隔离执行的输入上限")
    return package


def read_zip(directory, content):
    if not 0 < len(content) <= PACKAGE_BYTES:
        raise InvalidSkill("技能 ZIP 超出容量限制")
    try:
        with ZipFile(BytesIO(content)) as archive:
            entries = archive.infolist()
            if len(entries) > PACKAGE_FILES * 2:
                raise InvalidSkill("技能 ZIP 包含过多条目")
            files, total, seen = {}, 0, set()
            for entry in entries:
                relative = entry.orig_filename.rstrip("/")
                parts = package_path(relative)
                key = normalize("NFC", relative).casefold()
                mode = stat.S_IFMT(entry.external_attr >> 16)
                allowed = (0, stat.S_IFDIR) if entry.is_dir() else (0, stat.S_IFREG)
                if (key in seen or parts[0] != directory or mode not in allowed or entry.flag_bits & 1
                        or entry.compress_type not in (ZIP_STORED, ZIP_DEFLATED)):
                    raise InvalidSkill("技能 ZIP 条目不安全或目录名不一致")
                seen.add(key)
                if entry.is_dir():
                    continue
                if len(parts) < 2:
                    raise InvalidSkill("技能 ZIP 必须包含同名的顶层目录")
                if parts[1:] == ["SKILL.md"] and entry.file_size > SKILL_DOCUMENT_BYTES:
                    raise InvalidSkill("SKILL.md 超出容量限制")
                total += entry.file_size
                if total > PACKAGE_BYTES:
                    raise InvalidSkill("技能 ZIP 解压后超出容量限制")
                with archive.open(entry) as stream:
                    data = stream.read(entry.file_size + 1)
                if len(data) != entry.file_size:
                    raise InvalidSkill("技能 ZIP 条目大小不一致")
                path = "/".join(parts[1:])
                files[path] = {"base64": base64.b64encode(data).decode()} if binary_asset(path) else data.decode("utf-8")
    except (BadZipFile, OSError, UnicodeError, zlib.error, EOFError) as exc:
        raise InvalidSkill("技能 ZIP 损坏或文件不是 UTF-8 文本") from exc
    return validate_package(directory, files)
