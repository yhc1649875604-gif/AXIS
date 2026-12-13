import asyncio
import hashlib
import json
import subprocess
import sys
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from psycopg.errors import RaiseException

import alibabacloud_oss_v2 as oss
import pytest
from sqlalchemy.dialects.postgresql import dialect
from sqlalchemy.schema import CreateTable
from test_agent_runs_migration import (
    execute_harness_fixture_sql,
    ledger_sessions,
    pg16,
    run_sessions,
    start_ledger_run,
)

from test_artifact_snapshot_resources import DISK_PROFILE

from app.assets.clients.asset_oss_reader import AssetObjectUnsupported, ObjectSnapshot
from app.assets.models.asset import Asset
from app.assets.models.artifact import PUBLISH_ARTIFACT, Artifact
from app.assets.repositories.artifact_repository import artifact_by_execution
from app.assets.repositories.asset_repository import get_ready_asset
from app.assets.services.artifact_publication import ArtifactPublication, content_digest
from app.harness.services.run_execution_service import (
    ExecutionRequest,
    RunExecutionService,
)
from app.workspace.services.files import (
    ARTIFACT_BYTES,
    FILE_BUFFER,
    WorkspaceError,
    WorkspaceFiles,
)
from test_asset_oss_reader import PAYLOAD, reader_for


def test_output_export_bounds_paths_and_detects_replacement(tmp_path):
    workspace = WorkspaceFiles(tmp_path)
    workspace.initialize(1, 2)
    directory = tmp_path / "1/2/outputs"
    directory.mkdir()
    path = directory / "report.bin"
    data = b"a" * (11 * 1024**2)
    path.write_bytes(data)
    target = BytesIO()
    workspace.export_output(1, 2, "outputs/report.bin", target)
    assert target.getvalue() == data
    (directory / "link").symlink_to(path)
    for value in ("outputs/link", "outputs/../work/file", "work/file"):
        with pytest.raises(WorkspaceError):
            workspace.export_output(1, 2, value, BytesIO())
    with path.open("wb") as stream:
        stream.truncate(ARTIFACT_BYTES + 1)
    with pytest.raises(WorkspaceError, match="artifact_size_limit"):
        workspace.export_output(1, 2, "outputs/report.bin", BytesIO())
    path.write_bytes(b"a" * (FILE_BUFFER + 1))
    with pytest.raises(WorkspaceError, match="output_changed"):
        workspace.export_output(
            1, 2, "outputs/report.bin", SimpleNamespace(write=lambda _: path.touch())
        )


def test_files_worker_binary_protocol(tmp_path):
    workspace = WorkspaceFiles(tmp_path)
    workspace.initialize(1, 2)
    output = tmp_path / "1/2/outputs"
    output.mkdir()
    synthetic = bytes(range(256)) * (48 * 1024)
    (output / "snapshot.bin").write_bytes(synthetic)
    request = {
        "user_id": 1,
        "run_id": 2,
        "operation": "export_output",
        "arguments": {"path": "outputs/snapshot.bin"},
    }
    command = [
        sys.executable,
        "-m",
        "app.workspace.workers.files_worker",
        str(tmp_path),
        "--binary-output",
    ]
    response = subprocess.run(
        command, input=json.dumps(request).encode(), capture_output=True, check=True
    )
    assert int.from_bytes(response.stdout[:8], "big") == len(synthetic)
    assert response.stdout[8:] == synthetic
    request["operation"] = "initialize"
    response = subprocess.run(
        command, input=json.dumps(request).encode(), capture_output=True, check=False
    )
    assert response.returncode == 2 and response.stdout == b""


def test_sensitive_bytes_across_stream_chunks_are_blocked(tmp_path):
    path = tmp_path / "snapshot"
    path.write_bytes(b"a" * (128 * 1024 - 2) + b"fixture-sensitive")
    with path.open("rb") as stream:
        with pytest.raises(WorkspaceError, match="artifact_sensitive_content"):
            content_digest(stream, ("fixture-sensitive",))
        assert content_digest(stream, ()) == hashlib.sha256(path.read_bytes()).digest()


