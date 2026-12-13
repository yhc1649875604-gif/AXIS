from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from io import BytesIO
from os import link, mkfifo
from threading import Event
from uuid import uuid4

import pytest

from app.workspace.services import files
from app.workspace.services.files import WorkspaceError, WorkspaceFiles


@pytest.fixture
def workspace(tmp_path):
    authority = tmp_path / "authority"
    authority.mkdir()
    return WorkspaceFiles(authority)


def test_lazy_scope_and_six_file_operations(workspace):
    with pytest.raises(WorkspaceError, match="not_found"):
        workspace.list(2, 4)
    assert list(workspace.root.iterdir()) == []
    workspace.initialize(2, 4)
    workspace.initialize(2, 4)
    text = "源文件\n示例\n".encode()
    workspace.stage_input(2, 4, "inputs/example.txt", BytesIO(text), len(text))
    with pytest.raises(WorkspaceError, match="read_only"):
        workspace.write(2, 4, "inputs/example.txt", b"not allowed")
    expected = workspace.copy(2, 4, "inputs/example.txt", "work/nested/example.txt")
    assert expected == sha256(text).hexdigest()
    with pytest.raises(WorkspaceError, match="file_exists"):
        workspace.write(2, 4, "work/nested/example.txt", b"new")
    with pytest.raises(WorkspaceError, match="match_must_be_unique"):
        workspace.edit(
            2, 4, "work/nested/example.txt", "absent", "new", expected=expected
        )
    revised = workspace.edit(
        2, 4, "work/nested/example.txt", "示例", "新新", expected=expected
    )
    with pytest.raises(WorkspaceError, match="content_conflict"):
        workspace.write(
            2,
            4,
            "work/nested/example.txt",
            b"replace",
            overwrite=True,
            expected=expected,
        )
    with pytest.raises(WorkspaceError, match="match_must_be_unique"):
        workspace.edit(2, 4, "work/nested/example.txt", "新", "new", expected=revised)
    assert workspace.read(2, 4, "work/nested/example.txt", offset=2)["lines"] == [
        {"line": 2, "text": "新新\n"}
    ]
    assert workspace.search(2, 4, "work", "新")["matches"] == [
        {"path": "work/nested/example.txt", "line": 2}
    ]
    assert "inputs/example.txt" in {
        item["path"] for item in workspace.list(2, 4, recursive=True)["entries"]
    }
    for user_id, run_id in ((2, 5), (3, 4)):
        with pytest.raises(WorkspaceError, match="not_found"):
            workspace.read(user_id, run_id, "work/nested/example.txt")


def test_paths_links_and_special_files_are_rejected(workspace, tmp_path):
    workspace.initialize(1, 2)
    workspace.write(1, 2, "work/safe.txt", b"original")
    private = tmp_path / "private"
    private.write_bytes(b"outside")
    root = workspace.root / "1/2/work"
    (root / "symbolic").symlink_to(private)
    link(private, root / "hard")
    mkfifo(root / "fifo")
    for name in ("symbolic", "hard", "fifo"):
        with pytest.raises(WorkspaceError, match="unsafe_file"):
            workspace.read(1, 2, f"work/{name}")
    for path in (
        "/work/safe.txt",
        "work/../safe.txt",
        r"work\safe.txt",
        "work/.git/config",
        "work/.env",
    ):
        with pytest.raises(WorkspaceError, match="invalid_path"):
            workspace.read(1, 2, path)
    workspace.reclaim(1, 2)
    assert private.read_bytes() == b"outside"
    assert not root.exists()


def test_result_reference_is_private_and_long_utf8_lines_are_pageable(workspace):
    workspace.initialize(1, 2)
    workspace.initialize(1, 3)
    call = uuid4()
    text = "字é abc" * 12 + "\nnext line\n"
    ref = workspace.save_result(1, 2, call, text.encode())
    assert workspace.save_result(1, 2, call, text.encode()) == ref
    with pytest.raises(WorkspaceError, match="content_conflict"):
        workspace.save_result(1, 2, call, b"different")
    assert workspace.list(1, 2)["entries"] == []
    with pytest.raises(WorkspaceError, match="not_found"):
        workspace.read(1, 3, ref)
    with pytest.raises(WorkspaceError, match="invalid_path"):
        workspace.copy(1, 2, ref, "work/rewrite")
    cursor = {}
    pieces = []
    for _ in range(100):
        result = workspace.read(1, 2, ref, byte_budget=7, limit=1, **cursor)
        pieces.extend(entry["text"] for entry in result["lines"])
        assert sum(len(entry["text"].encode()) for entry in result["lines"]) <= 7
        cursor = result["next"]
        if cursor is None:
            break
    assert cursor is None
    assert "".join(pieces) == text


