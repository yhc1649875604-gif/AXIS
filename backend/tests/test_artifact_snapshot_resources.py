import asyncio
import hashlib
import os
import selectors
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, asynccontextmanager
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app.assets.services import artifact_publication as publication_module
from app.assets.services.artifact_publication import (
    ArtifactPublication,
    reserve_snapshot,
)
from app.assets.services.asset_validator import validate_snapshot
from app.core.config import SandboxSettings
from app.workspace.clients.remote_files import RemoteWorkspaceFiles
from app.workspace.services.files import ARTIFACT_BYTES, WorkspaceError


# Match the H17 value in the deployment profile, without loading its credentials.
DISK_PROFILE = SandboxSettings.model_construct(host_disk_reserve_bytes=1024**3)


async def transfer(data, open_output):
    stream = asyncio.StreamReader()
    stream.feed_data(data)
    stream.feed_eof()
    return await RemoteWorkspaceFiles.collect_output(
        SimpleNamespace(stdout=stream), open_output
    )


def test_physical_reservation_lasts_until_anonymous_snapshot_closes(tmp_path):
    size = 32 * 1024
    with ExitStack() as stack:
        writer, reader = reserve_snapshot(
            stack,
            size,
            host_disk_reserve_bytes=DISK_PROFILE.host_disk_reserve_bytes,
            directory=tmp_path,
        )
        fd = reader.fileno()
        assert os.fstat(fd).st_blocks * 512 >= size
        assert os.fstat(fd).st_nlink == 0
        assert not list(tmp_path.iterdir())
        with pytest.raises(OSError):
            os.write(fd, b"read-only descriptor")
        writer.write(b"1" * size)
        writer.flush()
        writer.close()
        assert reader.read() == b"1" * size
        assert os.fstat(fd).st_blocks * 512 >= size
    assert writer.closed and reader.closed
    with pytest.raises(OSError):
        os.fstat(fd)


@pytest.mark.asyncio
async def test_size_is_validated_and_reserved_before_body_is_copied(
    tmp_path, monkeypatch
):
    allocator = publication_module.mkstemp
    attempts = []

    def track_allocation(*args, **kwargs):
        attempts.append(True)
        return allocator(*args, **kwargs)

    monkeypatch.setattr(publication_module, "mkstemp", track_allocation)
    floor = DISK_PROFILE.host_disk_reserve_bytes
    monkeypatch.setattr(
        publication_module.os,
        "fstatvfs",
        lambda _: SimpleNamespace(f_frsize=4096, f_bavail=floor // 4096),
    )
    with ExitStack() as stack:

        def open_output(size):
            return reserve_snapshot(
                stack,
                size,
                host_disk_reserve_bytes=DISK_PROFILE.host_disk_reserve_bytes,
                directory=tmp_path,
            )[0]

        for size, reason in (
            (ARTIFACT_BYTES + 1, "artifact_size_limit"),
            (512, "artifact_snapshot_capacity_exceeded"),
        ):
            with pytest.raises(WorkspaceError, match=reason):
                await transfer(size.to_bytes(8, "big") + b"x" * 512, open_output)
        assert not attempts and not list(tmp_path.iterdir())


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [b"a", b"a" * 3])
async def test_declared_size_cannot_be_shorter_or_longer_than_stream(body):
    sink = BytesIO()
    with pytest.raises(WorkspaceError, match="output_changed"):
        await transfer((2).to_bytes(8, "big") + body, lambda size: sink)
    assert len(sink.getbuffer()) <= 2


