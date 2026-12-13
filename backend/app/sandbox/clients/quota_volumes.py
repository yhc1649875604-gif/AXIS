"""Trusted VM storage allocator with physical byte and inode ceilings."""

import os
import re
import selectors
import shlex
import subprocess
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from uuid import UUID

from app.sandbox.services.docker_environment import EnvironmentKind, SandboxError, SandboxMounts

MIB = 1024**2
WORKER = Path(__file__).resolve().parents[1] / "workers" / "quota_volume.sh"


@dataclass(frozen=True)
class QuotaBudget:
    bytes_per_volume: int
    inodes_per_volume: int
    disk_budget_bytes: int
    host_reserve_bytes: int
    volume_slots: int

    def __post_init__(self):
        if not (
            16 * MIB <= self.bytes_per_volume <= 4_096 * MIB
            and self.bytes_per_volume % MIB == 0
            and 64 <= self.inodes_per_volume <= 65_536
            and self.bytes_per_volume <= self.disk_budget_bytes <= 1_048_576 * MIB
            and 256 * MIB <= self.host_reserve_bytes <= 1_048_576 * MIB
            and 1 <= self.volume_slots <= 256
        ):
            raise ValueError("无效的 Sandbox 磁盘及保留空间预算")


@dataclass(frozen=True)
class QuotaVolume:
    mounts: SandboxMounts
    filesystem_bytes: int
    filesystem_inodes: int


class QuotaVolumes:
    def __init__(self, host: str, root: str, budget: QuotaBudget):
        path = PurePosixPath(root)
        if (
            not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._@-]{0,127}", host)
            or not re.fullmatch(r"/var/(?:lib|tmp)/axis-sandbox-[a-z0-9.-]{3,60}", root)
            or str(path) != root
        ):
            raise ValueError("配额分配需要明确的 VM 管理目标及独立保留目录")
        self.host, self.root, self.budget = host, path, budget

    def allocate(self, kind, user_id, run_id, *, temporary_id: UUID | None = None):
        scope = self.scope(kind, user_id, run_id, temporary_id)
        output = self.request("allocate", scope)
        try:
            blocks, block_size, inodes = map(int, output.split())
            size = blocks * block_size
            if not 0 < size <= self.budget.bytes_per_volume or not 0 < inodes <= self.budget.inodes_per_volume * 2:
                raise ValueError
        except ValueError:
            raise SandboxError("无法确认实际文件系统配额") from None
        return QuotaVolume(self.mounts(kind, scope), size, inodes)

    def mounts(self, kind, scope):
        directory = self.root / scope / "volume"
        return SandboxMounts(
            inputs=str(directory / "inputs"),
            work=str(directory / "work"),
            outputs=str(directory / "outputs"),
            dependencies=str(directory / "dependencies") if kind == EnvironmentKind.RUN else None,
            wheels=str(directory / "wheels") if kind == EnvironmentKind.RUN else None,
        )

    def park(self, user_id, run_id):
        self.request("park", self.scope(EnvironmentKind.RUN, user_id, run_id, None))

    def reclaim(self, kind, user_id, run_id, *, temporary_id: UUID | None = None):
        self.request("reclaim", self.scope(kind, user_id, run_id, temporary_id))

    @staticmethod
    def scope(kind, user_id, run_id, temporary_id):
        if (
            not isinstance(kind, EnvironmentKind)
            or not 0 < user_id < 2**63 or not 0 < run_id < 2**63
            or (kind == EnvironmentKind.RUN) != (temporary_id is None)
        ):
            raise ValueError("无效的 Sandbox 存储身份")
        name = f"{kind}-{user_id}-{run_id}"
        return f"{name}-{temporary_id.hex}" if temporary_id is not None else name

    def request(self, verb, scope):
        budget = self.budget
        remote = shlex.join([
            "bash", "-s", "--", str(self.root), verb, scope,
            str(budget.bytes_per_volume), str(budget.inodes_per_volume),
            str(budget.disk_budget_bytes), str(budget.host_reserve_bytes), str(budget.volume_slots),
        ])
        try:
            result = subprocess.run(
                ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", "-o", "StrictHostKeyChecking=yes", "--", self.host, remote],
                input=WORKER.read_bytes(), capture_output=True, check=False, timeout=60,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise SandboxError("Sandbox 卷状态需要核查") from exc
        if result.returncode:
            # The remote command outputs only operational diagnostics, never file data.
            detail = result.stderr.decode(errors="replace").splitlines()
            code = detail[-1] if detail else "unknown"
            if code in {"active_workspace_limit", "disk_capacity_exceeded", "quota_busy", "volume_still_referenced",
                        "allocation_profile_changed", "volume_reclaimed", "volume_trim_failed"}:
                raise SandboxError(code)
            raise SandboxError("Sandbox 卷操作未确认完成")
        return result.stdout.decode("ascii")


    @contextmanager
    def admit_execution(self, container, slots):
        if not 1 <= slots <= self.budget.volume_slots or not re.fullmatch(r"[0-9a-f]{64}", container.id):
            raise SandboxError("无效的 Sandbox 执行身份")
        # A persistent reservation file tracks the actual container when SSH or
        # the local worker disappears before it confirms that processes stopped.
        script = """
set -euo pipefail
root=$1
identity=$2
slots=$3
[[ $(realpath -e -- "$root") = "$root" && $(stat -c '%u:%a' -- "$root") = 0:700 ]]
exec 9>"$root/.execution-gate"
flock -x -w 8 9
for ref in "$root"/.execution-ref-*; do
    if [[ -s "$ref" ]] && grep -Fxq -- "$identity" "$ref"; then exit 1; fi
done
for ((i=1; i<=slots; i++)); do
    lock="$root/.execution-$i"
    ref="$root/.execution-ref-$i"
    exec 8>"$lock"
    if ! flock -nx 8; then continue; fi
    if [[ -s "$ref" ]]; then
        read -r last < "$ref"
        [[ "$last" =~ ^[0-9a-f]{64}$ ]]
        # An interrupted holder may still start a stopped container. Only
        # removal makes reuse safe without the holder confirming completion.
        existing=$(docker ps -aq --no-trunc --filter "id=$last")
        if [[ -n "$existing" ]]; then continue; fi
    fi
    printf '%s\n' "$identity" > "$ref"
    flock -u 9
    printf 'ready\n'
    read -r release || exit 0
    [[ "$release" = stopped ]] && : > "$ref"
    exit 0
done
exit 1
"""
        command = shlex.join(["bash", "-c", script, "axis-sandbox-admission", str(self.root), container.id, str(slots)])
        process = subprocess.Popen(
            ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", "-o", "StrictHostKeyChecking=yes", "--", self.host, command],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        )
        try:
            with selectors.DefaultSelector() as reader:
                reader.register(process.stdout, selectors.EVENT_READ)
                if not reader.select(12) or os.read(process.stdout.fileno(), 32) != b"ready\n":
                    raise SandboxError("实际 VM 执行资源暂忙或无法确认")
            release = b"unconfirmed\n"
            try:
                yield
            finally:
                try:
                    container.reload()
                    state = container.attrs["State"]
                    if not state["Running"] and not state.get("Restarting"):
                        release = b"stopped\n"
                except Exception:
                    pass
                process.communicate(release, timeout=5)
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()
            process.stdin.close()
            process.stdout.close()
