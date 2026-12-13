"""One private, SSH-transported socket for fixed download sources."""

import asyncio
import http.client
import ipaddress
import json
import re
import shlex
import socket
import ssl
from time import monotonic
from contextlib import asynccontextmanager, suppress
from urllib.parse import urljoin, urlsplit

from app.sandbox.services.docker_environment import SandboxError

MIB = 1024**2
MAX_RESPONSE = 16 * MIB
MAX_TRANSFER = 64 * MIB
MAX_REQUESTS = 128
INDEX_PATH = re.compile(r"/simple/[a-z0-9][a-z0-9-]{0,199}/")
WHEEL_PATH = re.compile(r"/packages/(?:[a-zA-Z0-9_+.%~-]+/)*[a-zA-Z0-9_+.%~-]+\.whl(?:\.metadata)?")
GITHUB_PATH = re.compile(r"/[a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+/zip/[a-f0-9]{40}")


def permitted(source, url):
    if (url.scheme != 'https' or url.netloc != url.hostname or url.query or url.fragment
            or any(part in {'', '.', '..'} for part in url.path.strip('/').split('/'))
            or re.search(r'%2[ef]|%5c|%25', url.path, re.IGNORECASE)):
        return False
    if source == 'pypi':
        return bool((url.hostname == 'pypi.org' and INDEX_PATH.fullmatch(url.path)) or
                    (url.hostname == 'files.pythonhosted.org' and WHEEL_PATH.fullmatch(url.path)))
    return (source == 'github' and url.hostname == 'codeload.github.com'
            and bool(GITHUB_PATH.fullmatch(url.path)))


class PublicHTTPS(http.client.HTTPSConnection):
    def __init__(self, *args, public_ip=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.public_ip = public_ip

    def connect(self):
        addresses = [self.public_ip] if self.public_ip is not None else list(dict.fromkeys(row[4][0] for row in socket.getaddrinfo(
            self.host, 443, type=socket.SOCK_STREAM,
        )))
        if not addresses or any(
            not (address := ipaddress.ip_address(value)).is_global or address.is_multicast or address.is_reserved
            for value in addresses
        ):
            raise ValueError('download destination is not public')
        for value in addresses[:4]:
            try:
                connection = socket.create_connection((value, 443), timeout=4)
            except OSError:
                continue
            try:
                self.sock = self._context.wrap_socket(connection, server_hostname=self.host)
            except BaseException:
                connection.close()
                raise
            return
        raise OSError('download destination unavailable')


def fetch(source, target, limit, public_ips=None):
    for _ in range(4):
        url = urlsplit(target)
        if not permitted(source, url):
            raise ValueError('download destination rejected')
        connection = PublicHTTPS(url.hostname, timeout=8, context=ssl.create_default_context(),
                                 public_ip=(public_ips or {}).get(url.hostname))
        try:
            index = url.hostname == 'pypi.org'
            accept = 'application/vnd.pypi.simple.v1+json' if index else '*/*'
            connection.request('GET', url.path, headers={'Accept': accept, 'Accept-Encoding': 'identity'})
            result = connection.getresponse()
            if result.status in {301, 302, 303, 307, 308}:
                target = urljoin(target, result.getheader('Location', ''))
                continue
            if result.status == 404:
                return 404, b''
            if result.status != 200 or result.getheader('Content-Encoding') not in {None, 'identity'}:
                raise OSError('download source unavailable')
            count = result.getheader('Content-Length')
            if count is not None and int(count) > limit:
                raise ValueError('download capacity exceeded')
            body = bytearray()
            deadline = monotonic() + 10
            while len(body) <= limit:
                if monotonic() > deadline:
                    raise TimeoutError('download response deadline exceeded')
                chunk = result.read1(min(256 * 1024, limit + 1 - len(body)))
                if not chunk:
                    break
                body.extend(chunk)
                if len(body) > limit:
                    raise ValueError('download capacity exceeded')
            if count is not None and len(body) != int(count):
                raise ValueError('incomplete download response')
            return 200, bytes(body)
        finally:
            connection.close()
    raise ValueError('download redirect limit exceeded')


# The existing management SSH session carries a private Unix-socket protocol.
# It needs neither SSH forwarding nor a listening TCP port on either host.
_VM_SOCKET = r'''
import os, shutil, socket, sys, tempfile
pipe_in = getattr(sys.stdin, 'buffer', sys.stdin)
pipe_out = getattr(sys.stdout, 'buffer', sys.stdout)
root = tempfile.mkdtemp(prefix='axis-download.', dir='/var/tmp')
path = root + '/relay'
listener = socket.socket(socket.AF_UNIX)
try:
    listener.bind(path)
    os.chmod(path, 0o666)
    listener.listen(1)
    listener.settimeout(1)
    pipe_out.write((path + '\n').encode('ascii'))
    pipe_out.flush()
    import select
    while True:
        ready, _, _ = select.select([listener, pipe_in], [], [], 90)
        if not ready or pipe_in in ready:
            break
        connection, _ = listener.accept()
        try:
            connection.settimeout(20)
            raw = connection.makefile('rb').readline(2049)
            if not raw.endswith(b'\n') or len(raw) > 2048:
                break
            pipe_out.write(raw)
            pipe_out.flush()
            header = pipe_in.readline(38)
            code, size = map(int, header.split())
            if not 0 <= size <= 16777216:
                break
            data = pipe_in.read(size)
            if len(data) != size:
                break
            connection.sendall(header + data)
        finally:
            connection.close()
finally:
    listener.close()
    shutil.rmtree(root)
'''


@asynccontextmanager
async def download_socket(host, source, public_ips=None):
    ssh = ['ssh', '-T', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=5', '-o', 'StrictHostKeyChecking=yes']
    remote = await asyncio.create_subprocess_exec(
        *ssh, '--', host, shlex.join(['python', '-u', '-c', _VM_SOCKET]),
        stdout=asyncio.subprocess.PIPE, stdin=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
    )

    async def relay():
        remaining, requests = MAX_TRANSFER, MAX_REQUESTS
        while requests > 0:
            raw = await remote.stdout.readline()
            if not raw:
                return
            requests -= 1
            try:
                if not 0 < len(raw) <= 2048 or remaining <= 0:
                    raise ValueError('download request limit exceeded')
                target = json.loads(raw)
                if not isinstance(target, str):
                    raise ValueError('download target must be text')
                status, data = await asyncio.to_thread(fetch, source, target, min(remaining, MAX_RESPONSE), public_ips)
                remaining -= len(data)
            except (ValueError, TypeError, AttributeError, OSError, http.client.HTTPException):
                status, data = 502, b''
            remote.stdin.write(f'{status} {len(data)}\n'.encode() + data)
            await remote.stdin.drain()

    task = None
    try:
        path = (await asyncio.wait_for(remote.stdout.readline(), 8)).decode('ascii').strip()
        if not re.fullmatch(r'/var/tmp/axis-download\.[A-Za-z0-9_-]{6,12}/relay', path):
            raise SandboxError('已授权 VM 无法建立受控下载出口')
        task = asyncio.create_task(relay())
        yield path
    finally:
        if task is not None:
            task.cancel()
            with suppress(asyncio.CancelledError, OSError, ValueError):
                await task
        remote.stdin.close()
        try:
            await asyncio.wait_for(remote.wait(), 5)
        except TimeoutError:
            remote.kill()
            await remote.wait()
