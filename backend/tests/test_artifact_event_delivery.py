"""Publish through the normal tool path and bypass only its NOTIFY destination."""

import asyncio
import hashlib
from contextlib import aclosing
from types import SimpleNamespace

import pytest
from psycopg.conninfo import make_conninfo
from sqlalchemy import func, select
from test_agent_runs_migration import (
    ledger_sessions as ledger_sessions,
    pg16 as pg16,
    run_sessions as run_sessions,
    start_ledger_run,
)
from test_artifact_publication import artifact_sessions as artifact_sessions
from test_artifact_snapshot_resources import DISK_PROFILE

from app.assets.clients.asset_oss_reader import ObjectSnapshot
from app.assets.models.artifact import ARTIFACT_PUBLISH, PUBLISH_ARTIFACT, Artifact
from app.assets.repositories.artifact_repository import (
    artifact_by_execution,
    artifact_usage,
)
from app.assets.runtime.artifact_tool import artifact_tool
from app.assets.services.artifact_publication import ArtifactPublication
from app.harness.services import harness_events
from app.harness.services.harness_events import HarnessEvents
from app.harness.services.run_execution_service import (
    ExecutionRequest,
    RunExecutionService,
)
from app.tools.runtime.agent_tools import ToolExecutor
from app.tools.services.tool_registry import ToolAccess, ToolRegistry


@pytest.mark.asyncio
async def test_artifact_completion_survives_missed_notify_and_sse_reconnect(
    artifact_sessions, monkeypatch
):
    sessions, refs = artifact_sessions
    engine = sessions.kw["bind"]
    scope, run = await start_ledger_run(sessions, refs)
    payload = b"one private artifact"
    saved = {}
    uploads = []

    class ObjectFixture:
        bucket = "fixture"

        async def verify_artifact(self, key, size, mime, sha256, *, source):
            if source is not None:
                assert key not in saved
                uploads.append(key)
                saved[key] = source.read()
            if key not in saved:
                return None
            assert (
                hashlib.sha256(saved[key]).digest() == sha256
                and len(saved[key]) == size
            )
            return ObjectSnapshot('"fixture"', size, mime, None)

    async def export(scope, run_id, generation, path, open_output):
        writer = open_output(len(payload))
        count = writer.write(payload)
        writer.flush()
        return count

    conninfo = make_conninfo(
        host=engine.url.query["host"], dbname=engine.url.database, user="run_test"
    )
    events = HarnessEvents(sessions, conninfo)
    publication = ArtifactPublication(
        sessions,
        engine,
        SimpleNamespace(export_output=export),
        ObjectFixture(),
        platform_bytes=1024,
        host_disk_reserve_bytes=DISK_PROFILE.host_disk_reserve_bytes,
    )
    ledger = RunExecutionService(sessions, events=events)
    tools = ToolExecutor(ToolRegistry([artifact_tool(publication)]), sessions)
    access = ToolAccess(scope, frozenset({ARTIFACT_PUBLISH}), "")
    request = ExecutionRequest(
        scope,
        run.id,
        run.generation,
        "tool",
        "one-decision",
        PUBLISH_ARTIFACT,
        "one-effect",
    )

    async def publish():
        return await tools.run_harness(
            ledger,
            access,
            run_id=run.id,
            generation=run.generation,
            message_id=request.message_id,
            call_id=request.tool_call_id,
            name=request.operation,
            arguments={"path": "outputs/sample.bin", "title": "事件验收"},
        )

    try:
        caught_up = asyncio.Event()
        original_page = events._page

        async def watch_catch_up(*args):
            page = await original_page(*args)
            if not page:
                caught_up.set()
            return page

        monkeypatch.setattr(events, "_page", watch_catch_up)
        initial = await events.inspection(scope, run.id)
        async with aclosing(events.stream(scope, run.id, initial["cursor"])) as stream:
            kind, _, _ = await anext(stream)
            assert kind == "run.snapshot"
            # The existing observer already LISTENs on the legitimate channel.
            # Emit the writer's real NOTIFY to a different channel for this commit only.
            reader = asyncio.create_task(anext(stream))
            try:
                await asyncio.wait_for(caught_up.wait(), timeout=5)
                with monkeypatch.context() as lost:
                    lost.setattr(
                        harness_events, "CHANNEL", "axis_p501_unobserved_channel"
                    )
                    response = await publish()
                assert response["sha256"] == hashlib.sha256(payload).hexdigest()
                committed = await events.inspection(scope, run.id)
                assert committed["cursor"] > initial["cursor"]
                observed = await asyncio.wait_for(reader, timeout=5)
            finally:
                if not reader.done():
                    reader.cancel()
                    await asyncio.gather(reader, return_exceptions=True)
            if observed[0] is None:
                observed = await asyncio.wait_for(anext(stream), timeout=5)
            while observed[0] != "tool.completed":
                observed = await asyncio.wait_for(anext(stream), timeout=5)
            assert observed[2]["data"]["execution_id"] == str(request.identity())
            cursor = observed[1]
        async with aclosing(events.stream(scope, run.id, cursor)) as stream:
            assert (await anext(stream))[0] == "run.snapshot"
        assert await publish() == response
        assert len(uploads) == 1 and len(saved) == 1
        async with sessions() as db:
            artifact, asset = await artifact_by_execution(db, request.identity())
            assert artifact.published_at and asset.status == "ready"
            assert str(asset.id) == response["artifact_id"]
            assert await db.scalar(select(func.count()).select_from(Artifact)) == 1
            assert (await artifact_usage(db, run.id, scope.user_id)) == (
                1,
                len(payload),
                len(payload),
            )
    finally:
        await engine.dispose()
