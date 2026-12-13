"""Bounded parser for the standard SKILL.md entry point."""

from dataclasses import dataclass
from hashlib import sha256

import yaml
from pydantic import ValidationError

from app.skills.schemas.skill_metadata import SkillMetadata

SKILL_DOCUMENT_BYTES = 128 * 1024
FRONTMATTER_BYTES = 8192


class InvalidSkill(ValueError):
    pass


class FrontmatterLoader(yaml.SafeLoader):
    def compose_node(self, parent, index):
        if self.check_event(yaml.AliasEvent):
            raise InvalidSkill("技能元数据禁止 YAML 别名")
        return super().compose_node(parent, index)

    def construct_mapping(self, node, deep=False):
        result = super().construct_mapping(node, deep=deep)
        if len(result) != len(node.value):
            raise InvalidSkill("技能元数据字段重复")
        return result


@dataclass(frozen=True)
class SkillDocument:
    metadata: SkillMetadata
    instructions: str
    content_sha256: str


def parse_skill_document(data: bytes, directory_name: str) -> SkillDocument:
    if len(data) > SKILL_DOCUMENT_BYTES:
        raise InvalidSkill("SKILL.md 超出容量限制")
    try:
        parts = data.decode("utf-8").splitlines(keepends=True)
        if not parts or parts[0].strip() != "---":
            raise InvalidSkill("SKILL.md 缺少 YAML frontmatter")
        end = next(
            (index for index, line in enumerate(parts[1:], 1) if line.strip() == "---"),
            0,
        )
        if not end:
            raise InvalidSkill("SKILL.md 缺少 frontmatter 结束标记")
        header = "".join(parts[1:end])
        if len(header.encode()) > FRONTMATTER_BYTES:
            raise InvalidSkill("技能元数据超出容量限制")
        raw = yaml.load(header, Loader=FrontmatterLoader)
        if isinstance(raw, dict) and "allowed_tools" in raw:
            raise InvalidSkill("技能元数据应使用标准 allowed-tools 字段")
        metadata = SkillMetadata.model_validate(raw)
    except (UnicodeDecodeError, yaml.YAMLError, ValidationError, RecursionError) as exc:
        raise InvalidSkill("SKILL.md 元数据不符合标准") from exc
    if metadata.name != directory_name:
        raise InvalidSkill("技能名称与实际目录不一致")
    return SkillDocument(metadata, "".join(parts[end + 1 :]), sha256(data).hexdigest())
