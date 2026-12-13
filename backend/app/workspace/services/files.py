"""Trusted file operations against the authoritative VM storage."""

import base64
import errno
import hashlib
import os
import secrets
import shutil
import stat
from contextlib import ExitStack, contextmanager
from fcntl import LOCK_EX, flock
from fnmatch import fnmatchcase
from io import BytesIO
from pathlib import Path
from typing import BinaryIO
from uuid import UUID

WORKSPACE_BYTES = 2 * 1024**3
WORKSPACE_FILES = 10_000
READ_BYTES = 256 * 1024
RESULT_BYTES = 32 * 1024**2
ARTIFACT_BYTES = 100 * 1024**2
FILE_BUFFER = 128 * 1024
MAX_DEPTH = 16
MAX_RESULTS = 200
MAX_SEARCH_BYTES = 8 * 1024**2
FILE_AREAS = {"inputs", "work", "outputs"}
WRITABLE_AREAS = {"work", "outputs"}
SANDBOX_UID = 65532
DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK


class WorkspaceError(Exception):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def relative_parts(path: str, *, empty: bool = False) -> tuple[str, ...]:
    if not path and empty:
        return ()
    parts = tuple(path.split("/"))
    if (
        len(parts) > MAX_DEPTH
        or any(
            not part
            or part in {".", ".."}
            or part.casefold() == ".git"
            or part.casefold() == ".env"
            or part.casefold().startswith((".env.", ".axis-"))
            or part[-1] in {".", " "}
            or any(ord(char) < 32 or char in "\\:" for char in part)
            or len(os.fsencode(part)) > 255
            for part in parts
        )
        or parts[0] not in FILE_AREAS
    ):
        raise WorkspaceError("invalid_path")
    return parts


def fingerprint(stream: BinaryIO) -> str:
    stream.seek(0)
    result = hashlib.file_digest(stream, "sha256").hexdigest()
    stream.seek(0)
    return result


@contextmanager
def open_file(directory: int, name: str, device: int):
    before = os.stat(name, dir_fd=directory, follow_symlinks=False)
    if (
        not stat.S_ISREG(before.st_mode)
        or before.st_nlink != 1
        or before.st_dev != device
    ):
        raise WorkspaceError("unsafe_file")
    with os.fdopen(os.open(name, FILE_FLAGS, dir_fd=directory), "rb") as stream:
        info = os.fstat(stream.fileno())
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or (info.st_dev, info.st_ino) != (before.st_dev, before.st_ino)
        ):
            raise WorkspaceError("unsafe_file")
        yield stream


def directory_at(directory: int, name: str, *, create: bool = False) -> int:
    if create:
        try:
            os.mkdir(name, mode=0o700, dir_fd=directory)
            os.fsync(directory)
        except FileExistsError:
            pass
    return os.open(name, DIRECTORY_FLAGS, dir_fd=directory)


def workspace_directory(root: Path, user_id: int, run_id: int) -> Path:
    if user_id <= 0 or run_id <= 0 or not root.is_absolute():
        raise WorkspaceError("invalid_scope")
    return root / str(user_id) / str(run_id)


