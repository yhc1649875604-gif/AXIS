"""Stage trusted bounded input records into the read-only quota volume leaf."""

import hashlib
import re
import shlex
import subprocess

from app.sandbox.services.docker_environment import SandboxError

_WRITE_INPUT = '''
set -eu
umask 022
path=$1
expected=$2
limit=$3
[ ! -e "$path" ] && [ ! -L "$path" ]
# A staging failure never replaces an existing input.
set -C
head -c "$((limit + 1))" > "$path"
[ "$(stat -c '%s' "$path")" -le "$limit" ]
actual=$(sha256sum < "$path")
[ "${actual%% *}" = "$expected" ]
chmod 0444 "$path"
'''


def write_sandbox_input(host, volume, filename, data, *, limit=262144):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.+-]{0,180}", filename) or not 0 <= len(data) <= limit <= 12 * 1024**2:
        raise SandboxError("Sandbox 输入名称或大小不符合限制")
    path = f"{volume.mounts.inputs}/{filename}"
    remote = shlex.join(["bash", "-c", _WRITE_INPUT, "axis-input", path, hashlib.sha256(data).hexdigest(), str(limit)])
    try:
        result = subprocess.run(
            ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", "-o", "StrictHostKeyChecking=yes", "--", host, remote],
            input=data, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15,
        )
    except (OSError, subprocess.TimeoutExpired):
        raise SandboxError("未能确认隔离输入写入") from None
    if result.returncode:
        raise SandboxError("隔离输入写入或内容校验失败")
