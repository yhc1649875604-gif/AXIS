"""Verify a bounded administrator-supplied Wheel set for offline installation."""

from hashlib import file_digest
from pathlib import Path
from typing import Mapping

from packaging.utils import (
    InvalidWheelFilename,
    canonicalize_name,
    parse_wheel_filename,
)

from app.sandbox.services.docker_environment import EnvironmentKind, SandboxError

WHEELHOUSE_BYTES = 512 * 1024**2
WHEELHOUSE_FILES = 256
INSTALL_OFFLINE = (
    "python -I -m pip --isolated install --disable-pip-version-check --no-cache-dir "
    "--no-index --require-hashes --only-binary=:all: --ignore-installed --no-compile "
    "--find-links /workspace/wheels --target /workspace/dependencies "
    "-r /workspace/wheels/requirements.lock"
)


def verify_wheels(root: Path, approved: Mapping[str, str]) -> str:
    """Build an offline lock from preapproved file names and SHA-256 values."""
    if (
        not 0 < len(approved) <= WHEELHOUSE_FILES
        or root.is_symlink()
        or not root.is_dir()
    ):
        raise SandboxError("离线 Wheel 目录未通过校验")
    packages, total = {}, 0
    for filename, expected in sorted(approved.items()):
        try:
            package, version, _, _ = parse_wheel_filename(filename)
        except InvalidWheelFilename:
            raise SandboxError("依赖必须使用经核验的 Wheel") from None
        if filename != Path(filename).name or "\\" in filename:
            raise SandboxError("非法 Wheel 路径")
        path = root / filename
        if path.is_symlink() or not path.is_file():
            raise SandboxError("经批准的供应文件不可用")
        total += path.stat().st_size
        if total > WHEELHOUSE_BYTES:
            raise SandboxError("离线 Wheel 总量超过上限")
        with path.open("rb") as stream:
            if file_digest(stream, "sha256").hexdigest() != expected:
                raise SandboxError("Wheel 内容与已核验 Hash 不一致")
        if package in packages:
            raise SandboxError("同一依赖存在多个候选版本或构建")
        packages[canonicalize_name(package)] = (
            f"{package}=={version} --hash=sha256:{expected}"
        )
    return "\n".join(packages[name] for name in sorted(packages)) + "\n"


def install_offline(environments, container, *, timeout: float = 600):
    paths = {mount["Destination"]: mount["RW"] for mount in container.attrs["Mounts"]}
    if (
        container.labels.get("axis.kind") != EnvironmentKind.RUN
        or paths.get("/workspace/wheels") is not False
        or paths.get("/workspace/dependencies") is not True
    ):
        raise SandboxError("缺少本次批准的只读 Wheel 和依赖存储挂载")
    return environments.execute(container, INSTALL_OFFLINE, timeout=timeout)


class ApprovedWheelhouse:
    """A manifest-pinned offline source used when a restricted downloader is unavailable."""

    def __init__(self, manifest, digest):
        import json
        import re
        from hashlib import sha256

        if not manifest.is_absolute() or manifest.is_symlink() or not manifest.is_file():
            raise SandboxError("离线 Wheel 清单位置无效")
        with manifest.open("rb") as stream:
            data = stream.read(65537)
        if len(data) > 65536 or sha256(data).hexdigest() != digest:
            raise SandboxError("离线 Wheel 清单与部署批准的摘要不一致")
        try:
            bundles = json.loads(data)
            if not isinstance(bundles, dict) or not 1 <= len(bundles) <= 32:
                raise ValueError
            for pins, wheels in bundles.items():
                names = pins.split(",")
                if names != sorted(set(names)) or not all(re.fullmatch(r"[a-z0-9][a-z0-9-]{0,100}==[0-9][a-zA-Z0-9.!+_-]{0,63}", name) for name in names):
                    raise ValueError
                if not isinstance(wheels, dict) or not 1 <= len(wheels) <= WHEELHOUSE_FILES:
                    raise ValueError
                if any(not isinstance(value, str) or not re.fullmatch(r"[a-f0-9]{64}", value) for value in wheels.values()):
                    raise ValueError
        except (ValueError, AttributeError, TypeError, RecursionError):
            raise SandboxError("离线 Wheel 清单格式无效") from None
        self.root = manifest.parent
        self.bundles = bundles

    def prepare(self, pins):
        from email.parser import BytesParser
        from hashlib import sha256
        from io import BytesIO
        from zipfile import BadZipFile, ZipFile

        from packaging.requirements import InvalidRequirement, Requirement

        approved = self.bundles.get(",".join(sorted(set(pins))))
        if not approved:
            raise SandboxError("没有与请求版本相符的批准 Wheel 集合")
        lock = verify_wheels(self.root, approved).encode()
        locked = {line.partition(" --hash")[0] for line in lock.decode().splitlines()}
        if not set(pins).issubset(locked):
            raise SandboxError("Wheel 集合缺少批准的直接依赖")
        files, total = {}, 0
        for filename, digest in approved.items():
            with (self.root / filename).open("rb") as stream:
                content = stream.read(32 * 1024**2 + 1)
            total += len(content)
            if len(content) > 32 * 1024**2 or total > 64 * 1024**2 or sha256(content).hexdigest() != digest:
                raise SandboxError("Wheel 容量超限或文件完整性核验失败")
            try:
                with ZipFile(BytesIO(content)) as wheel:
                    metadata, = [item for item in wheel.infolist() if item.filename.endswith(".dist-info/METADATA")]
                    if metadata.file_size > 256 * 1024:
                        raise ValueError
                    fields = BytesParser().parsebytes(wheel.read(metadata))
                    if any(Requirement(field).url is not None for field in fields.get_all("Requires-Dist", [])):
                        raise ValueError
            except (BadZipFile, ValueError, InvalidRequirement, OSError):
                raise SandboxError("Wheel 元数据无效或包含直接 URL 依赖") from None
            files[filename] = content
        return files, lock