def test_capacity_and_cleanup_serialize_with_access(workspace, monkeypatch):
    workspace.initialize(1, 2)
    monkeypatch.setattr(files, "WORKSPACE_BYTES", 8)
    monkeypatch.setattr(files, "WORKSPACE_FILES", 3)
    workspace.write(1, 2, "work/file", b"1234")
    with pytest.raises(WorkspaceError, match="capacity_exceeded"):
        workspace.write(1, 2, "work/bytes", b"12345")
    with pytest.raises(WorkspaceError, match="capacity_exceeded"):
        workspace.write(1, 2, "work/new/file", b"1")
    reclaiming = Event()

    def reclaim():
        reclaiming.set()
        workspace.reclaim(1, 2)

    with ThreadPoolExecutor() as pool:
        with workspace.locked_run(1, 2):
            future = pool.submit(reclaim)
            assert reclaiming.wait(2)
            assert not future.done()
        future.result(timeout=2)
    workspace.reclaim(1, 2)
    with pytest.raises(WorkspaceError, match="not_found"):
        workspace.read(1, 2, "work/file")
    workspace.root.rename(workspace.root.with_name("offline"))
    with pytest.raises(WorkspaceError, match="storage_unavailable"):
        workspace.reclaim(1, 2)


def test_reclaim_retry_does_not_acknowledge_partial_cleanup(workspace, monkeypatch):
    workspace.initialize(1, 2)
    workspace.write(1, 2, "work/file", b"retained until physical cleanup")
    original_remove = files.shutil.rmtree

    def interrupted_remove(*args, **kwargs):
        raise FileNotFoundError("descendant changed during removal")

    interrupted_remove.avoids_symlink_attacks = True
    monkeypatch.setattr(files.shutil, "rmtree", interrupted_remove)
    with pytest.raises(WorkspaceError, match="storage_unavailable"):
        workspace.reclaim(1, 2)
    assert (workspace.root / "1/2/work/file").is_file()
    with pytest.raises(WorkspaceError, match="workspace_expired"):
        workspace.initialize(1, 2)
    monkeypatch.setattr(files.shutil, "rmtree", original_remove)
    workspace.reclaim(1, 2)
    workspace.reclaim(1, 2)
    assert not (workspace.root / "1/2").exists()
    with pytest.raises(WorkspaceError, match="workspace_expired"):
        workspace.initialize(1, 2)


def test_reclaim_fences_initialization_even_if_owner_never_materialized(workspace):
    workspace.reclaim(1, 2)
    with pytest.raises(WorkspaceError, match="workspace_expired"):
        workspace.initialize(1, 2)
    workspace.initialize(1, 3)


@pytest.mark.asyncio
async def test_read_tool_pages_fit_the_serialized_budget_and_preserve_bytes(workspace):
    from types import SimpleNamespace

    from app.workspace.runtime.tools import ReadFile, WorkspaceResult, execute_files

    class LocalFileService:
        async def request(self, scope, run_id, generation, operation, **arguments):
            return workspace.read(scope.user_id, run_id, **arguments)

    workspace.initialize(1, 2)
    raw = (('正文"\\\t' * 302) + '\n' + ('第二行🧪' * 111) + '\n最后一行').encode()
    workspace.write(1, 2, "outputs/read-page.txt", raw)
    projection_budget = 734
    scope = SimpleNamespace(user_id=1)
    run = SimpleNamespace(run_id=2, run_generation=1)
    page = {"offset": 1, "column": 0}
    reconstructed = bytearray()
    for _ in range(30):
        result = await execute_files(LocalFileService(), "read", scope,
            ReadFile(path="outputs/read-page.txt", **page), execution=run, result_budget=projection_budget)
        assert len(WorkspaceResult.model_validate(result).model_dump_json().encode()) + 16 <= projection_budget
        reconstructed.extend(''.join(line["text"] for line in result["data"]["lines"]).encode())
        next_page = result["data"]["next"]
        if next_page is None:
            break
        assert (next_page["offset"], next_page["column"]) > (page["offset"], page["column"])
        page = next_page
    assert bytes(reconstructed) == raw