@pytest.mark.asyncio
async def test_oss_lost_upload_reply_reconciles_actual_object_without_repeat(tmp_path):
    reader, sdk, _ = reader_for()
    metadata = sdk.head_object.return_value
    missing = oss.exceptions.OperationError(
        name="HeadObject", error=SimpleNamespace(code="NoSuchKey", status_code=404)
    )
    sdk.head_object.side_effect = [missing, metadata, metadata, metadata, metadata]
    sdk.get_bucket_versioning = Mock(
        return_value=SimpleNamespace(status_code=200, version_status=None)
    )
    sdk.get_object_acl = Mock(
        return_value=SimpleNamespace(status_code=200, acl="private")
    )
    sdk.put_object = Mock(
        side_effect=oss.exceptions.OperationError(
            name="PutObject", error=TimeoutError()
        )
    )
    path = tmp_path / "snapshot"
    path.write_bytes(PAYLOAD)
    digest = hashlib.sha256(PAYLOAD).digest()
    for _ in range(2):
        with path.open("rb") as source:
            snapshot = await reader.verify_artifact(
                "artifacts/1/test", len(PAYLOAD), "image/png", digest, source=source
            )
        assert snapshot.etag == metadata.etag
    sdk.put_object.assert_called_once()
    request = sdk.put_object.call_args.args[0]
    assert request.forbid_overwrite is True
    assert request.acl == "private"
    assert sdk.get_object.call_count == 2


@pytest.mark.asyncio
async def test_oss_declines_versioned_write_without_no_overwrite_guarantee(tmp_path):
    reader, sdk, _ = reader_for()
    sdk.head_object.side_effect = oss.exceptions.OperationError(
        name="HeadObject", error=SimpleNamespace(code="NoSuchKey", status_code=404)
    )
    sdk.get_bucket_versioning = Mock(
        return_value=SimpleNamespace(status_code=200, version_status="Enabled")
    )
    sdk.put_object = Mock()
    with pytest.raises(AssetObjectUnsupported):
        await reader.verify_artifact(
            "artifacts/1/test",
            len(PAYLOAD),
            "image/png",
            hashlib.sha256(PAYLOAD).digest(),
            source=tmp_path,
        )
    sdk.put_object.assert_not_called()


