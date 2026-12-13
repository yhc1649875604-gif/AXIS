"""Relay bounded tool requests from the elected Worker to the desktop socket."""

import asyncio
import json
import os
import stat
from pathlib import Path
from contextlib import suppress

from app.workspace.services.files import WorkspaceError

MAX_PACKET = 802_816


async def read_packet(stream):
    data = await stream.readline()
    if not data.endswith(b'\n') or len(data) > MAX_PACKET:
        raise ValueError('invalid device relay packet')
    result = json.loads(data)
    if not isinstance(result, dict):
        raise ValueError('invalid device relay packet')
    return result


async def send_packet(stream, data):
    packet = json.dumps(data, separators=(',', ':'), ensure_ascii=False, allow_nan=False).encode() + b'\n'
    if len(packet) > MAX_PACKET:
        raise ValueError('invalid device relay packet')
    stream.write(packet)
    await stream.drain()


class DeviceDispatch:
    def __init__(self, preview):
        self.directory = Path('/tmp') / preview.directory.name
        self.path = self.directory / 'device.sock'

    def secure_directory(self, *, create=False):
        if create:
            self.directory.mkdir(mode=0o700, exist_ok=True)
        directory = self.directory.lstat()
        if not stat.S_ISDIR(directory.st_mode) or directory.st_uid != os.getuid() or directory.st_mode & 0o077:
            raise PermissionError('设备执行入口必须位于私有目录')

    async def request(self, payload):
        try:
            self.secure_directory()
            reader, writer = await asyncio.wait_for(asyncio.open_unix_connection(self.path, limit=MAX_PACKET), 1)
        except (OSError, TimeoutError):
            raise WorkspaceError('device_offline') from None
        try:
            async with asyncio.timeout(22):
                await send_packet(writer, payload)
                result = await read_packet(reader)
        except (OSError, TimeoutError, ValueError):
            raise WorkspaceError('result_unknown') from None
        finally:
            writer.close()
            with suppress(OSError):
                await writer.wait_closed()
        if 'error' in result:
            raise WorkspaceError(result['error'])
        return result['data']
