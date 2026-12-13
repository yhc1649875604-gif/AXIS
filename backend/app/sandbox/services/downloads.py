"""Run official pip in a quota-backed environment with no network interface."""

import asyncio
import base64
from hashlib import sha256
import json
from pathlib import Path

from packaging.utils import parse_wheel_filename

from app.sandbox.clients.download_egress import download_socket
from app.sandbox.clients.sandbox_inputs import write_sandbox_input
from app.sandbox.services.docker_environment import EnvironmentKind, SandboxError

MAX_DOWNLOAD_OUTPUT = 29 * 1024**2
WORKER = Path(__file__).resolve().parents[1] / 'workers' / 'download.py'


class RestrictedDownloads:
    def __init__(self, sandbox, public_ips=None):
        self.sandbox = sandbox
        self.public_ips = public_ips
        self.slots = asyncio.Semaphore(sandbox.engine.limits.execution_slots)

    async def run(self, source, arguments, user_id, run_id):
        host = self.sandbox.volumes.host

        def prepare(volume):
            write_sandbox_input(host, volume, 'download.py', WORKER.read_bytes())
            write_sandbox_input(host, volume, 'download.json', json.dumps([source, arguments]).encode())

        try:
            async with self.slots, download_socket(host, source, self.public_ips) as egress:
                async with self.sandbox.temporary(EnvironmentKind.DOWNLOAD, user_id, run_id, prepare, egress=egress) as container:
                    result = await self.sandbox.execute(container, 'python -IB /workspace/inputs/download.py',
                                                        timeout=30, max_output=MAX_DOWNLOAD_OUTPUT)
                    if result.exit_code != 0 or result.truncated or result.timed_out:
                        raise SandboxError('受控下载失败或超出预算')
                    return json.loads(result.output)
        except (OSError, TimeoutError, ValueError, RecursionError) as exc:
            raise SandboxError('受控下载不可用') from exc

    async def wheels(self, pins, user_id, run_id):
        result = await self.run('pypi', pins, user_id, run_id)
        lock, files, total = {}, {}, 0
        try:
            if not isinstance(result, list) or not 1 <= len(result) <= 32:
                raise ValueError
            for pin, filename, digest, encoded in result:
                name, version, _, _ = parse_wheel_filename(filename)
                data = base64.b64decode(encoded, validate=True)
                total += len(data)
                if (pin != f'{name}=={version}' or pin in lock or filename in files or '/' in filename or '\\' in filename
                        or not 0 < len(data) <= 12 * 1024**2 or total > 20 * 1024**2 or sha256(data).hexdigest() != digest):
                    raise ValueError
                lock[pin] = f'{pin} --hash=sha256:{digest}'
                files[filename] = data
            if not set(pins).issubset(lock):
                raise ValueError
        except (ValueError, TypeError, AttributeError) as exc:
            raise SandboxError('下载锁定清单或 Wheel 完整性校验失败') from exc
        return files, ('\n'.join(lock[pin] for pin in sorted(lock)) + '\n').encode()


class WheelSources:
    def __init__(self, downloads, offline):
        self.downloads, self.offline = downloads, offline

    async def resolve(self, pins, user_id, run_id, *, approved_pins=None):
        if self.downloads is not None:
            try:
                return await self.downloads.wheels(pins, user_id, run_id)
            except SandboxError:
                if self.offline is None:
                    raise
        if self.offline is None:
            raise SandboxError('未配置依赖下载或管理员核验的离线 Wheel')
        return await asyncio.to_thread(self.offline.prepare, approved_pins if approved_pins is not None else pins)


def configured_wheels(sandbox, settings):
    from app.sandbox.services.offline_wheels import ApprovedWheelhouse

    downloads = RestrictedDownloads(sandbox, settings.download_public_ips) if settings.download_enabled else None
    offline = ApprovedWheelhouse(settings.wheelhouse_manifest, settings.wheelhouse_sha256) if settings.wheelhouse_manifest else None
    return WheelSources(downloads, offline)