@pytest.mark.asyncio
async def test_database_reservation_reconciles_same_object_and_blocks_legacy_lookup(
    pg16, ledger_sessions
):
    sessions, refs = ledger_sessions
    engine = sessions.kw["bind"]
    with pg16(engine.url.database) as connection:
        connection.execute(str(CreateTable(Asset.__table__).compile(dialect=dialect())))
        candidate = Path(
            "sql/review/HARNESS_P5__artifact_publication_candidate.sql"
        ).read_text()
        with pytest.raises(RaiseException, match="与审核候选不符"):
            connection.execute(candidate)
        connection.execute("ROLLBACK")
        cluster_id = connection.execute(
            "SELECT system_identifier FROM pg_control_system()"
        ).fetchone()[0]

        def use_fixture(sql):
            execute_harness_fixture_sql(
                connection,
                sql.replace("'axis_review_role'", "'run_test'").replace(
                    "AXIS_TARGET_SYSTEM_ID", str(cluster_id)
                ),
            )

        rollback = Path(
            "sql/review/HARNESS_P5__artifact_publication_empty_rollback.sql"
        ).read_text()
        use_fixture(candidate)
        use_fixture(rollback)
        assert connection.execute(
            "SELECT to_regclass('agent.artifacts')"
        ).fetchone() == (None,)
        use_fixture(candidate)
        described = connection.execute("""
            SELECT count(col_description(attrelid, attnum))
            FROM pg_attribute WHERE attrelid = 'agent.artifacts'::regclass AND attnum > 0
        """).fetchone()
        assert described == (8,)

    class FixtureStorage:
        bucket = "fixture"
        saved = None
        writes = 0

        async def verify_artifact(self, key, size, mime, digest, *, source):
            if source is not None and self.saved is None:
                self.writes += 1
                source.seek(0)
                self.saved = source.read()
                raise RuntimeError("fixture crash after put")
            if self.saved is None:
                return None
            assert (
                len(self.saved) == size
                and hashlib.sha256(self.saved).digest() == digest
            )
            return ObjectSnapshot('"fixture"', size, mime, None)

    async def export(scope, run_id, generation, path, open_output):
        target = open_output(len(PAYLOAD))
        size = target.write(PAYLOAD)
        target.flush()
        return size

    scope, run = await start_ledger_run(sessions, refs)
    ledger = RunExecutionService(sessions)
    first, second = await asyncio.gather(
        *(
            ledger.reserve(
                ExecutionRequest(
                    scope,
                    run.id,
                    run.generation,
                    "tool",
                    "fixture",
                    PUBLISH_ARTIFACT,
                    key,
                )
            )
            for key in ("a", "b")
        )
    )
    assert first.granted and second.granted
    storage = FixtureStorage()
    publication = ArtifactPublication(
        sessions,
        engine,
        SimpleNamespace(export_output=export),
        storage,
        platform_bytes=len(PAYLOAD),
        host_disk_reserve_bytes=DISK_PROFILE.host_disk_reserve_bytes,
    )
    reservations = await asyncio.gather(
        *(
            publication.reserve(
                scope,
                decision.row,
                "report.bin",
                "报告",
                len(PAYLOAD),
                "application/octet-stream",
                hashlib.sha256(PAYLOAD).digest(),
            )
            for decision in (first, second)
        ),
        return_exceptions=True,
    )
    assert sum(isinstance(value, str) for value in reservations) == 1
    rejected = next(
        value for value in reservations if isinstance(value, WorkspaceError)
    )
    assert rejected.code == "artifact_capacity_exceeded"
    if isinstance(reservations[0], WorkspaceError):
        first, second = second, first
    with pytest.raises(RuntimeError, match="fixture crash"):
        await publication.publish(scope, first.row, "outputs/report.bin", "报告")
    # Simulate an expired Worker lease after PUT and before recording the tool result.
    with pg16(engine.url.database) as connection:
        connection.execute(
            "UPDATE agent.agent_runs SET lease_expires_at = now() - interval '1 second' WHERE id = %s",
            (run.id,),
        )

    async def require_worker():
        pass

    await publication.recover_expired(scope, run, require_worker=require_worker)
    from app.harness.models.run_execution import RunExecution

    async with sessions() as db:
        released = await db.get(
            RunExecution, (first.row.execution_id, first.row.attempt)
        )
        assert released.status == "succeeded"
        assert released.result["sha256"] == hashlib.sha256(PAYLOAD).hexdigest()
        assert released.result["artifact_id"] == str(
            (await artifact_by_execution(db, first.row.execution_id))[0].asset_id
        )
    assert storage.writes == 1
    async with sessions() as db:
        artifact, asset = await artifact_by_execution(db, first.row.execution_id)
        assert artifact.published_at is not None and artifact.expected_sha256 is None
        assert (
            asset.status == "ready"
            and asset.verified_sha256 == hashlib.sha256(PAYLOAD).digest()
        )
        assert (
            await get_ready_asset(db, asset_id=asset.id, user_id=scope.user_id) is None
        )
    with pg16(engine.url.database) as connection:
        with pytest.raises(RaiseException, match="存在发布或预留"):
            use_fixture(rollback)
        connection.execute("ROLLBACK")
        assert connection.execute(
            "SELECT count(*) FROM agent.artifacts"
        ).fetchone() == (1,)
    await engine.dispose()


@pytest.fixture
def artifact_sessions(pg16, ledger_sessions):
    sessions, refs = ledger_sessions
    with pg16(sessions.kw["bind"].url.database) as db:
        db.execute(str(CreateTable(Asset.__table__).compile(dialect=dialect())))
        cluster_id = db.execute(
            "SELECT system_identifier FROM pg_control_system()"
        ).fetchone()[0]
        sql = Path(
            "sql/review/HARNESS_P5__artifact_publication_candidate.sql"
        ).read_text()
        execute_harness_fixture_sql(
            db,
            sql.replace("'axis_review_role'", "'run_test'").replace(
                "AXIS_TARGET_SYSTEM_ID", str(cluster_id)
            ),
        )
    return sessions, refs


