"""Trusted entry script for the isolated download container."""

import base64
import hashlib
import http.server
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import threading
from urllib.parse import urljoin, urlsplit
from zipfile import ZipFile
from email.parser import BytesParser

from pip._vendor.packaging.requirements import Requirement
from pip._vendor.packaging.utils import canonicalize_name, parse_wheel_filename
from pip._vendor.packaging.tags import sys_tags

MIB = 1024**2
MAX_WHEEL = 12 * MIB
MAX_BYTES = 20 * MIB
MAX_FILES = 32
WORK = Path('/workspace/work')
SOCKET = '/run/axis-download.sock'


def request(target, limit):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(20)
        connection.connect(SOCKET)
        connection.sendall(json.dumps(target).encode() + b'\n')
        with connection.makefile('rb') as stream:
            status, size = map(int, stream.readline(38).split())
            if not 0 <= size <= limit:
                raise ValueError('download response exceeds budget')
            data = stream.read(size)
            if len(data) != size:
                raise ValueError('incomplete download response')
    return status, data


class Index(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        try:
            if self.path.startswith('/simple/'):
                target = 'https://pypi.org' + self.path
                status, body = request(target, 12 * MIB)
                if status == 200:
                    document = json.loads(body)
                    files = []
                    for item in document['files']:
                        url = urlsplit(urljoin(target, item['url']))
                        if url.scheme != 'https' or url.netloc != 'files.pythonhosted.org' or not item['filename'].endswith('.whl'):
                            continue
                        digest = item['hashes'].get('sha256')
                        if not digest or len(digest) != 64 or any(char not in '0123456789abcdef' for char in digest):
                            continue
                        files.append({**item, 'url': url.path + '#sha256=' + digest,
                                      'core-metadata': False, 'data-dist-info-metadata': False})
                    body = json.dumps({**document, 'files': files}).encode()
                media = 'application/vnd.pypi.simple.v1+json'
            else:
                status, body = request('https://files.pythonhosted.org' + self.path, MAX_WHEEL)
                media = 'application/octet-stream'
            self.send_response(status)
            self.send_header('Content-Type', media)
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
            self.send_error(502)


def wheel_bundle(pins):
    wheelhouse = WORK / 'wheels'
    wheelhouse.mkdir()
    with http.server.HTTPServer(('127.0.0.1', 0), Index) as index:
        thread = threading.Thread(target=index.serve_forever, daemon=True)
        thread.start()
        try:
            result = subprocess.run([
                sys.executable, '-IB', '-m', 'pip', '--isolated', '--disable-pip-version-check', 'download',
                '--no-cache-dir', '--no-input', '--retries=0', '--timeout=18', '--only-binary=:all:',
                '--index-url', f'http://127.0.0.1:{index.server_port}/simple/', '--dest', str(wheelhouse), *pins,
            ], env={'PATH': '/usr/local/bin:/usr/bin:/bin', 'HOME': '/tmp', 'PIP_CONFIG_FILE': os.devnull,
                    'TMPDIR': str(WORK)}, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        finally:
            index.shutdown()
            thread.join()
    if result.returncode:
        raise ValueError('pip download failed')
    compatible = set(sys_tags())
    extracted = {}
    total = 0
    for file in sorted(wheelhouse.iterdir()):
        name, version, _, tags = parse_wheel_filename(file.name)
        total += file.stat().st_size
        if (len(extracted) >= MAX_FILES or name in extracted or not (tags & compatible)
                or total > MAX_BYTES or not 0 < file.stat().st_size <= MAX_WHEEL):
            raise ValueError('wheel limits or compatibility')
        with ZipFile(file) as wheel:
            metadata, = [item for item in wheel.infolist() if item.filename.endswith('.dist-info/METADATA')]
            if metadata.file_size > 256 * 1024:
                raise ValueError('wheel metadata exceeds budget')
            fields = BytesParser().parsebytes(wheel.read(metadata))
            if (canonicalize_name(fields['Name']) != name or str(version) != fields['Version']
                    or any(Requirement(requirement).url for requirement in fields.get_all('Requires-Dist', []))):
                raise ValueError('wheel identity or direct dependency rejected')
        data = file.read_bytes()
        extracted[name] = [f'{name}=={version}', file.name, hashlib.sha256(data).hexdigest(), base64.b64encode(data).decode()]
    if not set(pins).issubset(item[0] for item in extracted.values()):
        raise ValueError('missing pinned wheel')
    return list(extracted.values())


def main():
    kind, argument = json.loads(Path('/workspace/inputs/download.json').read_bytes())
    if kind == 'pypi':
        result = wheel_bundle(argument)
    elif kind == 'github':
        status, data = request(argument, 16 * MIB)
        if status != 200:
            raise ValueError('GitHub commit download failed')
        result = base64.b64encode(data).decode()
    else:
        raise ValueError('invalid download source')
    json.dump(result, sys.stdout, separators=(',', ':'))


if __name__ == '__main__':
    try:
        main()
    except Exception:
        raise SystemExit(1) from None
