"""Private, immutable Skill package files keyed by user and verified content."""

import os
import re
import stat
from tempfile import NamedTemporaryFile

from app.extensions.services.skill_packages import PACKAGE_BYTES
from app.skills.services.skill_document import InvalidSkill

MAX_STORED_BYTES = PACKAGE_BYTES * 6 + 32 * 1024


class SkillStorage:
    def __init__(self, root):
        self.root = root

    @staticmethod
    def check_private(path):
        info = path.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise InvalidSkill("技能存储目录未满足用户隔离要求")

    def path(self, user_id, digest):
        if type(user_id) is not int or user_id < 1 or not re.fullmatch(r"[a-f0-9]{64}", digest):
            raise InvalidSkill("技能存储引用无效")
        return self.root / str(user_id) / f"{digest}.json"

    def put(self, user_id, package):
        path = self.path(user_id, package.content_sha256)
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.check_private(self.root)
        path.parent.mkdir(mode=0o700, exist_ok=True)
        self.check_private(path.parent)
        data = package.serialize()
        with NamedTemporaryFile(dir=path.parent, prefix=".draft-", delete=False) as stream:
            temp = stream.name
            try:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
                os.replace(temp, path)
                descriptor = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                try:
                    os.fsync(descriptor)
                finally:
                    os.close(descriptor)
            finally:
                try:
                    os.unlink(temp)
                except FileNotFoundError:
                    pass

    def read(self, user_id, digest):
        path = self.path(user_id, digest)
        self.check_private(self.root)
        self.check_private(path.parent)
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(descriptor, "rb") as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1
                    or info.st_mode & 0o077 or info.st_size > MAX_STORED_BYTES):
                raise InvalidSkill("技能存储文件未通过安全校验")
            data = stream.read(MAX_STORED_BYTES + 1)
        if len(data) != info.st_size:
            raise InvalidSkill("技能存储文件在读取时变化")
        return data

    def remove(self, user_id, digest):
        path = self.path(user_id, digest)
        self.check_private(self.root)
        self.check_private(path.parent)
        path.unlink(missing_ok=True)
