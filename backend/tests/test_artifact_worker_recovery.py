"""Isolated PostgreSQL and two real OS processes. Object storage is a disk fixture."""

import asyncio
import hashlib
import json
import os
import sys
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import psycopg
import pytest
from sqlalchemy import URL
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from test_agent_runs_migration import (
    chat_request,
    ledger_sessions as ledger_sessions,
    pg16 as pg16,
    run_sessions as run_sessions,
)
from test_artifact_publication import artifact_sessions as artifact_sessions

from test_artifact_snapshot_resources import DISK_PROFILE

from app.assets.clients.asset_oss_reader import (
    AssetAccessDenied,
    AssetObjectChanged,
    AssetTransientReadError,
    ObjectSnapshot,
)
from app.assets.models.artifact import ARTIFACT_PUBLISH, PUBLISH_ARTIFACT
from app.assets.runtime.artifact_tool import artifact_tool
from app.assets.repositories.artifact_repository import (
    ARTIFACT_RECHECK_DELAY,
    artifact_by_execution,
    artifact_usage,
)
from app.assets.services.artifact_publication import ArtifactPublication
from app.core.agent_run_state import RunProtocol
from app.harness.models.agent_run import AgentRun
from app.harness.models.run_execution import RunExecution
from app.harness.repositories.agent_run_repository import RunScope
from app.harness.runtime.subagent_tool import SUBAGENT_DELEGATE, delegate_tool
from app.harness.services.agent_run_service import AgentRunService
from app.harness.services.harness_events import HarnessEvents
from app.harness.services.harness_scheduling import HarnessScheduling
from app.harness.services.run_execution_service import (
    ExecutionRequest,
    RunExecutionService,
)
from app.harness.services.subagents import Subagents
from app.harness.workers.harness_worker import WORKER_LOCK, HarnessWorker
from app.llm.services.model_registry import ModelEntry, ModelRegistry
from app.tools.runtime.agent_tools import ToolExecutor
from app.tools.services.tool_registry import ToolAccess, ToolRegistry

PAYLOAD = b"worker-recovery-fixture"


class DiskObjectFixture:
    bucket = "fixture"

    def __init__(self, directory, phase):
        self.directory = directory
        self.phase = phase
        self.execution_id = None

    async def verify_artifact(self, key, size, mime, sha256, *, source):
        obj = self.directory / Path(key).name
        if source is not None:
            with obj.open("xb") as handle:
                handle.write(source.read())
                handle.flush()
                os.fsync(handle.fileno())
            if self.phase == "checking_object":
                await self.pause_after_object()
        if source is None and self.phase.startswith("recover"):
            with (self.directory / "rechecks.log").open("a") as log:
                log.write(self.phase + "\n")
            if self.phase == "recover_transient":
                raise AssetTransientReadError
            if self.phase == "recover_denied":
                raise AssetAccessDenied
        if not obj.exists():
            return None
        assert obj.stat().st_size == size
        if hashlib.sha256(obj.read_bytes()).digest() != sha256:
            raise AssetObjectChanged
        return ObjectSnapshot('"fixture"', size, mime, None)

    async def pause_after_object(self):
        print(
            json.dumps(
                {
                    "phase": self.phase,
                    "execution_id": str(self.execution_id),
                    "pid": os.getpid(),
                }
            ),
            flush=True,
        )
        await asyncio.Event().wait()


async def fixture_export(scope, run_id, generation, path, open_output):
    writer = open_output(len(PAYLOAD))
    writer.write(PAYLOAD)
    writer.flush()
    return len(PAYLOAD)


def fixture_subagents(sessions):
    models = ModelRegistry(
        [
            ModelEntry(
                "qwen", "fixture", object(), provider="dashscope", supports_tools=True
            )
        ]
    )
    return Subagents(sessions, models, workspace=object())


