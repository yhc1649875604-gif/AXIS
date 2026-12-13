"""Tie trusted file calls to the authorized current Run and its storage intent."""

import json
from contextlib import asynccontextmanager

from sqlalchemy import and_, func, or_, select

from app.assets.models.artifact import PUBLISH_ARTIFACT
from app.assets.repositories.artifact_repository import has_pending_publication
from app.harness.models.run_execution import RunExecution
from app.workspace.repositories.workspace_state import (
    OUTPUT_RETENTION,
    TERMINAL,
    runs,
    has_unsettled_workspace_dependencies,
    lock_terminal_workspace,
    lock_workspace_run,
    set_workspace_state,
    retained_workspaces,
    workspace_tree,
)
from app.workspace.services.files import ARTIFACT_BYTES, RESULT_BYTES, WorkspaceError
from app.db.advisory_lock import session_advisory_lock
from app.core.chat_context_policy import message_tokens


class WorkspaceService:
    def __init__(self, sessions, remote, *, sandbox=None):
        self.sessions = sessions
        self.remote = remote
        self.sandbox = sandbox

    async def _require_current(self, db, scope, run_id, generation, *, waiting_result=False):
        run = await lock_workspace_run(db, scope.user_id, run_id, scope.conversation_id, waiting_result=waiting_result)
        if run is None and not waiting_result:
            run = await lock_workspace_run(db, scope.user_id, run_id, scope.conversation_id, child=True)
            if run is not None:
                from app.harness.repositories.agent_run_repository import get_run
                from app.harness.services.harness_scheduling import HarnessScheduling
                from app.harness.services.subagents import require_child_config
                from app.core.exceptions import ChatRunError

                child = await get_run(db, scope, run_id=run_id, include_children=True)
                try:
                    if not (await require_child_config(db, child)).get("isolated_workspace"):
                        raise WorkspaceError("workspace_not_authorized")
                    await HarnessScheduling.ensure_operation_allowed(db, child)
                except ChatRunError as exc:
                    raise WorkspaceError(exc.code) from exc
        allowed = ("running", "waiting") if waiting_result else ("running",)
        if run is None or run.generation != generation or run.status not in allowed:
            raise WorkspaceError("workspace_not_authorized")
        if run.workspace_state in {"reclaiming", "reclaimed"}:
            raise WorkspaceError("workspace_expired")
        return run

    async def ensure(self, scope, run_id: int, generation: int, *, waiting_result=False) -> None:
        async with self.sessions.begin() as db:
            run = await self._require_current(db, scope, run_id, generation, waiting_result=waiting_result)
            if run.workspace_state == "ready" and self.sandbox is None:
                return
            if run.parent_run_id is None and run.workspace_state is None:
                await set_workspace_state(db, run_id, "initializing")
        # Repeating initialize is allowed only while the durable creation intent is pending.
        backend = self.sandbox or self.remote
        try:
            if self.sandbox is None:
                await backend.request("initialize", scope.user_id, run_id)
            else:
                async with self.sessions.begin() as lock_db:
                    await self.sandbox.lock(lock_db, run_id)
                    async with self.sessions() as db:
                        await self._require_current(db, scope, run_id, generation, waiting_result=waiting_result)
                    await backend.request("initialize", scope.user_id, run_id)
        except WorkspaceError as exc:
            if exc.code != "storage_unavailable":
                raise
            # No file/command call has been dispatched yet. Initialization can be retried.
            raise WorkspaceError("workspace_unavailable_before_write") from exc
        async with self.sessions.begin() as db:
            run = await self._require_current(db, scope, run_id, generation, waiting_result=waiting_result)
            if run.workspace_state == "initializing":
                await set_workspace_state(db, run_id, "ready")

    async def request(
        self, scope, run_id: int, generation: int, operation: str, **arguments
    ):
        if operation not in {
            "list",
            "read",
            "read_source",
            "write",
            "edit",
            "search",
            "copy",
            "stage_input",
            "save_result",
        }:
            raise WorkspaceError("invalid_operation")
        return await self._request(scope, run_id, generation, operation, **arguments)

    async def _request(self, scope, run_id, generation, operation, *, waiting_result=False, **arguments):
        await self.ensure(scope, run_id, generation, waiting_result=waiting_result)
        backend = self.sandbox or self.remote
        if self.sandbox is not None:
            async with self.sessions.begin() as lock_db:
                await self.sandbox.lock(lock_db, run_id)
                async with self.sessions() as db:
                    await self._require_current(db, scope, run_id, generation, waiting_result=waiting_result)
                result = await backend.request(operation, scope.user_id, run_id, **arguments)
                async with self.sessions() as db:
                    await self._require_current(db, scope, run_id, generation, waiting_result=waiting_result)
                return result
        result = await backend.request(operation, scope.user_id, run_id, **arguments)
        async with self.sessions.begin() as db:
            await self._require_current(db, scope, run_id, generation, waiting_result=waiting_result)
        return result

    async def export_output(self, scope, run_id, generation, path, open_output):
        # Export is read-only: a missing workspace must not become a new one.
        if self.sandbox is None:
            async with self.sessions() as db:
                run = await self._require_current(db, scope, run_id, generation)
                if run.parent_run_id is None and run.workspace_state != "ready":
                    raise WorkspaceError("workspace_not_authorized")
            size = await self.remote.request("export_output", scope.user_id, run_id, path=path, output=open_output)
        else:
            async with self.sessions.begin() as lock_db:
                await self.sandbox.lock(lock_db, run_id)
                async with self.sessions() as db:
                    run = await self._require_current(db, scope, run_id, generation)
                    if run.parent_run_id is None and run.workspace_state != "ready":
                        raise WorkspaceError("workspace_not_authorized")
                await self.sandbox.stop_writer(scope.user_id, run_id)
                size = await self.sandbox.request("export_output", scope.user_id, run_id, path=path, output=open_output)
        async with self.sessions() as db:
            await self._require_current(db, scope, run_id, generation)
        return size

    async def read_delegated(self, scope, run_id, generation, path, **page):
        from app.core.exceptions import ChatRunError
        from app.harness.repositories.agent_run_repository import get_run
        from app.harness.services.harness_scheduling import HarnessScheduling

        if not path.startswith("parent:"):
            raise WorkspaceError("invalid_path")
        source = path.removeprefix("parent:")

        async def verify():
            async with self.sessions.begin() as db:
                current = await self._require_current(db, scope, run_id, generation)
                if current.parent_run_id is None:
                    raise WorkspaceError("workspace_not_authorized")
                child = await get_run(db, scope, run_id=run_id, include_children=True)
                await db.refresh(child, attribute_names=("subagent_spec",))
                expected = child.subagent_spec.get("context_refs", {}).get(source)
                if expected is None or "read_file" not in child.subagent_spec.get("tools", ()):
                    raise WorkspaceError("workspace_not_authorized")
                parent = await get_run(db, scope, run_id=current.parent_run_id)
                if parent is None:
                    raise WorkspaceError("workspace_not_authorized")
                authority = await self._require_current(db, scope, parent.id, parent.generation, waiting_result=True)
                if authority.workspace_state != "ready":
                    raise WorkspaceError("workspace_not_authorized")
                await HarnessScheduling.ensure_operation_allowed(db, child)
                return parent.id, expected

        try:
            parent_id, expected = await verify()
            backend = self.sandbox or self.remote
            result = await backend.request("read", scope.user_id, parent_id, path=source, **page)
            if result.get("sha256") != expected or await verify() != (parent_id, expected):
                raise WorkspaceError("source_changed")
            return result
        except ChatRunError as exc:
            raise WorkspaceError(exc.code) from exc

    async def save_result_for_model(self, scope, run_id, generation, execution_id, result, budget, *, delegated=False):
        serialized = json.dumps(result, ensure_ascii=False, separators=(",", ":"))
        raw = serialized.encode()
        if len(raw) > RESULT_BYTES:
            raise WorkspaceError("capacity_exceeded")
        if message_tokens(serialized) <= budget:
            return result
        if budget < 256:
            raise WorkspaceError("context_budget_exceeded")
        reference = await self._request(scope, run_id, generation, "save_result", waiting_result=delegated,
                                        execution_id=execution_id, content=raw)
        projected = {"status": "success", "offloaded": True, "result_ref": reference,
                     "preview": f"已保存 {len(raw)} 字节，可使用 read_file 分页读取。"}
        if "skill_resource_ref" in result:
            projected["skill_resource_ref"] = result["skill_resource_ref"]
        return projected

    async def execute_command(self, scope, run_id, generation, command, *, timeout, max_output):
        if self.sandbox is None:
            raise WorkspaceError("storage_unavailable")
        await self.ensure(scope, run_id, generation)
        async with self.sessions.begin() as lock_db:
            await self.sandbox.lock(lock_db, run_id)
            async with self.sessions.begin() as db:
                await self._require_current(db, scope, run_id, generation)
                from app.harness.services.harness_scheduling import HarnessScheduling
                if await HarnessScheduling.pending_control(db, run_id, ("cancel", "pause", "steer")):
                    raise WorkspaceError("run_control_pending")
            return await self.sandbox.execute(scope.user_id, run_id, command, timeout=timeout, max_output=max_output)

    async def import_artifact(self, scope, run_id: int, path: str, source, size: int, sha256: str):
        from app.conversation.repositories.conversation_repository import require_owner
        from app.harness.repositories.agent_run_repository import get_run

        async with self.sessions() as db:
            await require_owner(db, scope)
            target = await get_run(db, scope, run_id=run_id)
            if target is None:
                raise WorkspaceError("workspace_not_authorized")
            generation = target.generation
        return await self.request(scope, run_id, generation, "stage_input", path=path, size=size,
                                  input_stream=source, source_sha256=sha256)

    async def retained_runs(self, user_id: int, *, before: int | None, limit: int):
        query = retained_workspaces(user_id)
        if before is not None:
            query = query.where(query.selected_columns.id < before)
        async with self.sessions() as db:
            rows = (await db.execute(query.order_by(query.selected_columns.id.desc()).limit(limit + 1))).all()
        return {
            "runs": [{"run_id": row.id, "root_run_id": row.root_id,
                      "expires_at": row.finished_at + OUTPUT_RETENTION} for row in rows[:limit]],
            "next_cursor": rows[limit - 1].id if len(rows) > limit else None,
        }

    async def require_retained(self, db, user_id: int, run_id: int, *, except_execution=None):
        query = retained_workspaces(user_id)
        row = (await db.execute(query.where(query.selected_columns.id == run_id))).one_or_none()
        if row is None:
            raise WorkspaceError("workspace_expired")
        if await has_unsettled_workspace_dependencies(db, row.root_id) or await has_pending_publication(
            db, workspace_tree(row.root_id), except_execution=except_execution,
        ):
            raise WorkspaceError("workspace_in_use")
        return row.root_id

    @asynccontextmanager
    async def retained_output(self, user_id: int, run_id: int, *, except_execution=None):
        async with self.sessions() as db:
            root_id = await self.require_retained(db, user_id, run_id, except_execution=except_execution)
        # This uses the same negative root key checked by cleanup.
        async with session_advisory_lock(self.sessions.kw["bind"], -root_id) as locked:
            if not locked:
                raise WorkspaceError("workspace_in_use")
            async with self.sessions() as db:
                await self.require_retained(db, user_id, run_id, except_execution=except_execution)
            if self.sandbox is not None:
                await self.sandbox.stop_writer(user_id, run_id)
            yield self.sandbox or self.remote

    async def retained_files(self, user_id: int, run_id: int):
        async with self.retained_output(user_id, run_id) as backend:
            try:
                listing = await backend.request("list", user_id, run_id, path="outputs", recursive=True)
            except WorkspaceError as exc:
                if exc.code != "not_found":
                    raise
                return {"entries": [], "truncated": False}
            return {"entries": [row for row in listing["entries"] if not row["directory"]
                               and 0 < row["size"] <= ARTIFACT_BYTES],
                    "truncated": listing["truncated"]}

    async def park_idle_run(self, user_id, run_id):
        if self.sandbox is None:
            return
        async with self.sessions.begin() as db:
            await self.sandbox.lock(db, run_id)
            tree = workspace_tree(run_id)
            unresolved = select(RunExecution.execution_id).where(
                RunExecution.run_id.in_(tree), RunExecution.status.in_(("running", "unknown", "waiting")),
            )
            oss_only = and_(
                runs.c.status == "running", runs.c.error_code == "execution_reconciliation_required",
                runs.c.lease_expires_at <= func.clock_timestamp(),
                unresolved.where(RunExecution.operation == PUBLISH_ARTIFACT, RunExecution.status == "unknown").exists(),
                ~unresolved.where(or_(RunExecution.operation != PUBLISH_ARTIFACT, RunExecution.status != "unknown")).exists(),
            )
            row = (await db.execute(select(runs.c.status, runs.c.parent_run_id).where(
                runs.c.id == run_id, runs.c.user_id == user_id, runs.c.protocol_version == 2,
                or_(and_(runs.c.lease_expires_at.is_(None), runs.c.status.in_((*TERMINAL, "waiting", "paused"))), oss_only),
                or_(runs.c.workspace_state.in_(("initializing", "ready")),
                    runs.c.subagent_spec["isolated_workspace"].as_boolean().is_(True)),
            ).with_for_update())).one_or_none()
            if row is not None:
                await self.sandbox.park(user_id, run_id)

    async def begin_reclaim(self, db, run_id: int, cutoff):
        """Called with the existing cleanup transaction and verified dependencies."""
        if not await db.scalar(select(func.pg_try_advisory_xact_lock(-run_id))):
            raise WorkspaceError("workspace_in_use")
        run = await lock_terminal_workspace(db, run_id)
        if run is None or run.workspace_state in {None, "reclaimed"}:
            return None
        if run.finished_at > cutoff:
            raise WorkspaceError("workspace_retained")
        if run.workspace_state != "reclaiming":
            await set_workspace_state(db, run_id, "reclaiming")
        return run.user_id

    async def reclaim_storage(self, user_id: int, run_id: int) -> None:
        if self.sandbox is None:
            await self.remote.request("reclaim", user_id, run_id)
        else:
            async with self.sessions.begin() as db:
                await self.sandbox.lock(db, run_id)
                await self.sandbox.reclaim(user_id, run_id)
                # Legacy files are separately protected if this deployment
                # enabled quotas after P3 development already started.
                await self.remote.request("reclaim", user_id, run_id)

    async def finish_reclaim(self, user_id: int, run_id: int) -> None:
        await self.reclaim_storage(user_id, run_id)
        async with self.sessions.begin() as db:
            current = await lock_terminal_workspace(db, run_id)
            if (
                current is not None
                and current.user_id == user_id
                and current.workspace_state == "reclaiming"
            ):
                await set_workspace_state(db, run_id, "reclaimed")
