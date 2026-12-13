"""P5.02 authorization and P5.03 projection with isolated PostgreSQL."""

import hashlib
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from psycopg.conninfo import make_conninfo
from sqlalchemy import text
from test_agent_runs_migration import (
    ledger_sessions as ledger_sessions,
    pg16 as pg16,
    run_sessions as run_sessions,
    start_ledger_run,
)
from test_artifact_publication import artifact_sessions as artifact_sessions

from app.assets.clients.asset_oss_reader import AssetObjectUnsupported
from app.assets.models.artifact import Artifact
from app.assets.models.asset import Asset
from app.assets.repositories.asset_repository import asset_verification_lock, get_ready_asset
from app.assets.services.asset_verification_service import AssetVerificationBusy, AssetVerificationService
from app.core.asset_errors import AssetNotFoundError
from app.harness.services.harness_events import HarnessEvents


@pytest.mark.asyncio
async def test_artifact_user_access_ownership_state_lock_and_large_download(artifact_sessions):
    sessions, refs = artifact_sessions
    engine = sessions.kw["bind"]
    scope, run = await start_ledger_run(sessions, refs)
    now = datetime.now(UTC)
    payload = b"axis fixture" * (1024 * 1024)
    digest = hashlib.sha256(payload).digest()
    asset_id, draft_id = uuid4(), uuid4()

    class ObjectFixture:
        bucket = "fixture"

        async def prepare_artifact_delete(self, key, expected, sha256):
            assert expected.version is None
            raise AssetObjectUnsupported

        async def download(self, key, expected, target):
            assert key == f"artifacts/{scope.user_id}/{asset_id}"
            assert expected.size == len(payload)
            target.write_bytes(payload)
            return digest

    access = AssetVerificationService(session_factory=sessions, lock_engine=engine, reader=ObjectFixture())
    try:
        async with sessions.begin() as db:
            for identifier, published in ((asset_id, True), (draft_id, False)):
                db.add(Asset(
                    id=identifier, user_id=scope.user_id, bucket="fixture",
                    object_key=f"artifacts/{scope.user_id}/{identifier}",
                    declared_mime_type="application/octet-stream", declared_size_bytes=len(payload),
                    mime_type="application/octet-stream", size_bytes=len(payload), status="ready",
                    oss_etag='"fixture"', verified_sha256=digest, upload_expires_at=now,
                ))
                await db.flush()
                db.add(Artifact(
                    asset_id=identifier, run_id=run.id, execution_id=uuid4(),
                    filename="report.bin", title="验收", published_at=now if published else None,
                    expected_sha256=None if published else digest,
                ))
        listed = await access.list_artifacts(scope.user_id, before=None, limit=1)
        assert [item["artifact_id"] for item in listed["items"]] == [asset_id]
        assert listed["next_cursor"] is None
        with pytest.raises(AssetNotFoundError):
            await access.artifact_info(refs["other_id"], asset_id)
        with pytest.raises(AssetNotFoundError):
            await access.artifact_info(scope.user_id, draft_id)
        async with sessions() as db:
            assert await get_ready_asset(db, user_id=scope.user_id, asset_id=asset_id) is None
        with pytest.raises(AssetObjectUnsupported):
            async with access.open_artifact(scope.user_id, asset_id, preview=True):
                pytest.fail("oversized preview accepted")
        async with access.open_artifact(scope.user_id, asset_id, preview=False) as (path, metadata):
            assert metadata["size_bytes"] == len(payload)
            assert path.stat().st_size == len(payload)
            async with asset_verification_lock(engine, asset_id) as locked:
                assert not locked
            with pytest.raises(AssetVerificationBusy):
                async with access.open_artifact(scope.user_id, asset_id, preview=False):
                    pytest.fail("parallel artifact operation accepted")
        assert not path.exists()
        assert await access.delete_artifact(scope.user_id, asset_id) == "cleanup_pending"
        assert (await access.artifact_info(scope.user_id, asset_id))["available"] is False
        with pytest.raises(AssetNotFoundError):
            async with access.open_artifact(scope.user_id, asset_id, preview=False):
                pytest.fail("deleted artifact was accepted")
        async with sessions() as db:
            assert (await db.get(Asset, asset_id)).status == "ready"
        assert (await access.list_artifacts(scope.user_id, before=None, limit=1))["items"] == []
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_inspection_pages_authorized_metadata_without_event_payload(artifact_sessions):
    sessions, refs = artifact_sessions
    engine = sessions.kw["bind"]
    scope, run = await start_ledger_run(sessions, refs)
    conninfo = make_conninfo(host=engine.url.query["host"], dbname=engine.url.database, user="run_test")
    events = HarnessEvents(sessions, conninfo, include_interactions=True)
    try:
        async with sessions.begin() as db:
            await db.execute(text("""
                INSERT INTO agent.run_events (root_run_id, seq, run_id, event_type, data)
                SELECT :id, x, :id, 'tool.completed', '{"operation":"read_file","result":"private fixture"}'::jsonb
                FROM generate_series(1, 25) AS x
            """), {"id": run.id})
            await db.execute(text("UPDATE agent.agent_runs SET last_event_seq = 25 WHERE id = :id"), {"id": run.id})
        current = await events.inspection(scope, run.id)
        data = current["observation"]
        assert current["cursor"] == 25 and current["data"]["status"] == "running"
        assert data["statistics"]["published_artifacts"] == 0
        assert data["statistics"]["input_tokens"] is None
        assert data["logs"]["next_cursor"] == 6
        assert [row["seq"] for row in data["logs"]["items"]] == list(range(25, 5, -1))
        assert all("data" not in row and "result" not in row for row in data["logs"]["items"])
        older = (await events.inspection(scope, run.id, before=6))["observation"]["logs"]
        assert [row["seq"] for row in older["items"]] == [5, 4, 3, 2, 1]
        assert older["next_cursor"] is None
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_terminal_outputs_survive_deleted_conversation_and_publish_once(artifact_sessions, pg16, tmp_path, monkeypatch):
    from app.assets.clients.asset_oss_reader import ObjectSnapshot
    from app.assets.services.artifact_publication import ArtifactPublication
    from app.conversation.services.conversation_service import delete_conversation
    from app.core.agent_run_state import RunProtocol
    from app.harness.models.agent_run import AgentRun
    from app.harness.services.agent_run_service import AgentRunService
    from app.workspace.services.files import WorkspaceError, WorkspaceFiles
    from app.workspace.services.workspace import WorkspaceService
    from test_workspace_harness import migrate_fixture

    sessions, refs = artifact_sessions
    engine = sessions.kw["bind"]
    migrate_fixture(pg16, sessions)
    scope, run = await start_ledger_run(sessions, refs)
    files = WorkspaceFiles(tmp_path)
    files.initialize(scope.user_id, run.id)
    files.write(scope.user_id, run.id, "outputs/report.txt", b"retained result")
    files.write(scope.user_id, run.id, "outputs/keep.txt", b"another file")
    files.write(scope.user_id, run.id, "work/private.txt", b"intermediate")

    class LocalTransport:
        async def request(self, operation, user_id, run_id, **arguments):
            if operation == "export_output":
                callback = arguments.pop("output")
                path = arguments["path"]
                (entry,) = [entry for entry in files.list(user_id, run_id, "outputs")["entries"] if entry["path"] == path]
                size = entry["size"]
                target = callback(size)
                files.export_output(user_id, run_id, path, target)
                target.flush()
                return size
            return getattr(files, operation)(user_id, run_id, **arguments)

    uploads = {}

    class ObjectFixture:
        bucket = "fixture"

        async def verify_artifact(self, key, size, mime, digest, *, source):
            if source is not None:
                assert key not in uploads
                uploads[key] = source.read()
                return None  # The stored object is only found by the next identity check.
            if key not in uploads:
                return None
            assert hashlib.sha256(uploads[key]).digest() == digest
            return ObjectSnapshot('"fixture"', size, mime, None)

    workspace = WorkspaceService(sessions, LocalTransport())
    publication = ArtifactPublication(sessions, engine, workspace, ObjectFixture(), platform_bytes=2048, host_disk_reserve_bytes=1024 ** 2)
    try:
        await workspace.ensure(scope, run.id, run.generation)
        await AgentRunService(sessions).complete(scope, run.id, run.generation,
            [{"type": "text", "text": "finished before user publication"}],
            protocol=RunProtocol.HARNESS, result_completeness="complete")
        async with sessions() as db:
            await delete_conversation(db, scope.conversation_id, scope.user_id)
        listed = await workspace.retained_runs(scope.user_id, before=None, limit=1)
        assert listed["runs"][0]["run_id"] == run.id
        assert await workspace.retained_runs(refs["other_id"], before=None, limit=1) == {"runs": [], "next_cursor": None}
        assert {row["path"] for row in (await workspace.retained_files(scope.user_id, run.id))["entries"]} == {
            "outputs/report.txt", "outputs/keep.txt",
        }
        async with workspace.retained_output(scope.user_id, run.id) as backend:
            async with sessions.begin() as db:
                with pytest.raises(WorkspaceError, match="workspace_in_use"):
                    await workspace.begin_reclaim(db, run.id, datetime.now(UTC))
            await backend.request("discard_output", scope.user_id, run.id, path="outputs/keep.txt")
        assert (await workspace.retained_files(scope.user_id, run.id))["entries"][0]["path"] == "outputs/report.txt"
        request_id = uuid4()
        with pytest.raises(WorkspaceError, match="artifact_result_unknown"):
            await publication.publish_retained(scope.user_id, run.id, request_id, "outputs/report.txt", "保留成果", sensitive_values=())
        with pytest.raises(WorkspaceError, match="workspace_in_use"):
            await workspace.retained_files(scope.user_id, run.id)
        first = await publication.publish_retained(scope.user_id, run.id, request_id, "outputs/report.txt", "保留成果", sensitive_values=())
        again = await publication.publish_retained(scope.user_id, run.id, request_id, "outputs/report.txt", "保留成果", sensitive_values=())
        assert first == again and len(uploads) == 1
        async with sessions() as db:
            closed = await db.get(AgentRun, run.id)
            assert closed.status == "completed" and closed.conversation_id is None
            assert await db.scalar(text("SELECT count(*) FROM agent.run_executions WHERE run_id=:run"), {"run": run.id}) == 0
        from datetime import timedelta
        from sqlalchemy import func, literal
        from app.workspace.repositories import workspace_state

        for offset, visible in [(timedelta(days=6, hours=23), True), (timedelta(days=7), False),
                                (timedelta(days=7, seconds=1), False)]:
            with monkeypatch.context() as clock:
                clock.setattr(workspace_state, "func", type("Clock", (), {
                    "clock_timestamp": staticmethod(lambda: literal(closed.finished_at + offset)),
                    "coalesce": staticmethod(func.coalesce),
                })())
                assert bool((await workspace.retained_runs(scope.user_id, before=None, limit=1))["runs"]) is visible
                if visible:
                    assert (await workspace.retained_files(scope.user_id, run.id))["entries"]
                else:
                    with pytest.raises(WorkspaceError, match="workspace_expired"):
                        await workspace.retained_files(scope.user_id, run.id)
                    with pytest.raises(WorkspaceError, match="workspace_expired"):
                        await publication.publish_retained(scope.user_id, run.id, uuid4(),
                                                           "outputs/report.txt", "已过期", sensitive_values=())
    finally:
        await engine.dispose()