def test_competing_allocations_respect_existing_physical_floor(tmp_path, monkeypatch):
    size = 2 * 1024**2
    reserve = DISK_PROFILE.host_disk_reserve_bytes
    active = []
    original_allocate = publication_module.preallocate_snapshot
    first = threading.Barrier(2, timeout=5)
    second = threading.Barrier(2, timeout=5)

    def available(_):
        blocks = sum(os.fstat(fd).st_blocks * 512 for fd in active) // 4096
        return SimpleNamespace(
            f_frsize=4096, f_bavail=(reserve + size) // 4096 - blocks
        )

    def allocate(fd, length):
        original_allocate(fd, length)
        active.append(fd)

    monkeypatch.setattr(publication_module.os, "fstatvfs", available)
    monkeypatch.setattr(publication_module, "preallocate_snapshot", allocate)

    def compete():
        with ExitStack() as stack:
            first.wait()
            try:
                reserve_snapshot(
                    stack,
                    size,
                    host_disk_reserve_bytes=DISK_PROFILE.host_disk_reserve_bytes,
                    directory=tmp_path,
                )
                outcome = "reserved"
            except WorkspaceError as exc:
                outcome = exc.code
            second.wait()
            return outcome

    with ThreadPoolExecutor(max_workers=2) as workers:
        outcomes = [workers.submit(compete) for _ in range(2)]
        assert sorted(item.result() for item in outcomes) == [
            "artifact_snapshot_capacity_exceeded",
            "reserved",
        ]
    assert len(active) == 1 and not list(tmp_path.iterdir())


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scenario", ["success", "copy_failure", "publication_failure", "cancel"]
)
async def test_publish_releases_snapshot_after_return_error_and_cancellation(
    monkeypatch, tmp_path, scenario
):
    files = []
    received = asyncio.Event()
    real_reserve = reserve_snapshot

    def reserve(stack, size, *, host_disk_reserve_bytes):
        assert host_disk_reserve_bytes == DISK_PROFILE.host_disk_reserve_bytes
        pair = real_reserve(
            stack,
            size,
            host_disk_reserve_bytes=DISK_PROFILE.host_disk_reserve_bytes,
            directory=tmp_path,
        )
        files.extend(pair)
        return pair

    @asynccontextmanager
    async def operation_lock(*args):
        yield True

    class Sessions:
        @asynccontextmanager
        async def begin(self):
            yield object()

    async def export(scope, run_id, generation, path, open_output):
        target = open_output(4)
        target.write(b"safe")
        target.flush()
        received.set()
        if scenario == "copy_failure":
            raise WorkspaceError("output_changed")
        if scenario == "cancel":
            await asyncio.Event().wait()
        return 4

    class Storage:
        bucket = "fixture"

        async def verify_artifact(self, key, size, mime, sha256, *, source):
            assert source.readable() and not source.writable()
            assert source.read() == b"safe"
            assert sha256 == hashlib.sha256(b"safe").digest()
            if scenario == "publication_failure":
                raise WorkspaceError("artifact_result_unknown")
            return object()

    monkeypatch.setattr(publication_module, "asset_verification_lock", operation_lock)
    monkeypatch.setattr(publication_module, "reserve_snapshot", reserve)
    service = ArtifactPublication(
        Sessions(),
        object(),
        SimpleNamespace(export_output=export),
        Storage(),
        platform_bytes=64,
        host_disk_reserve_bytes=DISK_PROFILE.host_disk_reserve_bytes,
    )
    monkeypatch.setattr(service, "reconcile", AsyncMock(return_value=None))
    monkeypatch.setattr(service, "reserve", AsyncMock(return_value="fixture-key"))
    monkeypatch.setattr(service, "require_execution", AsyncMock())
    monkeypatch.setattr(
        service, "finalize", AsyncMock(return_value={"artifact_id": "fixture"})
    )
    execution = SimpleNamespace(execution_id=uuid4(), run_id=1, run_generation=1)
    job = asyncio.create_task(
        service.publish(object(), execution, "outputs/report.bin", "报告")
    )
    if scenario == "cancel":
        await received.wait()
        job.cancel()
        with pytest.raises(asyncio.CancelledError):
            await job
    elif scenario in ("copy_failure", "publication_failure"):
        with pytest.raises(WorkspaceError):
            await job
    else:
        assert await job == {"artifact_id": "fixture"}
    assert len(files) == 2 and all(item.closed for item in files)
    assert not list(tmp_path.iterdir())