async def run_worker_process(host, db, phase, scope_data, run_id, directory):
    engine = create_async_engine(
        URL.create(
            "postgresql+asyncpg", username="run_test", database=db, query={"host": host}
        )
    )
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    scope = RunScope(*scope_data)
    storage = DiskObjectFixture(directory, phase)
    ledger = RunExecutionService(sessions)

    class FaultPublication(ArtifactPublication):
        async def finalize(self, scope, execution, digest, snapshot):
            if phase == "before_database_commit":
                await storage.pause_after_object()
            return await super().finalize(scope, execution, digest, snapshot)

    publication = FaultPublication(
        sessions,
        engine,
        SimpleNamespace(export_output=fixture_export),
        storage,
        platform_bytes=1024,
        host_disk_reserve_bytes=DISK_PROFILE.host_disk_reserve_bytes,
    )
    runs = AgentRunService(sessions)
    events = HarnessEvents(sessions, "", include_interactions=True)
    try:
        async with await psycopg.AsyncConnection.connect(
            host=host, dbname=db, user="run_test", autocommit=True
        ) as election:
            cursor = await election.execute(
                "SELECT pg_try_advisory_lock(%s)", (WORKER_LOCK,)
            )
            assert await cursor.fetchone() == (True,)
            worker = HarnessWorker(
                SimpleNamespace(runs=runs, requests=SimpleNamespace(), events=events),
                SimpleNamespace(
                    tools=SimpleNamespace(subagents=fixture_subagents(sessions))
                ),
                election,
                publication=publication,
            )
            await worker.require_election()
            async with sessions() as session:
                candidate = await session.get(AgentRun, run_id)
            lease = timedelta(seconds=3)
            if phase.startswith("recover"):
                candidates = await (
                    worker.subagents.candidates(3)
                    if candidate.parent_run_id
                    else worker.candidates()
                )
                listed = any(row.id == run_id for row in candidates)
                if phase == "recover_blocked":
                    assert not listed
                else:
                    assert listed
                claimed = (
                    await worker.claim_child(candidate, lease)
                    if candidate.parent_run_id
                    else await worker.resume_claim(scope, candidate)
                )
                generation = None if claimed is None else claimed.generation
                if phase == "recover":
                    assert generation == candidate.generation + 1
                else:
                    assert claimed is None
                print(
                    json.dumps(
                        {"phase": phase, "generation": generation, "pid": os.getpid()}
                    ),
                    flush=True,
                )
                return
            if candidate.parent_run_id is not None:
                run = await worker.claim_child(candidate, lease)
            else:
                run = await runs.claim(
                    scope, run_id, lease, protocol=RunProtocol.HARNESS
                )
            decision = await ledger.reserve(
                ExecutionRequest(
                    scope,
                    run.id,
                    run.generation,
                    "tool",
                    "worker-checkpoint-fixture",
                    PUBLISH_ARTIFACT,
                    "publish",
                )
            )
            assert decision.granted
            storage.execution_id = decision.row.execution_id
            await publication.publish(
                scope, decision.row, "outputs/report.bin", "Worker 恢复夹具"
            )
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "phase, child, fault",
    [
        ("before_database_commit", False, None),
        ("checking_object", False, None),
        ("checking_object", True, None),
        ("checking_object", False, "transient"),
        ("checking_object", True, "transient"),
        ("checking_object", True, "denied"),
        ("checking_object", False, "exhausted"),
    ],
)
async def test_kill_process_and_reclaim_same_publication_with_worker(
    artifact_sessions, tmp_path, phase, child, fault
):
    from uuid import UUID

    sessions, refs = artifact_sessions
    engine = sessions.kw["bind"]
    scope = RunScope(refs["user_id"], refs["conversation_id"])
    request = await HarnessScheduling(
        AgentRunService(sessions), validate=lambda *_: None
    ).submit(scope, chat_request(), kind="start")
    root_id = run_id = request.run_id
    if child:
        runs = AgentRunService(sessions)
        parent = await runs.claim(
            scope, run_id, timedelta(seconds=90), protocol=RunProtocol.HARNESS
        )
        agents = fixture_subagents(sessions)
        tools = ToolExecutor(
            ToolRegistry([delegate_tool(), artifact_tool(SimpleNamespace())]), sessions
        )
        tools.subagents = agents
        access = ToolAccess(scope, frozenset({SUBAGENT_DELEGATE, ARTIFACT_PUBLISH}), "")
        accepted = await tools.run_harness(
            RunExecutionService(sessions),
            access,
            run_id=parent.id,
            generation=parent.generation,
            message_id="delegation",
            call_id="one",
            name="delegate_task",
            arguments={
                "name": "child",
                "instructions": "仅发布验收产物",
                "task": "执行发布恢复夹具",
                "tools": [PUBLISH_ARTIFACT],
                "isolated_workspace": True,
            },
        )
        assert accepted["status"] == "accepted"
        (candidate,) = await agents.candidates(2)
        assert candidate.parent_run_id == parent.id
        run_id = candidate.id
    database = engine.url.database
    host = engine.url.query["host"]
    assert database.startswith("runtime_") and host.startswith("/tmp/run-pg-")

    async def launch(stage):
        return await asyncio.create_subprocess_exec(
            sys.executable,
            str(Path(__file__).resolve()),
            host,
            database,
            stage,
            json.dumps([scope.user_id, scope.conversation_id]),
            str(run_id),
            str(tmp_path),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env={**os.environ, "PYTHONPATH": str(Path.cwd())},
        )

    process = await launch(phase)
    try:
        line = await asyncio.wait_for(process.stdout.readline(), 15)
        assert line, (await process.stderr.read()).decode()
        event = json.loads(line)
        assert event["phase"] == phase and event["pid"] == process.pid
        identity = UUID(event["execution_id"])
        async with sessions() as db:
            pending, asset = await artifact_by_execution(db, identity)
            assert pending.published_at is None and asset.verified_sha256 is None
    finally:
        if process.returncode is None:
            process.kill()
        await process.wait()
    assert process.returncode == -9
    await asyncio.sleep(3.2)

    async def recover(stage):
        recovery = await launch(stage)
        try:
            output, error = await asyncio.wait_for(recovery.communicate(), 15)
        finally:
            if recovery.returncode is None:
                recovery.kill()
                await recovery.wait()
        assert recovery.returncode == 0, error.decode()
        return json.loads(output)

    if fault is not None:
        first_recheck = "denied" if fault == "denied" else "transient"
        waiting = await recover(f"recover_{first_recheck}")
        assert waiting["generation"] is None
        async with sessions() as db:
            row = await db.get(RunExecution, (identity, 1))
            held = await db.get(AgentRun, run_id)
            pending, asset = await artifact_by_execution(db, identity)
            assert row.status == "unknown" and row.error_code == (
                "artifact_access_denied"
                if fault == "denied"
                else "artifact_recheck_pending"
            )
            assert (
                held.status == "running"
                and held.generation == 1
                and held.finished_at is None
            )
            assert pending.published_at is None and asset.verified_sha256 is None
            assert (await artifact_usage(db, root_id, scope.user_id)) == (
                1,
                len(PAYLOAD),
                len(PAYLOAD),
            )
        await asyncio.sleep(ARTIFACT_RECHECK_DELAY.total_seconds() + 0.1)
        if fault in {"denied", "exhausted"}:
            if fault == "exhausted":
                await recover("recover_transient")
            await recover("recover_blocked")
            rechecks = (tmp_path / "rechecks.log").read_text().splitlines()
            assert (
                rechecks == ["recover_denied"]
                if fault == "denied"
                else rechecks == ["recover_transient"] * 2
            )
            async with sessions() as db:
                row = await db.get(RunExecution, (identity, 1))
                pending, asset = await artifact_by_execution(db, identity)
                assert row.status == "unknown" and row.error_code == (
                    "artifact_access_denied"
                    if fault == "denied"
                    else "artifact_recheck_exhausted"
                )
                assert pending.published_at is None and asset.verified_sha256 is None
                assert (await artifact_usage(db, root_id, scope.user_id)) == (
                    1,
                    len(PAYLOAD),
                    len(PAYLOAD),
                )
            print(
                f"{fault}: recovery probes={rechecks}; state=unknown reservation_count=1 id={identity}"
            )
            await engine.dispose()
            return
    resumed = await recover("recover")
    assert resumed["pid"] != process.pid and resumed["generation"] == 2
    async with sessions() as db:
        artifact, asset = await artifact_by_execution(db, identity)
        result = await db.get(RunExecution, (identity, 1))
        assert result.status == "succeeded" and result.result["artifact_id"] == str(
            artifact.asset_id
        )
        assert (
            artifact.published_at
            and asset.verified_sha256 == hashlib.sha256(PAYLOAD).digest()
        )
    assert (
        len([path for path in tmp_path.iterdir() if path.name != "rechecks.log"]) == 1
    )
    if fault == "transient":
        assert (tmp_path / "rechecks.log").read_text().splitlines() == [
            "recover_transient",
            "recover",
        ]
    print(
        f"{phase} child={child} fault={fault}: pid={process.pid} SIGKILL={process.returncode} replacement={resumed['pid']} generation=2 same_execution={identity} one_fixture_object=1"
    )
    await engine.dispose()


if __name__ == "__main__":
    host, db, phase, scope, run, directory = sys.argv[1:]
    asyncio.run(
        run_worker_process(
            host, db, phase, json.loads(scope), int(run), Path(directory)
        )
    )