def test_artifact_import_stream_creates_independent_input(tmp_path):
    import json
    import subprocess
    import sys

    from app.workspace.services.files import WorkspaceFiles

    workspace = WorkspaceFiles(tmp_path)
    workspace.initialize(1, 2)
    payload = b"artifact-attachment" * 200_000
    header = json.dumps({"user_id": 1, "run_id": 2, "operation": "stage_input",
                         "arguments": {"path": "inputs/archive.bin", "size": len(payload), "source_sha256": hashlib.sha256(payload).hexdigest()}}).encode()
    request = len(header).to_bytes(4, "big") + header + payload
    command = [sys.executable, "-m", "app.workspace.workers.files_worker", str(tmp_path), "--binary-input"]
    result = subprocess.run(command, input=request, capture_output=True, check=True)
    assert json.loads(result.stdout) == {"result": hashlib.sha256(payload).hexdigest()}
    path = tmp_path / "1/2/inputs/archive.bin"
    assert path.read_bytes() == payload
    result = subprocess.run(command, input=request, capture_output=True, check=True)
    assert json.loads(result.stdout) == {"result": hashlib.sha256(payload).hexdigest()}
    result = subprocess.run(command, input=request[:-1] + b"!", capture_output=True, check=True)
    assert json.loads(result.stdout) == {"error": "source_changed"}
    assert path.read_bytes() == payload