def test_sigkill_after_preallocation_leaves_no_named_snapshot(tmp_path):
    code = """
import os, sys, time
from contextlib import ExitStack
from app.assets.services.artifact_publication import reserve_snapshot
with ExitStack() as stack:
    writer, reader = reserve_snapshot(stack, 4 * 1024**2, host_disk_reserve_bytes=int(sys.argv[2]), directory=sys.argv[1])
    writer.write(b'x' * (1024 * 1024))
    writer.flush()
    info = os.fstat(reader.fileno())
    print(info.st_nlink, info.st_blocks * 512, flush=True)
    time.sleep(30)
"""
    with subprocess.Popen(
        [
            sys.executable,
            "-c",
            code,
            str(tmp_path),
            str(DISK_PROFILE.host_disk_reserve_bytes),
        ],
        stdout=subprocess.PIPE,
        text=True,
    ) as child:
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(child.stdout, selectors.EVENT_READ)
                assert selector.select(timeout=8)
                links, blocks = map(int, child.stdout.readline().split())
            assert links == 0 and blocks >= 4 * 1024**2
        finally:
            child.kill()
        assert child.wait(timeout=5) == -9
    assert not list(tmp_path.iterdir())
    with ExitStack() as stack:
        reserve_snapshot(
            stack,
            4 * 1024**2,
            host_disk_reserve_bytes=DISK_PROFILE.host_disk_reserve_bytes,
            directory=tmp_path,
        )


@pytest.mark.asyncio
async def test_anonymous_snapshot_reuses_real_pdf_validator(tmp_path):
    import pikepdf

    path = tmp_path / "fixture.pdf"
    with pikepdf.Pdf.new() as pdf:
        pdf.add_blank_page()
        pdf.save(path)
    data = path.read_bytes()
    with ExitStack() as stack:
        writer, reader = reserve_snapshot(
            stack,
            len(data),
            host_disk_reserve_bytes=DISK_PROFILE.host_disk_reserve_bytes,
            directory=tmp_path,
        )
        writer.write(data)
        writer.close()
        await validate_snapshot(reader, "application/pdf")
        reader.seek(0)
        assert reader.read() == data


def test_exact_maximum_snapshot_reservation_uses_real_filesystem(tmp_path):
    with ExitStack() as stack:
        writer, reader = reserve_snapshot(
            stack,
            ARTIFACT_BYTES,
            host_disk_reserve_bytes=DISK_PROFILE.host_disk_reserve_bytes,
            directory=tmp_path,
        )
        assert os.fstat(reader.fileno()).st_blocks * 512 >= ARTIFACT_BYTES
        assert writer.write(b"x") == 1
        writer.flush()
        assert not list(tmp_path.iterdir())
    assert reader.closed and writer.closed


def test_snapshot_filesystem_uses_changed_h17_profile(tmp_path, monkeypatch):
    low = DISK_PROFILE.host_disk_reserve_bytes
    enlarged = DISK_PROFILE.model_copy(update={"host_disk_reserve_bytes": 2 * low})
    actual_device = os.stat(tmp_path).st_dev
    observed = []

    def space(directory_fd):
        observed.append(os.fstat(directory_fd).st_dev)
        return SimpleNamespace(f_frsize=4096, f_bavail=(low + 1024**2) // 4096)

    monkeypatch.setattr(publication_module.os, "fstatvfs", space)
    with ExitStack() as stack:
        reserve_snapshot(
            stack, 1024**2, host_disk_reserve_bytes=low, directory=tmp_path
        )
    with (
        ExitStack() as stack,
        pytest.raises(WorkspaceError, match="artifact_snapshot_capacity_exceeded"),
    ):
        reserve_snapshot(
            stack,
            1024**2,
            host_disk_reserve_bytes=enlarged.host_disk_reserve_bytes,
            directory=tmp_path,
        )
    assert len(observed) == 3 and set(observed) == {actual_device}