@pytest.mark.asyncio
async def test_h19_checked_pdf_bytes_match_put_and_actual_asset(
    artifact_sessions, tmp_path
):
    import pikepdf

    from app.assets.clients.asset_oss_reader import AssetObjectChanged

    sessions, refs = artifact_sessions
    engine = sessions.kw["bind"]
    scope, run = await start_ledger_run(sessions, refs)
    ledger = RunExecutionService(sessions)
    path = tmp_path / "report.pdf"
    with pikepdf.Pdf.new() as doc:
        doc.add_blank_page(page_size=(320, 240))
        doc.save(path)
    checked = path.read_bytes()
    with pikepdf.open(BytesIO(checked)) as doc:
        assert len(doc.pages) == 1 and list(doc.pages[0].mediabox) == [0, 0, 320, 240]
    checked_hash = hashlib.sha256(checked).digest()

    async def export(scope, run_id, generation, name, open_output):
        current = path.read_bytes()
        target = open_output(len(current))
        target.write(current)
        target.flush()
        path.write_bytes(b"source changed after snapshot")
        return len(current)

    class Storage:
        bucket = "fixture"
        mutate_upload = False
        bodies = {}

        async def verify_artifact(self, key, size, mime, sha256, *, source):
            if source is None:
                return None
            self.bodies[key] = source.read()
            actual = self.bodies[key] + (b"changed" if self.mutate_upload else b"")
            if hashlib.sha256(actual).digest() != sha256:
                raise AssetObjectChanged
            return ObjectSnapshot('"fixture"', len(actual), mime, None)

    storage = Storage()
    service = ArtifactPublication(
        sessions,
        engine,
        SimpleNamespace(export_output=export),
        storage,
        platform_bytes=1024**2,
        host_disk_reserve_bytes=DISK_PROFILE.host_disk_reserve_bytes,
    )
    try:
        for index in range(2):
            call = ExecutionRequest(
                scope,
                run.id,
                run.generation,
                "tool",
                "pdf",
                PUBLISH_ARTIFACT,
                str(index),
            )
            decision = await ledger.reserve(call)
            assert decision.granted
            path.write_bytes(checked)
            if index == 0:
                actual = await service.publish(
                    scope, decision.row, "outputs/report.pdf", "一页报告"
                )
                assert (
                    actual["sha256"] == checked_hash.hex()
                    and actual["format_checked"] is True
                )
                assert list(storage.bodies.values()) == [checked]
                from app.harness.services.harness_events import HarnessEvents
                from app.harness.services.run_execution_service import ExecutionOutcome
                from sqlalchemy import select
                from app.harness.models.agent_run import AgentRun

                await ledger.settle(call, decision.row, ExecutionOutcome("succeeded", result=actual))
                async with sessions() as db:
                    stored = await db.scalar(select(AgentRun).where(AgentRun.id == run.id))
                    projected = await HarnessEvents._artifact_projection(db, scope, stored)
                checks = HarnessEvents._check_evidence(stored, None, projected)
                assert [(row["source"], row["result"], row["sha256"]) for row in checks] == [
                    ("verified_asset", "passed", checked_hash.hex()),
                    ("tool_execution", "passed", checked_hash.hex()),
                ]
                assert str(checks[1]["artifact_id"]) == actual["artifact_id"]
                from uuid import UUID
                from app.assets.services.asset_verification_service import AssetVerificationService, AssetVerificationUnavailable

                async def changed_bytes(key, snapshot, destination):
                    destination.write_bytes(b"changed object")
                    return hashlib.sha256(b"changed object").digest()

                access = AssetVerificationService(session_factory=sessions, lock_engine=engine,
                                                   reader=SimpleNamespace(bucket="fixture", download=changed_bytes))
                with pytest.raises(AssetVerificationUnavailable):
                    async with access.open_artifact(scope.user_id, UUID(actual["artifact_id"]), preview=False):
                        pytest.fail("changed contents were returned")
                async with sessions() as db:
                    projected = await HarnessEvents._artifact_projection(db, scope, stored)
                assert all(row["result"] == "incomplete" for row in HarnessEvents._check_evidence(stored, None, projected))
            else:
                storage.mutate_upload = True
                with pytest.raises(WorkspaceError, match="artifact_content_changed"):
                    await service.publish(
                        scope, decision.row, "outputs/report.pdf", "一页报告"
                    )
            async with sessions() as db:
                artifact, asset = await artifact_by_execution(
                    db, decision.row.execution_id
                )
                if index == 0:
                    assert (
                        artifact.published_at and asset.verified_sha256 == checked_hash
                    )
                else:
                    assert (
                        artifact.published_at is None and asset.verified_sha256 is None
                    )
                    assert artifact.expected_sha256 == checked_hash
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_plan_approvals_and_tool_permission(artifact_sessions):
    from uuid import uuid4

    from langchain_core.messages import AIMessage, ToolMessage

    from app.assets.models.artifact import ARTIFACT_PUBLISH
    from app.assets.runtime.artifact_tool import artifact_tool
    from app.core.exceptions import ChatRunError
    from app.harness.runtime.harness_graph import HarnessGraph
    from app.harness.schemas.interaction import InteractionResponse
    from app.harness.services.agent_run_service import AgentRunService
    from app.harness.services.harness_approvals import HarnessApprovals
    from app.harness.services.harness_scheduling import HarnessScheduling
    from app.tools.runtime.agent_tools import ToolExecutor
    from app.tools.services.tool_registry import ToolAccess, ToolRegistry

    sessions, refs = artifact_sessions
    engine = sessions.kw["bind"]
    scope, run = await start_ledger_run(sessions, refs)
    ledger = RunExecutionService(sessions)
    decision = await ledger.reserve(
        ExecutionRequest(
            scope,
            run.id,
            run.generation,
            "tool",
            "gate",
            PUBLISH_ARTIFACT,
            "publication",
        )
    )
    approvals = HarnessApprovals(
        HarnessScheduling(AgentRunService(sessions), validate=lambda *_: None)
    )
    service = ArtifactPublication(
        sessions,
        engine,
        None,
        SimpleNamespace(bucket="fixture"),
        platform_bytes=1024,
        host_disk_reserve_bytes=DISK_PROFILE.host_disk_reserve_bytes,
    )
    graph = object.__new__(HarnessGraph)
    graph.tools = ToolExecutor(
        ToolRegistry([artifact_tool(service)]), sessions, approvals=approvals
    )
    access = ToolAccess(scope, frozenset({ARTIFACT_PUBLISH}), "")
    context = SimpleNamespace(access=access)
    call = {
        "name": PUBLISH_ARTIFACT,
        "args": {"path": "outputs/report.pdf", "title": "报告"},
    }
    no_plan = {"planning_mode": "auto", "planning_completed": False}
    assert graph.workspace_write_pending(
        {**no_plan, "planning_mode": "required"}, context, call
    )
    assert not graph.workspace_write_pending(no_plan, context, call)
    assert not graph.tools.registry.discover(
        ToolAccess(scope, frozenset(), ""), harness=True
    )
    async with sessions.begin() as db:
        assert await service.require_execution(db, scope, decision.row) == run.id
    todo = {
        "id": str(uuid4()),
        "content": "发布一页报告",
        "status": "pending",
        "reason": None,
    }
    approval = await approvals.request(
        scope,
        run.id,
        run.generation,
        kind="plan",
        anchor=["plan", "a"],
        payload={"candidate": [todo], "previous": [], "ordered": False},
    )
    async with sessions.begin() as db:
        with pytest.raises(WorkspaceError, match="planning_required"):
            await service.require_execution(db, scope, decision.row)
    await approvals.respond(
        scope,
        run.id,
        approval.id,
        InteractionResponse(
            response_id=uuid4(), request_hash=approval.request_hash, decision="approve"
        ),
    )
    assert (
        await approvals.plan_contract(
            scope, run.id, run.generation, [approval.id], [todo]
        )
        is False
    )
    with pytest.raises(ChatRunError, match="正式计划与批准内容不一致"):
        await approvals.plan_contract(
            scope,
            run.id,
            run.generation,
            [approval.id],
            [{**todo, "content": "追加外发报告"}],
        )
    await approvals.acknowledge(scope, run.id, run.generation, [approval.id])
    async with sessions.begin() as db:
        assert await service.require_execution(db, scope, decision.row) == run.id
    response = AIMessage(
        id="answer", content="报告已完成", response_metadata={"finish_reason": "stop"}
    )
    tool_failure = ToolMessage(
        content='{"error":"artifact_content_changed"}',
        tool_call_id="publication",
        status="error",
    )
    outcome = graph.check_result(
        {
            "messages": [tool_failure, response],
            "todos": [{**todo, "status": "completed"}],
        }
    )["outcome"]
    assert (
        outcome["completeness"] == "partial"
        and outcome["error_code"] == "tool_result_incomplete"
    )
    await engine.dispose()


