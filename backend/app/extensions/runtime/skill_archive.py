"""Decode untrusted ZIPs inside the existing Validation container."""

import json
from pathlib import Path

from app.extensions.services import skill_packages
from app.skills.services.skill_document import InvalidSkill


def archive_worker():
    # Reuse exactly the same structural rules. The minimal image has no app dependencies.
    source = Path(skill_packages.__file__).read_text()
    omit = ('from app.extensions.runtime.skill_script ', 'from app.skills.services.skill_document ')
    source = '\n'.join(line for line in source.splitlines() if not line.startswith(omit))
    return 'from __future__ import annotations\n' + source + '''
SCRIPT_PACKAGE_BYTES = 18 * 1024
SCRIPT_SUFFIXES = {'.py', '.sh'}
SKILL_DOCUMENT_BYTES = 131072
SkillDocument = object
class InvalidSkill(Exception):
    pass

def parse_skill_document(data, directory):
    from types import SimpleNamespace
    return SimpleNamespace(instructions='structure only')

from pathlib import Path
import sys
root = Path('/workspace/inputs')
try:
    pieces = sorted(root.glob('archive-*.txt'))
    archive = base64.b64decode(''.join(path.read_text() for path in pieces), validate=True)
    directory, subtree, python_source = json.loads((root / 'directory.txt').read_text())
    if python_source:
        import stat
        with ZipFile(BytesIO(archive)) as incoming:
            entries = incoming.infolist()
            if len(entries) > 20000:
                raise ValueError
            match, = [entry for entry in entries if entry.orig_filename.partition('/')[2] == subtree + '/tool.py']
            if (not 0 < match.file_size <= 65536 or match.flag_bits & 1
                    or stat.S_IFMT(match.external_attr >> 16) not in (0, stat.S_IFREG)
                    or match.compress_type not in (ZIP_STORED, ZIP_DEFLATED)):
                raise ValueError
            sys.stdout.buffer.write(incoming.read(match))
        raise SystemExit(0)
    if subtree is not None:
        selected = BytesIO()
        with ZipFile(BytesIO(archive)) as incoming, ZipFile(selected, mode='w') as outgoing:
            entries = incoming.infolist()
            if len(entries) > 20000:
                raise InvalidSkill('too many source paths')
            total = 0
            for entry in entries:
                top, _, relative = entry.orig_filename.partition('/')
                if not top or not relative.startswith(subtree + '/'):
                    continue
                path = relative.removeprefix(subtree + '/')
                if not path:
                    continue
                total += entry.file_size
                if total > PACKAGE_BYTES or len(outgoing.infolist()) >= PACKAGE_FILES * 2:
                    raise InvalidSkill('selected GitHub directory exceeds limits')
                if entry.flag_bits & 1 or entry.compress_type not in (ZIP_STORED, ZIP_DEFLATED):
                    raise InvalidSkill('unsupported archive entry')
                content = incoming.read(entry)
                copy = type(entry)(directory + '/' + path)
                copy.external_attr = entry.external_attr
                outgoing.writestr(copy, content)
        archive = selected.getvalue()
    candidate = read_zip(directory, archive)
    sys.stdout.buffer.write(candidate.serialize())
except Exception:
    raise SystemExit(1) from None
'''


async def validate_archive(sandbox, user_id, directory, archive, *, subtree=None):
    data = await isolate_archive(sandbox, user_id, directory, archive, subtree=subtree)
    try:
        return skill_packages.validate_package(directory, json.loads(data))
    except (ValueError, RecursionError):
        raise InvalidSkill('ZIP 技能包未通过隔离结构校验') from None


async def isolate_archive(sandbox, user_id, directory, archive, *, subtree=None, python_source=False):
    from app.sandbox.clients.sandbox_inputs import write_sandbox_input
    from app.sandbox.services.docker_environment import EnvironmentKind, SandboxError

    def prepare(volume):
        host = sandbox.volumes.host
        write_sandbox_input(host, volume, 'validate-archive.py', archive_worker().encode())
        write_sandbox_input(host, volume, 'directory.txt', json.dumps([directory, subtree, python_source]).encode())
        for index, offset in enumerate(range(0, len(archive), 240_000)):
            write_sandbox_input(host, volume, f'archive-{index:03d}.txt', archive[offset:offset + 240_000].encode())

    if sandbox is None or not 0 < len(archive) <= 22_369_624:
        raise InvalidSkill('ZIP 技能包超出隔离输入上限或环境不可用')
    try:
        async with sandbox.temporary(EnvironmentKind.VALIDATION, user_id, 1, prepare) as container:
            result = await sandbox.execute(container, 'python -IB /workspace/inputs/validate-archive.py',
                                           timeout=8, max_output=skill_packages.PACKAGE_BYTES * 6 + 32768)
        if result.exit_code != 0 or result.timed_out or result.truncated:
            raise InvalidSkill('ZIP 技能包未通过隔离结构校验')
        return result.output
    except (SandboxError, OSError, ValueError, RecursionError):
        raise InvalidSkill('ZIP 技能包未通过隔离结构校验') from None