@pytest.mark.asyncio
async def test_http_sse_polls_missed_notify_reconnects_and_keeps_run_alive(artifact_sessions):
    import asyncio
    import socket
    from types import SimpleNamespace

    import httpx
    import uvicorn
    from fastapi import FastAPI

    from app.auth.dependencies.current_user import get_current_user
    from app.harness.models.agent_run import AgentRun
    from app.harness.routers.agent_chat_controller import router

    sessions, refs = artifact_sessions
    engine = sessions.kw["bind"]
    scope, run = await start_ledger_run(sessions, refs)
    conninfo = make_conninfo(host=engine.url.query["host"], dbname=engine.url.database, user="run_test")
    events = HarnessEvents(sessions, conninfo, include_interactions=True)
    app = FastAPI()
    app.include_router(router)
    app.state.agent_service = SimpleNamespace(events=events)
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=scope.user_id)

    async def scan(lines, target):
        async for line in lines:
            if line == target:
                return
        pytest.fail(f"stream closed before {target}")

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        # Keep the test server from reconfiguring logging for later tests.
        server = uvicorn.Server(uvicorn.Config(app, lifespan="off", log_config=None, log_level=None))
        task = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            async with asyncio.timeout(5):
                while not server.started:
                    await asyncio.sleep(0.01)
            root = f"/conversations/{scope.conversation_id}/runs/{run.id}"
            async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{listener.getsockname()[1]}") as client:
                response = await client.get(f"{root}/inspection")
                assert response.status_code == 200 and response.json()["cursor"] == 0
                async with client.stream("GET", f"{root}/events", headers={"Last-Event-ID": "0"}) as stream:
                    lines = stream.aiter_lines()
                    await asyncio.wait_for(scan(lines, "event: run.snapshot"), 3)
                    async with sessions.begin() as db:
                        # Record the reliable event without issuing NOTIFY.
                        assert await events.append(db, scope, run.id, run.generation) == 1
                    await asyncio.wait_for(scan(lines, "id: 1"), 4)
                async with sessions.begin() as db:
                    assert (await db.get(AgentRun, run.id)).status == "running"
                    assert await events.append(db, scope, run.id, run.generation) == 2
                async with client.stream("GET", f"{root}/events", headers={"Last-Event-ID": "1"}) as stream:
                    async with asyncio.timeout(4):
                        async for line in stream.aiter_lines():
                            if line.startswith("id: "):
                                assert line == "id: 2"
                                break
                        else:
                            pytest.fail("reconnect did not resume from the supplied cursor")
        finally:
            server.should_exit = True
            await asyncio.wait_for(task, 5)
            await engine.dispose()