async def seed_pending_artifacts(db, *, user_id, run_id, count, size):
    from sqlalchemy import text

    # Insert only simulated metadata. Tests do not create GiB-sized physical objects.
    await db.execute(
        text("""
        WITH inserted AS (
            INSERT INTO agent.assets (user_id, bucket, object_key, declared_mime_type,
                                      declared_size_bytes, upload_expires_at, status)
            SELECT :owner, 'fixture', 'artifacts/test/' || gen_random_uuid(), 'application/octet-stream',
                   :size, now(), 'verifying' FROM generate_series(1, :count)
            RETURNING id
        )
        INSERT INTO agent.artifacts (asset_id, run_id, execution_id, filename, title, expected_sha256)
        SELECT id, :run, gen_random_uuid(), 'fixture.bin', '占用夹具', decode(repeat('ab', 32), 'hex') FROM inserted
    """),
        {"owner": user_id, "run": run_id, "count": count, "size": size},
    )


@pytest.mark.asyncio
async def test_parent_child_explicit_publish_grant_and_shared_fiftieth_slot(
    artifact_sessions,
):
    from uuid import uuid4

    from sqlalchemy import text

    from app.assets.repositories.artifact_repository import artifact_usage

    sessions, refs = artifact_sessions
    engine = sessions.kw["bind"]
    scope, run = await start_ledger_run(sessions, refs)
    ledger = RunExecutionService(sessions)
    granted = []
    try:
        async with sessions.begin() as db:
            for tools in ([], [PUBLISH_ARTIFACT]):
                child = await db.scalar(
                    text("""
                    INSERT INTO agent.agent_runs (user_id, conversation_id, source_conversation_id,
                        parent_run_id, model_id, protocol_version, client_request_id, request_fingerprint,
                        status, generation, lease_expires_at, delegate_execution_id, subagent_spec)
                    SELECT user_id, conversation_id, source_conversation_id, id, model_id, 2,
                        :key, repeat('0', 64), 'running', 1, lease_expires_at, :key, CAST(:spec AS jsonb)
                    FROM agent.agent_runs WHERE id = :root RETURNING id
                """),
                    {
                        "root": run.id,
                        "key": uuid4(),
                        "spec": json.dumps(
                            {"tools": tools, "isolated_workspace": True}
                        ),
                    },
                )
                granted.append(child)
            await seed_pending_artifacts(
                db, user_id=scope.user_id, run_id=run.id, count=24, size=1
            )
            await seed_pending_artifacts(
                db, user_id=scope.user_id, run_id=granted[1], count=25, size=1
            )
        decisions = []
        for run_id, generation, call_id in (
            (granted[0], 1, "denied"),
            (granted[1], 1, "child"),
            (run.id, run.generation, "root"),
        ):
            outcome = await ledger.reserve(
                ExecutionRequest(
                    scope,
                    run_id,
                    generation,
                    "tool",
                    "quota",
                    PUBLISH_ARTIFACT,
                    call_id,
                )
            )
            assert outcome.granted
            decisions.append(outcome.row)
        publication = ArtifactPublication(
            sessions,
            engine,
            None,
            SimpleNamespace(bucket="fixture"),
            platform_bytes=1024,
            host_disk_reserve_bytes=DISK_PROFILE.host_disk_reserve_bytes,
        )
        digest = hashlib.sha256(b"x").digest()

        async def reserve(row):
            return await publication.reserve(
                scope, row, "fixture.bin", "报告", 1, "application/octet-stream", digest
            )

        with pytest.raises(WorkspaceError, match="artifact_not_authorized"):
            await reserve(decisions[0])
        async with sessions.begin() as db:
            assert (
                await publication.require_execution(db, scope, decisions[1]) == run.id
            )
        results = await asyncio.gather(
            *(reserve(row) for row in decisions[1:]), return_exceptions=True
        )
        assert sum(isinstance(item, str) for item in results) == 1
        assert (
            next(item for item in results if isinstance(item, WorkspaceError)).code
            == "artifact_capacity_exceeded"
        )
        winner = next(
            row
            for row, result in zip(decisions[1:], results)
            if isinstance(result, str)
        )
        assert await reserve(winner) in results
        async with sessions() as db:
            assert (await artifact_usage(db, run.id, scope.user_id)) == (50, 50, 50)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_exact_100_mib_and_5_gib_user_boundaries(artifact_sessions):
    from uuid import uuid4

    from sqlalchemy import text

    from app.assets.repositories.artifact_repository import artifact_usage
    from app.assets.services.artifact_publication import ARTIFACT_USER_BYTES

    sessions, refs = artifact_sessions
    engine = sessions.kw["bind"]
    scope, run = await start_ledger_run(sessions, refs)
    ledger = RunExecutionService(sessions)
    digest = hashlib.sha256(b"metadata-boundary-fixture").digest()
    try:
        async with sessions.begin() as db:
            historical = []
            for _ in range(2):
                identifier = await db.scalar(
                    text("""
                    INSERT INTO agent.agent_runs (user_id, conversation_id, source_conversation_id,
                        user_message_id, model_id, protocol_version, client_request_id, request_fingerprint,
                        status, generation, finished_at)
                    SELECT user_id, conversation_id, source_conversation_id, user_message_id, model_id, 2,
                        :key, repeat('0', 64), 'cancelled', 1, now()
                    FROM agent.agent_runs WHERE id = :root RETURNING id
                """),
                    {"root": run.id, "key": uuid4()},
                )
                historical.append(identifier)
            await seed_pending_artifacts(
                db,
                user_id=scope.user_id,
                run_id=historical[0],
                count=50,
                size=ARTIFACT_BYTES,
            )
            await seed_pending_artifacts(
                db,
                user_id=scope.user_id,
                run_id=historical[1],
                count=1,
                size=ARTIFACT_USER_BYTES - 51 * ARTIFACT_BYTES,
            )
        rows = []
        for call_id in ("invalid", "at-limit", "over-user"):
            decision = await ledger.reserve(
                ExecutionRequest(
                    scope,
                    run.id,
                    run.generation,
                    "tool",
                    "capacity",
                    PUBLISH_ARTIFACT,
                    call_id,
                )
            )
            assert decision.granted
            rows.append(decision.row)
        publication = ArtifactPublication(
            sessions,
            engine,
            None,
            SimpleNamespace(bucket="fixture"),
            platform_bytes=ARTIFACT_USER_BYTES * 2,
            host_disk_reserve_bytes=DISK_PROFILE.host_disk_reserve_bytes,
        )

        async def reserve(row, size):
            return await publication.reserve(
                scope,
                row,
                "fixture.bin",
                "报告",
                size,
                "application/octet-stream",
                digest,
            )

        with pytest.raises(WorkspaceError, match="artifact_size_limit"):
            await reserve(rows[0], ARTIFACT_BYTES + 1)
        assert await reserve(rows[1], ARTIFACT_BYTES)
        with pytest.raises(WorkspaceError, match="artifact_capacity_exceeded"):
            await reserve(rows[2], 1)
        async with sessions() as db:
            assert (await artifact_usage(db, run.id, scope.user_id)) == (
                1,
                ARTIFACT_USER_BYTES,
                ARTIFACT_USER_BYTES,
            )
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("first_decision", ["reject", "replan", "approve"])
async def test_auto_publication_enforces_first_plan_and_current_approved_version(
    artifact_sessions, first_decision
):
    from uuid import uuid4

    from app.core.exceptions import ChatRunError
    from app.harness.schemas.interaction import InteractionResponse
    from app.harness.services.agent_run_service import AgentRunService
    from app.harness.services.harness_approvals import HarnessApprovals
    from app.harness.services.harness_scheduling import HarnessScheduling

    sessions, refs = artifact_sessions
    engine = sessions.kw["bind"]
    scope, run = await start_ledger_run(sessions, refs)
    ledger = RunExecutionService(sessions)
    execution = (
        await ledger.reserve(
            ExecutionRequest(
                scope,
                run.id,
                run.generation,
                "tool",
                "auto-plan",
                PUBLISH_ARTIFACT,
                "artifact",
            )
        )
    ).row
    service = ArtifactPublication(
        sessions,
        engine,
        None,
        SimpleNamespace(bucket="fixture"),
        platform_bytes=4096,
        host_disk_reserve_bytes=DISK_PROFILE.host_disk_reserve_bytes,
    )
    approvals = HarnessApprovals(
        HarnessScheduling(AgentRunService(sessions), validate=lambda *_: None)
    )
    old = [
        {
            "id": str(uuid4()),
            "content": "生成并发布一页报告",
            "status": "pending",
            "reason": None,
        }
    ]
    new = [{**old[0], "content": "追加一页并重新发布"}]

    async def request(anchor, desired, previous):
        return await approvals.request(
            scope,
            run.id,
            run.generation,
            kind="plan",
            anchor=["draft", anchor],
            payload={"candidate": desired, "previous": previous, "ordered": False},
        )

    async def respond(row, decision):
        await approvals.respond(
            scope,
            run.id,
            row.id,
            InteractionResponse(
                response_id=uuid4(), request_hash=row.request_hash, decision=decision
            ),
        )

    async def plan_check(todos, consumed=()):
        return await approvals.plan_contract(
            scope, run.id, run.generation, consumed, todos, for_publication=True
        )

    async def authorize():
        async with sessions.begin() as db:
            return await service.require_execution(db, scope, execution)

    try:
        assert await plan_check([]) is False
        assert await authorize() == run.id
        first = await request("first", old, [])
        with pytest.raises(WorkspaceError, match="planning_required"):
            await authorize()
        await respond(first, first_decision)
        await approvals.acknowledge(scope, run.id, run.generation, [first.id])
        if first_decision != "approve":
            with pytest.raises(ChatRunError) as refused:
                await plan_check([])
            assert refused.value.code == "planning_required"
            with pytest.raises(WorkspaceError, match="planning_required"):
                await authorize()
            return
        assert await plan_check(old, [first.id]) is False
        assert await authorize() == run.id
        update = await request("first-amendment", new, old)
        with pytest.raises(WorkspaceError, match="planning_required"):
            await authorize()
        await respond(update, "reject")
        await approvals.acknowledge(scope, run.id, run.generation, [update.id])
        assert await plan_check(old, [first.id, update.id]) is False
        assert await authorize() == run.id
        with pytest.raises(ChatRunError) as rejected:
            await plan_check(new, [first.id, update.id])
        assert rejected.value.code == "interaction_identity_conflict"
        latest = await request("second-amendment", new, old)
        with pytest.raises(ChatRunError) as pending:
            await plan_check(new, [first.id])
        assert pending.value.code == "planning_required"
        await respond(latest, "approve")
        with pytest.raises(ChatRunError) as stale:
            await plan_check(old, [first.id])
        assert stale.value.code == "approval_required"
        with pytest.raises(WorkspaceError, match="planning_required"):
            await authorize()
        await approvals.acknowledge(scope, run.id, run.generation, [latest.id])
        assert await plan_check(new, [first.id, latest.id]) is False
        assert await authorize() == run.id
    finally:
        await engine.dispose()
