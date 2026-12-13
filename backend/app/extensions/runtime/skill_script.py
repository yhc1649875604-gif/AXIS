"""Prepare bounded Skill sources for the existing validation and Run Sandboxes."""

import base64
import json
import shlex

SCRIPT_PACKAGE_BYTES = 18 * 1024
SCRIPT_SUFFIXES = {'.py', '.sh'}

_VALIDATOR = '''
import json
import subprocess
from pathlib import Path

scripts = json.loads(Path('/workspace/inputs/skill-scripts.json').read_bytes())
for path, content in scripts.items():
    if path.endswith('.py'):
        compile(content, path, 'exec', dont_inherit=True)
    elif subprocess.run(['/bin/sh', '-n'], input=content.encode(), check=False).returncode != 0:
        raise SystemExit(1)
'''

_RUNNER = '''
import base64
import json
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

files, script, arguments, asset_bundle = json.loads(base64.b64decode(sys.argv[1]))
if asset_bundle is not None:
    files.update(json.loads(Path(asset_bundle).read_bytes()))
with TemporaryDirectory(prefix='axis-skill-', dir='/tmp') as scratch:
    root = Path(scratch)
    for path, content in files.items():
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(base64.b64decode(content['base64']) if isinstance(content, dict) else content.encode('utf-8'))
        target.chmod(0o400)
    entry = root / script
    environment = {'PATH': '/usr/local/bin:/usr/bin:/bin', 'HOME': scratch, 'AXIS_SKILL_DIR': scratch}
    interpreter = [sys.executable, '-IB'] if script.endswith('.py') else ['/bin/sh']
    result = subprocess.run([*interpreter, str(entry), *arguments], cwd='/workspace/work', env=environment)
raise SystemExit(result.returncode if result.returncode >= 0 else 128 - result.returncode)
'''


def compact(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':')).encode()


def sandbox_command(files, path, arguments, asset_bundle):
    payload = base64.b64encode(compact([files, path, arguments, asset_bundle])).decode('ascii')
    return shlex.join(['python', '-IB', '-c', _RUNNER, payload])


async def validate_scripts(sandbox, user_id, scripts):
    from app.sandbox.clients.sandbox_inputs import write_sandbox_input
    from app.sandbox.services.docker_environment import EnvironmentKind

    def stage(volume):
        write_sandbox_input(sandbox.volumes.host, volume, 'skill-scripts.json', compact(scripts))
        write_sandbox_input(sandbox.volumes.host, volume, 'validate-skill.py', _VALIDATOR.encode())

    async with sandbox.temporary(EnvironmentKind.VALIDATION, user_id, 1, stage) as container:
        result = await sandbox.execute(container, 'python -IB /workspace/inputs/validate-skill.py', timeout=6, max_output=4096)
    return result.exit_code == 0 and not result.timed_out and not result.truncated
