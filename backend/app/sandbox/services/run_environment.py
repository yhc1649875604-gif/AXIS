"""Share the Run quota volume with the trusted Workspace file worker."""

import asyncio

from docker.errors import DockerException
from sqlalchemy import func, select

from app.sandbox.services.docker_environment import EnvironmentKind, SandboxError
from app.workspace.services.files import WorkspaceError


class RunEnvironment:
    def __init__(self, sandbox, files):
        if sandbox.volumes.host != files.host:
            raise ValueError("正式 Run Sandbox 与权威 Workspace 必须位于同一 VM")
        self.sandbox = sandbox
        self.files = files

    @staticmethod
    async def lock(db, run_id):
        # Separate from the Run scheduling transaction. A command holds this
        # identity until the entire container's stop has been confirmed.
        await db.execute(select(func.pg_advisory_xact_lock(-run_id)))

    def mounts(self, user_id, run_id):
        allocator = self.sandbox.volumes
        return allocator.mounts(EnvironmentKind.RUN, allocator.scope(EnvironmentKind.RUN, user_id, run_id, None))

    async def request(self, operation, user_id, run_id, **arguments):
        if operation == "initialize":
            try:
                await asyncio.to_thread(self.sandbox.volumes.allocate, EnvironmentKind.RUN, user_id, run_id)
            except SandboxError as exc:
                public_code = {
                    "disk_capacity_exceeded": "capacity_exceeded",
                    "active_workspace_limit": "active_workspace_limit",
                    "volume_reclaimed": "workspace_expired",
                }.get(str(exc), "storage_unavailable")
                raise WorkspaceError(public_code) from None
        mounts = self.mounts(user_id, run_id)
        return await self.files.request(operation, user_id, run_id, volume=mounts.work, **arguments)

    async def execute(self, user_id, run_id, command, *, timeout, max_output):
        await self.request("verify", user_id, run_id)
        engine = self.sandbox.engine
        try:
            container = await asyncio.to_thread(engine.create, EnvironmentKind.RUN, user_id, run_id, self.mounts(user_id, run_id))
            return await self.sandbox.execute(container, command, timeout=timeout, max_output=max_output)
        except DockerException:
            raise SandboxError("Run Sandbox 状态需要核查") from None

    async def stop_writer(self, user_id, run_id):
        try:
            await asyncio.to_thread(self.sandbox.engine.destroy_run, user_id, run_id, self.mounts(user_id, run_id))
        except SandboxError:
            raise WorkspaceError("storage_unavailable") from None

    async def park(self, user_id, run_id):
        await self.stop_writer(user_id, run_id)
        try:
            await asyncio.to_thread(self.sandbox.volumes.park, user_id, run_id)
        except (OSError, SandboxError):
            raise WorkspaceError("storage_unavailable") from None

    async def reclaim(self, user_id, run_id):
        try:
            await self.stop_writer(user_id, run_id)
            await asyncio.to_thread(self.sandbox.volumes.reclaim, EnvironmentKind.RUN, user_id, run_id)
        except (SandboxError, OSError):
            raise WorkspaceError("storage_unavailable") from None
