"""Use the existing Docker isolation with quota-backed, owned environment mounts."""

import asyncio
from contextlib import asynccontextmanager, suppress
from dataclasses import replace
from uuid import uuid4

from app.sandbox.services.docker_environment import EnvironmentKind


class ManagedEnvironments:
    def __init__(self, engine, volumes):
        self.engine = engine
        self.volumes = volumes
        self.tickets = asyncio.Semaphore(engine.limits.execution_slots)

    @asynccontextmanager
    async def temporary(self, kind, user_id, run_id, setup, *, egress=None):
        if kind is EnvironmentKind.RUN:
            raise ValueError("主 Run 的持久环境须使用正式 Run 生命周期")
        identity = uuid4()
        async with self.tickets:
            setup_task = asyncio.create_task(asyncio.to_thread(
                self._create_temporary, kind, user_id, run_id, identity, setup, egress,
            ))
            container = None
            try:
                container = await asyncio.shield(setup_task)
                yield container
            finally:
                if container is None:
                    with suppress(Exception):
                        container = await asyncio.shield(setup_task)
                if container is not None:
                    # A failed stop or removal retains the physical reservation.
                    cleanup = asyncio.create_task(asyncio.to_thread(
                        self._destroy_temporary, container, kind, user_id, run_id, identity,
                    ))
                    try:
                        await asyncio.shield(cleanup)
                    except asyncio.CancelledError:
                        await cleanup
                        raise

    def _create_temporary(self, kind, user_id, run_id, identity, setup, egress):
        try:
            volume = self.volumes.allocate(kind, user_id, run_id, temporary_id=identity)
            setup(volume)
            return self.engine.create(kind, user_id, run_id, replace(volume.mounts, egress=egress))
        except Exception:
            self.volumes.reclaim(kind, user_id, run_id, temporary_id=identity)
            raise

    def _destroy_temporary(self, container, kind, user_id, run_id, identity):
        self.engine.destroy(container)
        self.volumes.reclaim(kind, user_id, run_id, temporary_id=identity)

    async def execute(self, container, command, *, timeout, max_output):
        task = asyncio.create_task(asyncio.to_thread(
            self.engine.execute, container, command, timeout=timeout, max_output=max_output,
            admission=self.volumes.admit_execution(container, self.engine.limits.execution_slots),
        ))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            # Docker's executor stops the whole container before releasing the slot.
            # Preserve the resource until this can be confirmed.
            await task
            raise