@pytest.mark.asyncio
async def test_artifact_http_large_download_and_delete_recovery(artifact_sessions, monkeypatch):
    import asyncio
    from types import SimpleNamespace

    import httpx
    from fastapi import FastAPI
    from sqlalchemy.exc import DBAPIError

    from app.assets.repositories.artifact_repository import artifact_usage
    from app.assets.routers.asset_controller import get_asset_service, router
    from app.assets.services.asset_service import AssetService
    from app.assets.services.asset_verification_service import DELETE_VERIFIED
    from app.auth.dependencies.current_user import get_current_user

    sessions, refs = artifact_sessions
    engine = sessions.kw['bind']
    scope, run = await start_ledger_run(sessions, refs)
    asset_id = uuid4()
    data = b'0123456789ab' * (1024 * 1024)
    digest = hashlib.sha256(data).digest()
    spooled = []
    present = True
    deletes = 0

    class ObjectFixture:
        bucket = 'fixture'

        async def download(self, key, expected, target):
            assert present and expected.size == len(data)
            spooled.append(target)
            target.write_bytes(data)
            return digest

        async def prepare_artifact_delete(self, key, expected, sha256):
            assert expected.version is None and sha256 == digest
            return present

        async def delete_verified_artifact(self, key, expected):
            nonlocal present, deletes
            async with sessions() as db:
                assert (await db.get(Asset, asset_id)).verification_error == DELETE_VERIFIED
            present = False
            deletes += 1

    access = AssetVerificationService(session_factory=sessions, lock_engine=engine, reader=ObjectFixture())
    app = FastAPI()
    app.include_router(router)
    app.state.artifact_delivery_enabled = True
    app.state.verified_assets = access
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=scope.user_id)
    app.dependency_overrides[get_asset_service] = lambda: AssetService(session_factory=sessions, sts_service=None, oss_client=None)
    url = f'/api/assets/artifacts/{asset_id}'
    timestamp = datetime.now(UTC)
    try:
        async with sessions.begin() as db:
            db.add(Asset(id=asset_id, user_id=scope.user_id, bucket='fixture',
                         object_key=f'artifacts/{scope.user_id}/{asset_id}', declared_mime_type='application/octet-stream',
                         declared_size_bytes=len(data), mime_type='application/octet-stream', size_bytes=len(data),
                         status='ready', oss_etag='"fixture"', verified_sha256=digest, upload_expires_at=timestamp))
            await db.flush()
            db.add(Artifact(asset_id=asset_id, run_id=run.id, execution_id=uuid4(),
                             filename='payload.bin', title='回归', published_at=timestamp))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
            assert (await client.get(url + '/content?preview=true')).status_code == 413
            response = await client.get(url + '/content')
            assert response.status_code == 200 and hashlib.sha256(response.content).digest() == digest
            assert not spooled[-1].exists()

            first_chunk = asyncio.Event()
            disconnect = asyncio.Event()
            sizes = []

            async def receive():
                await disconnect.wait()
                return {'type': 'http.disconnect'}

            async def send(message):
                if message['type'] == 'http.response.body':
                    sizes.append(len(message['body']))
                    first_chunk.set()
                    await disconnect.wait()

            download = asyncio.create_task(app(
                {'type': 'http', 'asgi': {'spec_version': '2.3'}, 'method': 'GET',
                 'path': url + '/content', 'query_string': b'', 'headers': [], 'scheme': 'http'},
                receive, send,
            ))
            try:
                await asyncio.wait_for(first_chunk.wait(), 3)
                assert sizes == [64 * 1024]
                assert (await client.delete(url)).status_code == 409
            finally:
                disconnect.set()
                await asyncio.wait_for(download, 3)
            assert not spooled[-1].exists() and deletes == 0
            assert (await client.get(f'/api/assets/{asset_id}')).status_code == 404
            assert (await client.get(f'/api/assets/{asset_id}/content')).status_code == 404
            assert (await client.post(f'/api/assets/{asset_id}/complete')).status_code == 404

            from app.assets.routers.asset_controller import VerifiedFileResponse

            init = VerifiedFileResponse.__init__

            def short_response(self, *args, **kwargs):
                init(self, *args, **(kwargs | {'transfer_timeout': 0.03}))

            async def blocked():
                await asyncio.Future()

            async def slow_send(message):
                if message['type'] == 'http.response.body':
                    await blocked()

            with monkeypatch.context() as patch:
                patch.setattr(VerifiedFileResponse, '__init__', short_response)
                with pytest.raises(TimeoutError):
                    await app({'type': 'http', 'asgi': {'spec_version': '2.3'}, 'method': 'GET',
                               'path': url + '/content', 'query_string': b'', 'headers': [], 'scheme': 'http'},
                              blocked, slow_send)
            assert not spooled[-1].exists()

        async with sessions.begin() as db:
            await db.execute(text("""
                CREATE FUNCTION deny_fixture_settlement() RETURNS trigger LANGUAGE plpgsql AS $$
                BEGIN IF NEW.status = 'expired' THEN RAISE EXCEPTION 'synthetic settlement failure'; END IF;
                RETURN NEW; END $$;
            """))
            await db.execute(text('CREATE TRIGGER deny_fixture_settlement BEFORE UPDATE ON agent.assets FOR EACH ROW EXECUTE FUNCTION deny_fixture_settlement()'))
        with pytest.raises(DBAPIError):
            await access.delete_artifact(scope.user_id, asset_id)
        async with sessions.begin() as db:
            assert (await artifact_usage(db, run.id, scope.user_id))[1:] == (len(data), len(data))
            assert (await db.get(Asset, asset_id)).verification_error == DELETE_VERIFIED
            await db.execute(text('DROP TRIGGER deny_fixture_settlement ON agent.assets'))
        assert await access.delete_artifact(scope.user_id, asset_id) == 'deleted'
        assert await access.delete_artifact(scope.user_id, asset_id) == 'deleted'
        assert deletes == 1
        async with sessions() as db:
            assert tuple(await artifact_usage(db, run.id, scope.user_id)) == (1, 0, 0)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_linux_file_worker_import_and_artifact_after_source_cleanup(artifact_sessions, pg16, monkeypatch):
    import asyncio
    import os
    from datetime import timedelta
    from types import SimpleNamespace

    import httpx
    from fastapi import FastAPI
    from langgraph.checkpoint.base import empty_checkpoint
    from sqlalchemy import select

    from app.assets.routers.asset_controller import router
    from app.auth.dependencies.current_user import get_current_user
    from app.conversation.models.conversation import Conversation
    from app.conversation.services.conversation_service import delete_conversation
    from app.core.agent_run_state import RunProtocol
    from app.harness.models.agent_run import AgentRun
    from app.harness.repositories.agent_run_repository import RunScope
    from app.harness.repositories.harness_checkpointer import open_harness_checkpointer
    from app.harness.services.agent_run_service import AgentRunService
    from app.harness.services.harness_scheduling import HarnessScheduling
    from app.harness.workers import harness_cleanup
    from app.workspace.clients.remote_files import RemoteWorkspaceFiles
    from app.workspace.repositories.workspace_state import runs
    from app.workspace.services.workspace import WorkspaceService
    from test_agent_runs_migration import chat_request
    from test_workspace_harness import migrate_fixture

    root = os.getenv('AXIS_P5_REVIEW_LINUX_ROOT')
    image = os.getenv('AXIS_P5_REVIEW_LINUX_IMAGE')
    if not root or not image:
        pytest.skip('requires a disposable Linux Workspace root and reviewed image')
    assert root.startswith('/tmp/axis-p5-review.')
    sessions, refs = artifact_sessions
    engine = sessions.kw['bind']
    migrate_fixture(pg16, sessions)
    scope, run = await start_ledger_run(sessions, refs)
    service = AgentRunService(sessions)
    files = RemoteWorkspaceFiles('axis-test.invalid', root, image)
    workspace = WorkspaceService(sessions, files)
    conninfo = make_conninfo(host=engine.url.query['host'], dbname=engine.url.database, user='run_test')
    asset_id = uuid4()
    original = b'isolated Linux import and source cleanup'
    digest = hashlib.sha256(original).digest()
    now = datetime.now(UTC)

    class ObjectFixture:
        bucket = 'fixture'

        async def download(self, key, expected, target):
            assert key == f'artifacts/{scope.user_id}/{asset_id}' and expected.size == len(original)
            target.write_bytes(original)
            return digest

    app = FastAPI()
    app.include_router(router)
    app.state.artifact_delivery_enabled = True
    app.state.verified_assets = AssetVerificationService(session_factory=sessions, lock_engine=engine, reader=ObjectFixture())
    app.state.terminal_workspace = workspace
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=scope.user_id)
    url = f'/api/assets/artifacts/{asset_id}'
    try:
        await workspace.request(scope, run.id, run.generation, 'write', path='outputs/original.txt', content=original)
        async with sessions.begin() as db:
            db.add(Asset(id=asset_id, user_id=scope.user_id, bucket='fixture',
                         object_key=f'artifacts/{scope.user_id}/{asset_id}', declared_mime_type='text/plain',
                         declared_size_bytes=len(original), mime_type='text/plain', size_bytes=len(original),
                         status='ready', oss_etag='"fixture"', verified_sha256=digest, upload_expires_at=now))
            await db.flush()
            db.add(Artifact(asset_id=asset_id, run_id=run.id, execution_id=uuid4(),
                            filename='origin.txt', title='源会话产物', published_at=now))
            separate = Conversation(user_id=scope.user_id, title='导入目标', model_id='qwen')
            db.add(separate)
            await db.flush()
            target = RunScope(scope.user_id, separate.id)
        accepted = await HarnessScheduling(service, validate=lambda *_: None).submit(target, chat_request(), kind='start')
        target_run = await service.claim(target, accepted.run_id, timedelta(minutes=2), protocol=RunProtocol.HARNESS)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
            arguments = {'conversation_id': target.conversation_id, 'run_id': target_run.id}
            stage_started = asyncio.Event()
            release = asyncio.Event()
            original_request = files.request

            async def hold_stage(operation, *args, **kwargs):
                if operation == 'stage_input':
                    stage_started.set()
                    await release.wait()
                return await original_request(operation, *args, **kwargs)

            with monkeypatch.context() as patch:
                patch.setattr(files, 'request', hold_stage)
                task = asyncio.create_task(client.post(url + '/import', json=arguments))
                try:
                    await asyncio.wait_for(stage_started.wait(), 10)
                    assert (await client.delete(url)).status_code == 409
                finally:
                    release.set()
                    first = await asyncio.wait_for(task, 10)
            assert first.status_code == 200, first.text
            second = await client.post(url + '/import', json=arguments)
            assert second.json() == first.json()
            path = first.json()['path']
            assert path.startswith('inputs/artifact-')
            listing = await files.request('list', target.user_id, target_run.id, path='inputs')
            assert [entry['path'] for entry in listing['entries']] == [path]
            assert (await files.request('read', target.user_id, target_run.id, path=path))['lines'][0]['text'].encode() == original
            forbidden = await client.post(url + '/import', json={**arguments, 'conversation_id': refs['other_conversation_id']})
            assert forbidden.status_code == 404

            events = HarnessEvents(sessions, conninfo)
            async with open_harness_checkpointer(conninfo) as saver:
                config = await saver.aput({'configurable': {'thread_id': str(run.id), 'checkpoint_ns': ''}},
                                         empty_checkpoint(), {'source': 'input', 'step': 0, 'parents': {}}, {})
                await service.complete(scope, run.id, run.generation, [{'type': 'text', 'text': '文件已登记'}],
                                       protocol=RunProtocol.HARNESS, result_completeness='complete')
                async with sessions() as db:
                    await delete_conversation(db, scope.conversation_id, scope.user_id)
                retained = await workspace.retained_runs(scope.user_id, before=None, limit=10)
                assert run.id in {item['run_id'] for item in retained['runs']}
                # Advance only the isolated cleanup cutoff. The source Run remains terminal.
                monkeypatch.setattr(harness_cleanup, 'HISTORY_AGE', timedelta(seconds=0))
                await harness_cleanup.cleanup_terminal_history(sessions, saver, events.preview, workspace=workspace)
                await harness_cleanup.cleanup_terminal_history(sessions, saver, events.preview, workspace=workspace)
                assert await saver.aget_tuple(config) is None
            async with sessions() as db:
                assert (await db.get(AgentRun, run.id)).conversation_id is None
                assert await db.scalar(select(runs.c.workspace_state).where(runs.c.id == run.id)) == 'reclaimed'
            listed = await client.get('/api/assets/artifacts')
            assert [item['artifact_id'] for item in listed.json()['items']] == [str(asset_id)]
            downloaded = await client.get(url + '/content')
            assert downloaded.status_code == 200 and hashlib.sha256(downloaded.content).digest() == digest
            assert (await files.request('read', target.user_id, target_run.id, path=path))['lines'][0]['text'].encode() == original
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_inspection_expires_persisted_checkpoint_at_exactly_seven_days(artifact_sessions, monkeypatch):
    from datetime import timedelta

    from langgraph.checkpoint.base import empty_checkpoint

    from app.core.agent_run_state import RunProtocol
    from app.harness.models.agent_run import AgentRun
    from app.harness.repositories import harness_checkpointer
    from app.harness.services import harness_events
    from app.harness.services.agent_run_service import AgentRunService

    sessions, refs = artifact_sessions
    engine = sessions.kw['bind']
    scope, run = await start_ledger_run(sessions, refs)
    conninfo = make_conninfo(host=engine.url.query['host'], dbname=engine.url.database, user='run_test')
    events = HarnessEvents(sessions, conninfo, include_interactions=True)
    item = {'id': 'real-checkpoint', 'status': 'completed', 'content': '已执行的内容'}
    cp = empty_checkpoint()
    cp['channel_values'] = {'planning_completed': True, 'planning_mode': 'required', 'todos': [item]}
    cp['channel_versions'] = {key: '1' for key in cp['channel_values']}
    try:
        async with harness_checkpointer.open_harness_checkpointer(conninfo) as saver:
            config = await saver.aput({'configurable': {'thread_id': str(run.id), 'checkpoint_ns': ''}}, cp,
                                     {'source': 'input', 'step': 0, 'parents': {}}, cp['channel_versions'])
            await AgentRunService(sessions).complete(scope, run.id, run.generation, [{'type': 'text', 'text': '通过'}],
                                                    protocol=RunProtocol.HARNESS, result_completeness='complete')
            async with sessions() as db:
                finished_at = (await db.get(AgentRun, run.id)).finished_at

            class Clock(datetime):
                offset = timedelta(days=6, hours=23)

                @classmethod
                def now(cls, tz=None):
                    return finished_at + cls.offset

            monkeypatch.setattr(harness_events, 'datetime', Clock)
            result = await events.inspection(scope, run.id)
            assert result['history_available'] and result['todos'] == [item]

            def forbidden_read(_):
                pytest.fail('expired inspection read a still-retained Checkpoint')

            monkeypatch.setattr(harness_checkpointer, 'open_harness_checkpointer', forbidden_read)
            for offset in (timedelta(days=7), timedelta(days=7, seconds=1)):
                Clock.offset = offset
                result = await events.inspection(scope, run.id)
                assert not result['history_available'] and not result['planning_available']
                assert result['todos'] == result['approvals'] == []
                assert result['observation']['logs'] is None and result['data']['status'] == 'completed'
            assert await saver.aget_tuple(config) is not None
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_inspection_measures_union_of_actual_parent_child_execution(artifact_sessions):
    from datetime import timedelta

    from app.harness.models.run_execution import RunExecution

    sessions, refs = artifact_sessions
    engine = sessions.kw['bind']
    scope, run = await start_ledger_run(sessions, refs)
    conninfo = make_conninfo(host=engine.url.query['host'], dbname=engine.url.database, user='run_test')
    events = HarnessEvents(sessions, conninfo, include_interactions=True)
    t0 = datetime.now(UTC) - timedelta(minutes=2)
    try:
        async with sessions.begin() as db:
            child = await db.scalar(text("""
                INSERT INTO agent.agent_runs (user_id, conversation_id, source_conversation_id,
                    parent_run_id, model_id, protocol_version, client_request_id, request_fingerprint,
                    status, generation, lease_expires_at, delegate_execution_id, subagent_spec)
                SELECT user_id, conversation_id, source_conversation_id, id, model_id, 2,
                    :key, repeat('0', 64), 'running', 1, lease_expires_at, :key, '{"name":"并行任务"}'::jsonb
                FROM agent.agent_runs WHERE id = :root RETURNING id
            """), {'root': run.id, 'key': uuid4()})
            for n, (owner, kind, status, start, end) in enumerate([
                (run.id, 'model', 'succeeded', 0, 10),
                (child, 'tool', 'failed', 5, 15),
                (child, 'tool', 'succeeded', 25, 30),
                (run.id, 'tool', 'waiting', None, None),
                (run.id, 'tool', 'running', 31, None),
            ]):
                db.add(RunExecution(execution_id=uuid4(), run_id=owner, attempt=1, kind=kind,
                    invocation_key=f'{n:064x}', operation='qwen' if kind == 'model' else 'read_file',
                    run_generation=run.generation, status=status, created_at=t0,
                    started_at=t0 + timedelta(seconds=start) if start is not None else None,
                    finished_at=t0 + timedelta(seconds=end) if end is not None else None,
                    reserved_tokens=80 if kind == 'model' else 0,
                    actual_input_tokens=15 if kind == 'model' else None,
                    actual_output_tokens=7 if kind == 'model' else None,
                    result={} if status == 'succeeded' else None,
                    error_code='safe_retry' if status == 'failed' else None))
        root = (await events.inspection(scope, run.id))['observation']['statistics']
        assert root['effective_execution_seconds'] == 20
        assert root['tool_attempts'] == 3 and root['model_attempts'] == 1
        assert (root['input_tokens'], root['output_tokens']) == (15, 7)
        assert [entry['operation'] for entry in root['active']] == ['read_file']
        local = (await events.inspection(scope, child))['observation']['statistics']
        assert local['effective_execution_seconds'] == 15 and local['model_attempts'] == 0
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_upload_sts_can_only_issue_an_exact_ordinary_asset_key(monkeypatch):
    import json
    from types import SimpleNamespace

    from app.assets.clients.sts_service import StsService
    from app.core.config import settings

    monkeypatch.setattr(settings, "oss_bucket", "fixture")
    seen = []

    def assume(request):
        seen.append(json.loads(request.policy))
        return SimpleNamespace(body=SimpleNamespace(credentials=SimpleNamespace(
            access_key_id='synthetic', access_key_secret='synthetic', security_token='synthetic', expiration='fixture',
        )))

    sts = StsService()
    monkeypatch.setattr(sts, '_assume_role', assume)
    with pytest.raises(ValueError):
        await sts.issue_upload_credentials(object_key=f'artifacts/1/{uuid4()}')
    assert not seen
    key = f'assets/1/{uuid4()}.png'
    await sts.issue_upload_credentials(object_key=key)
    assert seen[0]['Statement'] == [{'Effect': 'Allow', 'Action': ['oss:PutObject'], 'Resource': [f'acs:oss:*:*:fixture/{key}']}]


