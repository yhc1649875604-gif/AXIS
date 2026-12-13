import os
from contextlib import ExitStack
from pathlib import Path
from stat import S_ISREG

from app.skills.services.skill_document import parse_skill_document
from app.tools.services.tool_registry import logger


def read_bounded(root: Path, path: Path, limit: int) -> bytes:
    relative = path.relative_to(root)
    if not relative.parts or ".." in relative.parts:
        raise ValueError("技能文件不在允许目录")
    # 逐级从已打开的目录读取，避免路径检查后被替换成符号链接。
    with ExitStack() as resources:
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        directory = os.open(root, flags)
        resources.callback(os.close, directory)
        for part in relative.parts[:-1]:
            directory = os.open(part, flags, dir_fd=directory)
            resources.callback(os.close, directory)
        fd = os.open(
            relative.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory
        )
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError("技能入口必须为常规文件")
            data = stream.read(limit + 1)
    if len(data) > limit:
        raise ValueError("技能文件超出字节上限")
    return data


class SkillRegistry:
    def __init__(self, root: Path):
        if root.is_symlink():
            raise ValueError("技能目录不能是符号链接")
        self.root = root.resolve(strict=True)
        self.documents = tuple(sorted(self.root.glob("*/SKILL.md")))

    def load_for(self, access, tools, run_id) -> str:
        visible = {tool.name for tool in tools.discover(access)}
        if not visible:
            return ""
        for path in self.documents:
            try:
                document = parse_skill_document(
                    read_bounded(self.root, path, 2048), path.parent.name,
                )
            except (OSError, ValueError):
                logger.warning("agent_skill_rejected run=%s skill=%s", run_id, path.parent.name)
                continue
            # A bundled skill can narrow its applicability. Only the Tool Registry
            # can authorize a tool in the current scene and scope.
            relevant = set((document.metadata.allowed_tools or "").split())
            if not relevant or not relevant <= visible:
                continue
            logger.info("agent_skill_loaded run=%s skill=%s", run_id, document.metadata.name)
            return "Workflow guidance, within existing tool permissions:\n" + document.instructions
        return ""