class WorkspaceFiles:
    """Physical operations. The caller supplies an authorized current Run scope."""

    def __init__(self, root: Path, *, quota_scope: str | None = None):
        if not root.is_absolute():
            raise WorkspaceError("invalid_root")
        self.root = root
        self.quota_scope = quota_scope

    @staticmethod
    @contextmanager
    def file_errors():
        try:
            yield
        except FileNotFoundError as exc:
            raise WorkspaceError("not_found") from exc
        except FileExistsError as exc:
            raise WorkspaceError("file_exists") from exc
        except OSError as exc:
            if exc.errno in {errno.ELOOP, errno.ENOTDIR, errno.EISDIR, errno.EXDEV}:
                raise WorkspaceError("unsafe_path") from exc
            if exc.errno in {errno.ENOSPC, errno.EDQUOT, errno.EFBIG}:
                raise WorkspaceError("capacity_exceeded") from exc
            raise WorkspaceError("storage_unavailable") from exc

    @contextmanager
    def locked_owner(self, user_id: int, run_id: int, *, create: bool = False):
        workspace_directory(self.root, user_id, run_id)
        with self.file_errors(), ExitStack() as stack:
            try:
                root = os.open(self.root, DIRECTORY_FLAGS)
            except OSError as exc:
                raise WorkspaceError("storage_unavailable") from exc
            stack.callback(os.close, root)
            user = directory_at(root, str(user_id), create=create)
            stack.callback(os.close, user)
            # Stable lock outside the per-Run tree prevents an fd race with cleanup.
            flock(user, LOCK_EX)
            yield user

    @contextmanager
    def locked_run(self, user_id: int, run_id: int, *, create: bool = False):
        if self.quota_scope is not None:
            with self.locked_quota(user_id, run_id) as run:
                yield run
            return
        with self.locked_owner(user_id, run_id, create=create) as user:
            if create:
                try:
                    os.stat(f".axis-reclaimed-{run_id}", dir_fd=user, follow_symlinks=False)
                except FileNotFoundError:
                    pass
                else:
                    raise WorkspaceError("workspace_expired")
            run = directory_at(user, str(run_id), create=create)
            try:
                if create:
                    os.fsync(run)
                yield run
            finally:
                os.close(run)

    @contextmanager
    def locked_quota(self, user_id, run_id):
        if self.quota_scope != f"run-{user_id}-{run_id}":
            raise WorkspaceError("invalid_scope")
        with self.file_errors():
            run = os.open(self.root, DIRECTORY_FLAGS)
            try:
                flock(run, LOCK_EX)
                with open_file(run, ".axis-scope", os.fstat(run).st_dev) as scope:
                    if scope.read(128) != (self.quota_scope + "\n").encode():
                        raise WorkspaceError("workspace_expired")
                yield run
            finally:
                os.close(run)

    def initialize(self, user_id: int, run_id: int) -> None:
        with self.locked_run(user_id, run_id, create=True):
            pass

    @contextmanager
    def parent(self, run: int, parts: tuple[str, ...], *, create: bool = False):
        device = os.fstat(run).st_dev
        with ExitStack() as stack:
            directory = run
            for index, part in enumerate(parts):
                directory = directory_at(directory, part, create=create)
                stack.callback(os.close, directory)
                info = os.fstat(directory)
                if info.st_dev != device:
                    raise WorkspaceError("unsafe_path")
                if self.quota_scope is not None and create and index and info.st_uid == 0:
                    if parts[0] in WRITABLE_AREAS:
                        os.fchown(directory, SANDBOX_UID, SANDBOX_UID)
                    elif parts[0] == "inputs":
                        os.fchmod(directory, 0o755)
            yield directory

    def entries(self, directory: int, device: int, *, depth: int):
        with os.scandir(directory) as names:
            for entry in names:
                info = entry.stat(follow_symlinks=False)
                if info.st_dev != device:
                    raise WorkspaceError("unsafe_path")
                if stat.S_ISDIR(info.st_mode):
                    yield (entry.name,), info
                    if depth:
                        subdirectory = directory_at(directory, entry.name)
                        try:
                            if os.fstat(subdirectory).st_dev != device:
                                raise WorkspaceError("unsafe_path")
                            for path, detail in self.entries(
                                subdirectory, device, depth=depth - 1
                            ):
                                yield (entry.name, *path), detail
                        finally:
                            os.close(subdirectory)
                elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                    yield (entry.name,), info
                else:
                    raise WorkspaceError("unsafe_file")

    def reserve(self, run: int, added_bytes: int, added_entries: int) -> None:
        device = os.fstat(run).st_dev
        for path, info in self.entries(run, device, depth=MAX_DEPTH):
            if len(path) > MAX_DEPTH:
                raise WorkspaceError("capacity_exceeded")
            added_entries += 1
            if stat.S_ISREG(info.st_mode):
                added_bytes += info.st_size
            if added_entries > WORKSPACE_FILES or added_bytes > WORKSPACE_BYTES:
                raise WorkspaceError("capacity_exceeded")
        if added_entries > WORKSPACE_FILES or added_bytes > WORKSPACE_BYTES:
            raise WorkspaceError("capacity_exceeded")

    def materialize(
        self,
        run: int,
        parts: tuple[str, ...],
        source: BinaryIO,
        size: int,
        *,
        expected: str | None = None,
        source_sha256: str | None = None,
    ) -> str:
        device = os.fstat(run).st_dev
        # Reserve the actual temporary copy as well as any new parent directories.
        missing = 0
        for index in range(1, len(parts)):
            try:
                with self.parent(run, parts[:index]):
                    continue
            except FileNotFoundError:
                missing = len(parts) - index
                break
        self.reserve(run, size, missing + 1)
        with self.parent(run, parts[:-1], create=True) as directory:
            name = parts[-1]
            draft = ".axis-" + secrets.token_hex(16)
            flags = os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
            fd = os.open(draft, flags, mode=0o600, dir_fd=directory)
            try:
                with os.fdopen(fd, "w+b") as output:
                    remaining = size
                    while remaining:
                        chunk = source.read(min(FILE_BUFFER, remaining))
                        if not chunk:
                            raise WorkspaceError("source_changed")
                        output.write(chunk)
                        remaining -= len(chunk)
                    if source.read(1):
                        raise WorkspaceError("source_changed")
                    output.flush()
                    if self.quota_scope is not None and parts[0] in WRITABLE_AREAS:
                        os.fchown(output.fileno(), SANDBOX_UID, SANDBOX_UID)
                    elif self.quota_scope is not None and parts[0] == "inputs":
                        os.fchmod(output.fileno(), 0o444)
                    os.fsync(output.fileno())
                    digest = fingerprint(output)
                    if source_sha256 is not None and digest != source_sha256:
                        raise WorkspaceError("source_changed")
                if expected is None:
                    try:
                        os.link(
                            draft,
                            name,
                            src_dir_fd=directory,
                            dst_dir_fd=directory,
                            follow_symlinks=False,
                        )
                    except FileExistsError as exc:
                        if source_sha256 is not None:
                            with open_file(directory, name, device) as existing:
                                if fingerprint(existing) == source_sha256:
                                    return source_sha256
                        raise WorkspaceError("file_exists") from exc
                    os.unlink(draft, dir_fd=directory)
                else:
                    try:
                        with open_file(directory, name, device) as old:
                            if fingerprint(old) != expected:
                                raise WorkspaceError("content_conflict")
                    except FileNotFoundError as exc:
                        raise WorkspaceError("content_conflict") from exc
                    os.replace(draft, name, src_dir_fd=directory, dst_dir_fd=directory)
                os.fsync(directory)
                return digest
            finally:
                try:
                    os.unlink(draft, dir_fd=directory)
                except FileNotFoundError:
                    pass

    def stage_input(
        self,
        user_id: int,
        run_id: int,
        path: str,
        source: BinaryIO,
        size: int,
        *,
        source_sha256: str | None = None,
    ) -> str:
        parts = relative_parts(path)
        if parts[0] != "inputs" or len(parts) < 2 or not 0 <= size <= WORKSPACE_BYTES:
            raise WorkspaceError("invalid_input")
        with self.locked_run(user_id, run_id) as run:
            return self.materialize(run, parts, source, size, source_sha256=source_sha256)

    def write(
        self,
        user_id: int,
        run_id: int,
        path: str,
        content: bytes | None = None,
        *,
        overwrite: bool = False,
        expected: str | None = None,
        source: BinaryIO | None = None,
        size: int | None = None,
        source_sha256: str | None = None,
    ) -> str:
        parts = relative_parts(path)
        if parts[0] not in WRITABLE_AREAS or len(parts) < 2:
            raise WorkspaceError("read_only")
        if overwrite != (expected is not None):
            raise WorkspaceError("expected_fingerprint_required")
        if source is None:
            if content is None:
                raise WorkspaceError("invalid_request")
            source, size = BytesIO(content), len(content)
        if size is None or not 0 <= size <= RESULT_BYTES:
            raise WorkspaceError("capacity_exceeded")
        with self.locked_run(user_id, run_id) as run:
            return self.materialize(run, parts, source, size, expected=expected, source_sha256=source_sha256)

    def edit(
        self,
        user_id: int,
        run_id: int,
        path: str,
        old_text: str,
        new_text: str,
        *,
        expected: str,
    ) -> str:
        parts = relative_parts(path)
        if parts[0] not in WRITABLE_AREAS or len(parts) < 2:
            raise WorkspaceError("read_only")
        if not old_text:
            raise WorkspaceError("invalid_match")
        with self.locked_run(user_id, run_id) as run:
            with self.parent(run, parts[:-1]) as directory:
                with open_file(directory, parts[-1], os.fstat(run).st_dev) as stream:
                    original = stream.read(RESULT_BYTES + 1)
            if len(original) > RESULT_BYTES:
                raise WorkspaceError("capacity_exceeded")
            if hashlib.sha256(original).hexdigest() != expected:
                raise WorkspaceError("content_conflict")
            try:
                text = original.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise WorkspaceError("unsupported_file") from exc
            index = text.find(old_text)
            if index < 0 or text.find(old_text, index + 1) >= 0:
                raise WorkspaceError("match_must_be_unique")
            if (
                len(original) - len(old_text.encode()) + len(new_text.encode())
                > RESULT_BYTES
            ):
                raise WorkspaceError("capacity_exceeded")
            content = text.replace(old_text, new_text, 1).encode()
            return self.materialize(
                run, parts, BytesIO(content), len(content), expected=expected
            )

    def copy(self, user_id: int, run_id: int, source: str, destination: str) -> str:
        source_parts = relative_parts(source)
        destination_parts = relative_parts(destination)
        if destination_parts[0] not in WRITABLE_AREAS or len(destination_parts) < 2:
            raise WorkspaceError("read_only")
        with self.locked_run(user_id, run_id) as run:
            with self.parent(run, source_parts[:-1]) as directory:
                with open_file(
                    directory, source_parts[-1], os.fstat(run).st_dev
                ) as stream:
                    return self.materialize(
                        run,
                        destination_parts,
                        stream,
                        os.fstat(stream.fileno()).st_size,
                    )

    def list(
        self, user_id: int, run_id: int, path: str = "", *, recursive: bool = False,
        limit: int | None = None, after: str | None = None,
    ) -> dict:
        parts = relative_parts(path, empty=True)
        with (
            self.locked_run(user_id, run_id) as run,
            self.parent(run, parts) as directory,
        ):
            files = []
            device = os.fstat(run).st_dev
            for names, info in self.visible_entries(
                directory,
                device,
                parts,
                recursive=recursive,
            ):
                relative = "/".join((*parts, *names))
                try:
                    relative_parts(relative)
                except WorkspaceError:
                    continue
                if limit is None and len(files) == MAX_RESULTS:
                    return {"entries": files, "truncated": True}
                is_directory = stat.S_ISDIR(info.st_mode)
                files.append(
                    {
                        "path": relative,
                        "directory": is_directory,
                        "size": None if is_directory else info.st_size,
                    }
                )
            if limit is not None:
                if not 1 <= limit <= MAX_RESULTS:
                    raise WorkspaceError("invalid_page")
                files = sorted((f for f in files if after is None or f["path"] > after), key=lambda item: item["path"])
                return {"entries": files[:limit], "truncated": len(files) > limit,
                        "next_after": files[limit - 1]["path"] if len(files) > limit else None}
            return {"entries": files, "truncated": False}

    def visible_entries(self, directory, device, parts, *, recursive):
        depth = MAX_DEPTH - len(parts) - 1 if recursive else 0
        if parts or not recursive:
            for names, info in self.entries(directory, device, depth=max(0, depth)):
                if parts or names[0] in FILE_AREAS:
                    yield names, info
            return
        for area in sorted(FILE_AREAS):
            try:
                subtree = directory_at(directory, area)
            except FileNotFoundError:
                continue
            try:
                info = os.fstat(subtree)
                if info.st_dev != device:
                    raise WorkspaceError("unsafe_path")
                yield (area,), info
                for names, detail in self.entries(subtree, device, depth=depth - 1):
                    yield (area, *names), detail
            finally:
                os.close(subtree)

    def read(
        self,
        user_id: int,
        run_id: int,
        path: str,
        *,
        offset: int = 1,
        limit: int = 100,
        column: int = 0,
        byte_budget: int = READ_BYTES,
        metadata_only: bool = False,
    ) -> dict:
        if (
            not 1 <= offset <= 1_000_000
            or not 1 <= limit <= 2000
            or column < 0
            or byte_budget < 4
        ):
            raise WorkspaceError("invalid_page")
        if path.startswith("result:"):
            try:
                result_id = UUID(path.removeprefix("result:"))
            except ValueError as exc:
                raise WorkspaceError("invalid_path") from exc
            parts = (".axis-results", str(result_id))
        else:
            parts = relative_parts(path)
        with (
            self.locked_run(user_id, run_id) as run,
            self.parent(run, parts[:-1]) as directory,
        ):
            with open_file(directory, parts[-1], os.fstat(run).st_dev) as stream:
                size = os.fstat(stream.fileno()).st_size
                if size > RESULT_BYTES:
                    raise WorkspaceError("read_limit_exceeded")
                sha256 = fingerprint(stream)
                if metadata_only:
                    return {"sha256": sha256, "size": size}
                return self.page(
                    stream,
                    sha256,
                    size,
                    offset,
                    limit,
                    column,
                    min(byte_budget, READ_BYTES),
                )

    def export_output(self, user_id: int, run_id: int, path: str, target: BinaryIO, *, announce_size=None) -> None:
        parts = relative_parts(path)
        if len(parts) < 2 or parts[0] != "outputs":
            raise WorkspaceError("invalid_output_path")
        with self.locked_run(user_id, run_id) as run, self.parent(run, parts[:-1]) as directory:
            with open_file(directory, parts[-1], os.fstat(run).st_dev) as stream:
                before = os.fstat(stream.fileno())
                if not 0 < before.st_size <= ARTIFACT_BYTES:
                    raise WorkspaceError("artifact_size_limit")
                if announce_size is not None:
                    announce_size(before.st_size)
                copied = 0
                while chunk := stream.read(FILE_BUFFER):
                    copied += len(chunk)
                    if copied > before.st_size:
                        raise WorkspaceError("output_changed")
                    target.write(chunk)
                after = os.stat(parts[-1], dir_fd=directory, follow_symlinks=False)
                if copied != before.st_size or (
                    before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns
                ) != (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns):
                    raise WorkspaceError("output_changed")

    def discard_output(self, user_id: int, run_id: int, path: str) -> None:
        parts = relative_parts(path)
        if len(parts) < 2 or parts[0] != "outputs":
            raise WorkspaceError("invalid_output_path")
        with self.locked_run(user_id, run_id) as run, self.parent(run, parts[:-1]) as directory:
            with open_file(directory, parts[-1], os.fstat(run).st_dev):
                os.unlink(parts[-1], dir_fd=directory)

    def read_source(self, user_id, run_id, path, *, limit):
        parts = relative_parts(path)
        if len(parts) < 2 or not 1 <= limit <= 512 * 1024:
            raise WorkspaceError("invalid_input")
        with self.locked_run(user_id, run_id) as run, self.parent(run, parts[:-1]) as directory:
            with open_file(directory, parts[-1], os.fstat(run).st_dev) as stream:
                data = stream.read(limit + 1)
        if len(data) > limit:
            raise WorkspaceError("read_limit_exceeded")
        return base64.b64encode(data).decode("ascii")

    @staticmethod
    def page(
        stream: BinaryIO,
        sha256: str,
        size: int,
        offset: int,
        limit: int,
        column: int,
        budget: int,
    ) -> dict:
        # Scanning preceding lines is bounded by the per-file read limit.
        for _ in range(offset - 1):
            if not stream.readline():
                break
        start = stream.tell()
        if column:
            if len(stream.readline(column)) != column:
                raise WorkspaceError("invalid_page")
            stream.seek(start + column)
        lines = []
        remaining = budget
        for number in range(offset, offset + limit):
            if remaining < 4:
                break
            begin = stream.tell()
            raw = stream.readline(remaining)
            if not raw:
                break
            if b"\0" in raw:
                return {
                    "sha256": sha256,
                    "size": size,
                    "binary": True,
                    "lines": [],
                    "next": None,
                }
            try:
                text = raw.decode("utf-8")
            except UnicodeDecodeError as exc:
                if exc.reason != "unexpected end of data" or stream.tell() == size:
                    return {
                        "sha256": sha256,
                        "size": size,
                        "binary": True,
                        "lines": [],
                        "next": None,
                    }
                text = raw[: exc.start].decode("utf-8")
                stream.seek(begin + exc.start)
            lines.append({"line": number, "text": text})
            remaining -= stream.tell() - begin
            if not raw.endswith(b"\n") and stream.tell() < size:
                continuation = stream.tell() - begin + column
                return {
                    "sha256": sha256,
                    "size": size,
                    "lines": lines,
                    "next": {"offset": number, "column": continuation},
                }
            column = 0
        return {
            "sha256": sha256,
            "size": size,
            "lines": lines,
            "next": {"offset": offset + len(lines), "column": 0}
            if stream.tell() < size
            else None,
        }

    def search(
        self,
        user_id: int,
        run_id: int,
        path: str,
        query: str,
        *,
        mode: str = "text",
        pattern: str = "*",
    ) -> dict:
        if (
            not query
            or mode not in {"name", "text"}
            or len(query.encode()) > 1024
            or len(pattern) > 255
        ):
            raise WorkspaceError("invalid_query")
        parts = relative_parts(path, empty=True)
        matches, count, scanned_bytes = [], 0, 0
        with (
            self.locked_run(user_id, run_id) as run,
            self.parent(run, parts) as directory,
        ):
            device = os.fstat(run).st_dev
            for names, info in self.visible_entries(
                directory, device, parts, recursive=True
            ):
                if not stat.S_ISREG(info.st_mode):
                    continue
                count += 1
                relative = "/".join((*parts, *names))
                try:
                    relative_parts(relative)
                except WorkspaceError:
                    continue
                if (
                    count > 2000
                    or len(matches) == MAX_RESULTS
                    or scanned_bytes >= MAX_SEARCH_BYTES
                ):
                    return {"matches": matches, "truncated": True}
                if not fnmatchcase(names[-1], pattern):
                    continue
                if mode == "name":
                    if query in names[-1]:
                        matches.append({"path": relative})
                    continue
                with self.parent(directory, names[:-1]) as parent:
                    with open_file(parent, names[-1], device) as stream:
                        size = os.fstat(stream.fileno()).st_size
                        remaining = MAX_SEARCH_BYTES - scanned_bytes
                        if size > remaining:
                            return {"matches": matches, "truncated": True}
                        raw = stream.read(size + 1)
                        if len(raw) != size:
                            raise WorkspaceError("source_changed")
                        scanned_bytes += len(raw)
                if b"\0" in raw:
                    continue
                for line, text in enumerate(
                    raw.decode("utf-8", errors="replace").splitlines(), 1
                ):
                    if query in text:
                        matches.append({"path": relative, "line": line})
                        if len(matches) == MAX_RESULTS:
                            return {"matches": matches, "truncated": True}
        return {"matches": matches, "truncated": False}

    def save_result(
        self, user_id: int, run_id: int, execution_id: UUID, content: bytes
    ) -> str:
        if len(content) > RESULT_BYTES:
            raise WorkspaceError("capacity_exceeded")
        name = str(execution_id)
        with self.locked_run(user_id, run_id) as run:
            try:
                self.materialize(
                    run, (".axis-results", name), BytesIO(content), len(content)
                )
            except WorkspaceError as exc:
                if exc.code != "file_exists":
                    raise
                with self.parent(run, (".axis-results",)) as directory:
                    with open_file(directory, name, os.fstat(run).st_dev) as stream:
                        if fingerprint(stream) != hashlib.sha256(content).hexdigest():
                            raise WorkspaceError("content_conflict") from None
        return f"result:{name}"

    def reclaim(self, user_id: int, run_id: int) -> None:
        if self.quota_scope is not None:
            raise WorkspaceError("invalid_operation")
        with self.locked_owner(user_id, run_id, create=True) as user:
            if not shutil.rmtree.avoids_symlink_attacks:
                raise WorkspaceError("storage_unavailable")
            # Fence late initialization requests, including an SSH worker whose
            # caller disconnected before it acquired this lock.
            marker = f".axis-reclaimed-{run_id}"
            try:
                fd = os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=user)
            except FileExistsError:
                pass
            else:
                os.close(fd)
            os.fsync(user)
            try:
                run = directory_at(user, str(run_id))
            except FileNotFoundError:
                return
            try:
                try:
                    self.verify_cleanup_tree(run, os.fstat(user).st_dev)
                    shutil.rmtree(str(run_id), dir_fd=user)
                except FileNotFoundError as exc:
                    # A missing descendant cannot acknowledge cleanup of the Run.
                    raise WorkspaceError("storage_unavailable") from exc
            finally:
                os.close(run)
            os.fsync(user)

    def verify_cleanup_tree(self, directory: int, device: int, depth: int = 0) -> None:
        if os.fstat(directory).st_dev != device or depth > MAX_DEPTH:
            raise WorkspaceError("unsafe_path")
        with os.scandir(directory) as children:
            for child in children:
                if child.is_dir(follow_symlinks=False):
                    subdirectory = directory_at(directory, child.name)
                    try:
                        self.verify_cleanup_tree(subdirectory, device, depth + 1)
                    finally:
                        os.close(subdirectory)