@pytest.mark.asyncio
async def test_independent_processes_commit_a_single_root_event_order(artifact_sessions):
    import asyncio
    import sys

    sessions, refs = artifact_sessions
    engine = sessions.kw['bind']
    scope, run = await start_ledger_run(sessions, refs)
    conninfo = make_conninfo(host=engine.url.query['host'], dbname=engine.url.database, user='run_test')
    events = HarnessEvents(sessions, conninfo)
    worker = '''
import asyncio, sys
from pydantic_settings import BaseSettings
original = BaseSettings.__init__
def isolate(self, *args, **kwargs):
    kwargs['_env_file'] = None
    original(self, *args, **kwargs)
BaseSettings.__init__ = isolate
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from app.harness.repositories.agent_run_repository import RunScope
from app.harness.services.harness_events import HarnessEvents
async def main():
    url, info, user, conversation, run, generation = sys.argv[1:]
    engine = create_async_engine(url)
    sessions = async_sessionmaker(engine)
    events = HarnessEvents(sessions, info)
    try:
        async with sessions.begin() as db:
            print('ready', flush=True)
            seq = await events.append(db, RunScope(int(user), int(conversation)), int(run), int(generation))
        print(seq, flush=True)
    finally:
        await engine.dispose()
asyncio.run(main())
'''
    processes = []
    try:
        async with sessions.begin() as db:
            assert await events.append(db, scope, run.id, run.generation) == 1
            for _ in range(2):
                job = await asyncio.create_subprocess_exec(sys.executable, '-c', worker,
                    engine.url.render_as_string(), conninfo, str(scope.user_id), str(scope.conversation_id),
                    str(run.id), str(run.generation), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
                processes.append(job)
                assert await asyncio.wait_for(job.stdout.readline(), 4) == b'ready\n'
            assert (await events.inspection(scope, run.id))['cursor'] == 0
        observed = []
        for job in processes:
            output, errors = await asyncio.wait_for(job.communicate(), 5)
            assert job.returncode == 0, errors.decode()
            observed.append(int(output))
        assert sorted(observed) == [2, 3]
        assert [row['seq'] for row in await events._page(scope, run.id, 0)] == [1, 2, 3]
    finally:
        for job in processes:
            if job.returncode is None:
                job.kill()
                await job.wait()
        await engine.dispose()


@pytest.mark.asyncio
async def test_delete_missing_artifact_without_prior_proof_preserves_capacity(artifact_sessions):
    from contextlib import nullcontext
    from types import SimpleNamespace
    from unittest.mock import Mock

    import alibabacloud_oss_v2 as oss

    from app.assets.clients.asset_oss_reader import OssAssetReader
    from app.assets.repositories.artifact_repository import artifact_usage

    sessions, refs = artifact_sessions
    engine = sessions.kw['bind']
    scope, run = await start_ledger_run(sessions, refs)
    asset_id = uuid4()
    key = f'artifacts/{scope.user_id}/{asset_id}'
    payload = b'previously verified bytes'
    now = datetime.now(UTC)
    sdk = SimpleNamespace(
        get_bucket_versioning=Mock(return_value=SimpleNamespace(status_code=200, version_status=None)),
        head_object=Mock(side_effect=oss.exceptions.OperationError(
            name='HeadObject', error=SimpleNamespace(status_code=404, code='NoSuchKey', request_id='fixture-missing'),
        )),
        get_object=Mock(),
        delete_object=Mock(),
    )
    reader = OssAssetReader('fixture', lambda: nullcontext(sdk))
    service = AssetVerificationService(session_factory=sessions, lock_engine=engine, reader=reader)
    try:
        async with sessions.begin() as db:
            db.add(Asset(
                id=asset_id, user_id=scope.user_id, bucket='fixture', object_key=key,
                declared_mime_type='application/octet-stream', declared_size_bytes=len(payload),
                mime_type='application/octet-stream', size_bytes=len(payload), status='ready',
                oss_etag='"fixture"', verified_sha256=hashlib.sha256(payload).digest(), upload_expires_at=now,
            ))
            await db.flush()
            db.add(Artifact(asset_id=asset_id, run_id=run.id, execution_id=uuid4(),
                            filename='missing.bin', title='首次 HEAD 对象不存在', published_at=now))
        tombstones = []
        for _ in range(2):
            assert await service.delete_artifact(scope.user_id, asset_id) == 'cleanup_pending'
            async with sessions() as db:
                artifact = await db.get(Artifact, asset_id)
                asset = await db.get(Asset, asset_id)
                assert artifact.deleted_at is not None
                tombstones.append(artifact.deleted_at)
                assert asset.status == 'ready' and asset.verification_error is None
                assert tuple(await artifact_usage(db, run.id, scope.user_id)) == (1, len(payload), len(payload))
        assert tombstones[0] == tombstones[1]
        assert [call.args[0].key for call in sdk.head_object.call_args_list] == [key, key]
        sdk.get_object.assert_not_called()
        sdk.delete_object.assert_not_called()
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_child_history_and_delegated_approval_expire_at_root_deadline(artifact_sessions, monkeypatch):
    from types import SimpleNamespace

    from sqlalchemy import literal

    from app.conversation.services import message_service
    from app.core.agent_run_state import RunProtocol
    from app.core.exceptions import ChatRunError
    from app.harness.models.agent_run import AgentRun
    from app.harness.models.approval import Approval
    from app.harness.services import harness_approvals, harness_events
    from app.harness.services.agent_run_service import AgentRunService

    sessions, refs = artifact_sessions
    engine = sessions.kw['bind']
    scope, root = await start_ledger_run(sessions, refs)
    url = engine.url
    conninfo = make_conninfo(host=url.query['host'], dbname=url.database, user='run_test')
    events = HarnessEvents(sessions, conninfo, include_interactions=True)
    approvals = harness_approvals.HarnessApprovals(SimpleNamespace(sessions=sessions, events=events))
    asset_id = uuid4()
    try:
        async with sessions.begin() as db:
            child_id, child_finished = (await db.execute(text("""
                INSERT INTO agent.agent_runs (user_id, conversation_id, source_conversation_id, parent_run_id,
                    model_id, protocol_version, client_request_id, request_fingerprint, status,
                    generation, finished_at, error_code, delegate_execution_id, subagent_spec)
                SELECT user_id, conversation_id, source_conversation_id, id, model_id, 2,
                    :key, repeat('0', 64), 'failed', 1, clock_timestamp(), 'fixture_child_failed', :key,
                    '{"name":"历史边界子任务"}'::jsonb
                FROM agent.agent_runs WHERE id = :root RETURNING id, finished_at
            """), {'root': root.id, 'key': uuid4()})).one()
            approval = Approval(user_id=scope.user_id, run_id=root.id, source_conversation_id=scope.conversation_id,
                                request_kind='operation', request_key='c' * 64, target_id=uuid4(),
                                request_payload={'delegated_run_id': str(child_id)}, request_hash='d' * 64, status='invalidated')
            db.add(approval)
            db.add(Asset(
                id=asset_id, user_id=scope.user_id, bucket='fixture', object_key=f'artifacts/{scope.user_id}/{asset_id}',
                declared_mime_type='text/plain', declared_size_bytes=1, mime_type='text/plain', size_bytes=1,
                status='ready', oss_etag='"fixture"', verified_sha256=hashlib.sha256(b'x').digest(),
                upload_expires_at=child_finished,
            ))
            await db.flush()
            approval_id = approval.id
            db.add(Artifact(asset_id=asset_id, run_id=child_id, execution_id=uuid4(),
                            filename='child.txt', title='子任务正式产物', published_at=child_finished))
            await db.execute(text("""
                INSERT INTO agent.run_events (root_run_id, seq, run_id, event_type, data)
                VALUES (:root, 1, :child, 'run.failed', '{}'::jsonb)
            """), {'root': root.id, 'child': child_id})
            await db.execute(text('UPDATE agent.agent_runs SET last_event_seq = 1 WHERE id = :root'), {'root': root.id})
        await AgentRunService(sessions).complete(scope, root.id, root.generation, [{'type': 'text', 'text': '根任务收口'}],
                                                protocol=RunProtocol.HARNESS, result_completeness='complete')
        async with sessions() as db:
            root_finished = (await db.get(AgentRun, root.id)).finished_at
        assert child_finished < root_finished

        class Clock(datetime):
            current = child_finished + harness_events.HISTORY_AGE

            @classmethod
            def now(cls, tz=None):
                return cls.current

        def clock_timestamp():
            return literal(Clock.current)

        monkeypatch.setattr(harness_events, 'datetime', Clock)
        monkeypatch.setattr(harness_approvals, 'func', SimpleNamespace(clock_timestamp=clock_timestamp))
        monkeypatch.setattr(message_service, 'func', SimpleNamespace(clock_timestamp=clock_timestamp))

        async def message_approvals():
            async with sessions() as db:
                page = await message_service.get_conversation_message_page(
                    db, user_id=scope.user_id, conversation_id=scope.conversation_id, harness=True,
                )
                return [row['id'] for message in page.messages for row in message.approvals]

        for run_id in (root.id, child_id):
            snapshot = await events.inspection(scope, run_id)
            assert snapshot['history_available']
            assert [item['seq'] for item in snapshot['observation']['logs']['items']] == [1]
            assert [item['artifact_id'] for item in snapshot['observation']['checks']] == [asset_id]
            assert [item['seq'] for item in await events._page(scope, run_id, 0)] == [1]
        assert [row['id'] for row in (await events.inspection(scope, root.id))['approvals']] == [approval_id]
        assert [row['id'] for row in await approvals.list(scope, root.id)] == [approval_id]
        assert await message_approvals() == [approval_id]
        with pytest.raises(ChatRunError) as child_access:
            await approvals.list(scope, child_id)
        assert child_access.value.status == 404

        Clock.current = root_finished + harness_events.HISTORY_AGE
        for run_id in (root.id, child_id):
            snapshot = await events.inspection(scope, run_id)
            assert not snapshot['history_available'] and snapshot['approvals'] == []
            observation = snapshot['observation']
            assert observation['logs'] is observation['statistics'] is observation['checks'] is None
            assert observation['artifacts'][0]['artifact_id'] == asset_id and observation['artifacts'][0]['available']
            assert await events._page(scope, run_id, 0) == []
        with pytest.raises(ChatRunError) as expired:
            await approvals.list(scope, root.id)
        assert expired.value.status == 410
        assert await message_approvals() == []
        async with sessions() as db:
            assert await db.get(Approval, approval_id) is not None
    finally:
        await engine.dispose()
