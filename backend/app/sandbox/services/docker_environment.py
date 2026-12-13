"""Trusted Docker primitives shared by the three P3 environment types."""

import re
from contextlib import nullcontext
from dataclasses import dataclass
from enum import StrEnum
from pathlib import PurePosixPath
from queue import Empty, Queue
from threading import Lock, Thread
from uuid import uuid4

import docker
from docker.errors import DockerException, NotFound
from docker.types import LogConfig, Mount


class EnvironmentKind(StrEnum):
    RUN = "run"
    VALIDATION = "validation"
    EXTENSION = "extension"
    DOWNLOAD = "download"


class SandboxError(Exception):
    pass


class SandboxStopUnconfirmed(SandboxError):
    pass


@dataclass(frozen=True)
class SandboxLimits:
    cpus: float
    memory_bytes: int
    pids: int
    tmp_bytes: int
    execution_slots: int

    def __post_init__(self):
        if not (
            0.05 <= self.cpus <= 1
            and 64 * 1024**2 <= self.memory_bytes <= 1024**3
            and 8 <= self.pids <= 128
            and 1024**2 <= self.tmp_bytes <= self.memory_bytes // 4
            and 1 <= self.execution_slots <= 20
        ):
            raise ValueError("Sandbox limits must fit the configured host budget")


@dataclass(frozen=True)
class SandboxMounts:
    """Approved VM filesystem paths supplied by the trusted quota allocator."""

    inputs: str
    work: str | None = None
    outputs: str | None = None
    dependencies: str | None = None
    wheels: str | None = None
    egress: str | None = None

    def docker_mounts(self):
        definitions = (
            (self.inputs, "/workspace/inputs", True),
            (self.work, "/workspace/work", False),
            (self.outputs, "/workspace/outputs", False),
            (self.dependencies, "/workspace/dependencies", False),
            (self.wheels, "/workspace/wheels", True),
            (self.egress, "/run/axis-download.sock", True),
        )
        bindings = []
        used_paths = set()
        for source, target, read_only in definitions:
            if source is None:
                continue
            path = PurePosixPath(source)
            if not path.is_absolute() or source != str(path) or ".." in path.parts:
                raise ValueError(
                    "Sandbox mounts must be resolved by the trusted manager"
                )
            for existing in used_paths:
                if path.is_relative_to(existing) or existing.is_relative_to(path):
                    raise ValueError("Sandbox 挂载目录不可重叠")
            used_paths.add(path)
            bindings.append(
                Mount(target=target, source=source, type="bind", read_only=read_only)
            )
        return bindings


@dataclass(frozen=True)
class CommandResult:
    exit_code: int | None
    output: bytes
    truncated: bool = False
    timed_out: bool = False


class SandboxEnvironments:
    def __init__(
        self,
        client: docker.DockerClient,
        image_id: str,
        namespace: str,
        limits: SandboxLimits,
    ):
        if not re.fullmatch(r"sha256:[a-f0-9]{64}", image_id):
            raise ValueError("A pinned Sandbox image ID is required")
        if not re.fullmatch(r"[a-z][a-z0-9-]{2,31}", namespace):
            raise ValueError("A private Sandbox namespace is required")
        info = client.info()
        security = info.get("SecurityOptions", [])
        if not all(
            info.get(key)
            for key in ("MemoryLimit", "SwapLimit", "CpuCfsQuota", "PidsLimit")
        ) or not any(value.startswith("name=seccomp,") for value in security):
            raise SandboxError("实际 Docker 未提供所需隔离和限额控制")
        if client.images.get(image_id).id != image_id:
            raise SandboxError("Sandbox 基础镜像内容不匹配")
        self.client, self.image_id, self.namespace, self.limits = (
            client,
            image_id,
            namespace,
            limits,
        )
        self.lock = Lock()
        self.active: set[str] = set()
        self.unconfirmed: set[str] = set()

    def create(
        self, kind: EnvironmentKind, user_id: int, run_id: int, mounts: SandboxMounts
    ):
        if not isinstance(kind, EnvironmentKind) or user_id <= 0 or run_id <= 0:
            raise ValueError("Sandbox scope is invalid")
        if (kind is EnvironmentKind.DOWNLOAD) != (mounts.egress is not None):
            raise SandboxError("受限下载出口仅可挂载到独立下载环境")
        if kind != EnvironmentKind.RUN and mounts.dependencies is not None:
            raise SandboxError("隔离扩展环境不复用通用任务依赖")
        suffix = "" if kind == EnvironmentKind.RUN else f"-{uuid4().hex[:16]}"
        name = f"{self.namespace}-{kind}-{user_id}-{run_id}{suffix}"
        labels = {
            "axis.namespace": self.namespace,
            "axis.kind": str(kind),
            "axis.user": str(user_id),
            "axis.run": str(run_id),
        }
        host_mounts = mounts.docker_mounts()
        with self.lock:
            try:
                container = self.client.containers.get(name)
            except NotFound:
                return self.client.containers.create(
                    self.image_id,
                    ["infinity"],
                    entrypoint=["/bin/sleep"],
                    healthcheck={"test": ["NONE"]},
                    name=name,
                    labels=labels,
                    user="65532:65532",
                    network_mode="none",
                    read_only=True,
                    init=True,
                    cap_drop=["ALL"],
                    security_opt=["no-new-privileges:true"],
                    ipc_mode="private",
                    pids_limit=self.limits.pids,
                    mem_limit=self.limits.memory_bytes,
                    memswap_limit=self.limits.memory_bytes,
                    nano_cpus=int(self.limits.cpus * 10**9),
                    tty=False,
                    stdin_open=False,
                    log_config=LogConfig(type="none"),
                    mounts=host_mounts,
                    tmpfs={
                        "/tmp": f"nosuid,nodev,noexec,size={self.limits.tmp_bytes},mode=1777"
                    },
                    environment={"HOME": "/tmp", "PYTHONNOUSERSITE": "1"},
                    working_dir="/workspace/inputs",
                )
            actual = {
                (m["Source"], m["Destination"], m["RW"])
                for m in container.attrs["Mounts"]
            }
            expected = {
                (m["Source"], m["Target"], not m["ReadOnly"]) for m in host_mounts
            }
            if (
                container.labels != labels
                or container.attrs["Image"] != self.image_id
                or actual != expected
            ):
                raise SandboxError("已存在的环境与本次执行身份或挂载不一致")
            self._verify_configuration(container)
            return container

    def _verify_configuration(self, container):
        host_config = container.attrs["HostConfig"]
        container_config = container.attrs["Config"]
        expected = {
            "NetworkMode": "none",
            "ReadonlyRootfs": True,
            "Init": True,
            "CapDrop": ["ALL"],
            "IpcMode": "private",
            "PidsLimit": self.limits.pids,
            "Memory": self.limits.memory_bytes,
            "MemorySwap": self.limits.memory_bytes,
            "NanoCpus": int(self.limits.cpus * 10**9),
            "Tmpfs": {"/tmp": f"nosuid,nodev,noexec,size={self.limits.tmp_bytes},mode=1777"},
        }
        if (
            any(host_config.get(key) != value for key, value in expected.items())
            or host_config.get("SecurityOpt") != ["no-new-privileges:true"]
            or host_config.get("LogConfig", {}).get("Type") != "none"
            or host_config.get("RestartPolicy", {}).get("Name") not in {"", "no"}
            or any(host_config.get(key) for key in ("Privileged", "CapAdd", "Devices", "DeviceRequests", "DeviceCgroupRules", "Binds"))
            or any(host_config.get(key) == "host" for key in ("PidMode", "UTSMode", "UsernsMode"))
            or container_config.get("User") != "65532:65532"
            or container_config.get("Entrypoint") != ["/bin/sleep"]
            or container_config.get("Cmd") != ["infinity"]
            or container_config.get("Healthcheck", {}).get("Test") != ["NONE"]
        ):
            raise SandboxError("容器实际配置与批准的隔离和资源限制不一致")

    def _require_owned(self, container):
        container.reload()
        if (
            container.labels.get("axis.namespace") != self.namespace
            or container.attrs["Image"] != self.image_id
            or not container.name.startswith(f"{self.namespace}-")
        ):
            raise SandboxError("拒绝管理非本服务的 Docker 容器")

    def _stop_container(self, container) -> None:
        try:
            self._require_owned(container)
            if container.attrs["State"]["Running"]:
                container.kill()
            container.reload()
            if container.attrs["State"]["Running"] or container.attrs["State"].get(
                "Restarting"
            ):
                raise SandboxStopUnconfirmed("未确认 Sandbox 已停止")
        except DockerException as exc:
            raise SandboxStopUnconfirmed("未确认 Sandbox 已停止") from exc
        self.unconfirmed.discard(container.id)

    def stop(self, container) -> None:
        with self.lock:
            self._stop_container(container)

    def destroy(self, container) -> None:
        with self.lock:
            if container.id in self.active:
                raise SandboxError("容器还有在途执行，不能销毁")
            self._stop_container(container)
            container.remove(v=False)

    def destroy_run(self, user_id, run_id, mounts):
        name = f"{self.namespace}-run-{user_id}-{run_id}"
        try:
            container = self.client.containers.get(name)
        except NotFound:
            return
        except DockerException as exc:
            raise SandboxError("无法确认 Run 容器状态") from exc
        expected = {(m["Source"], m["Target"], not m["ReadOnly"]) for m in mounts.docker_mounts()}
        actual = {(m["Source"], m["Destination"], m["RW"]) for m in container.attrs["Mounts"]}
        if container.labels != {"axis.namespace": self.namespace, "axis.kind": "run",
                                "axis.user": str(user_id), "axis.run": str(run_id)} or actual != expected:
            raise SandboxError("Run 容器归属或挂载不一致")
        try:
            self.destroy(container)
        except NotFound:
            return
        except DockerException as exc:
            raise SandboxError("无法确认 Run 容器已回收") from exc

    def execute(
        self, container, command: str, *, timeout: float, max_output: int = 32 * 1024**2,
        admission=None,
    ):
        # Keep the VM ticket through stop verification. Other processes using
        # the same allocation namespace share the physical execution ceiling.
        with admission if admission is not None else nullcontext():
            return self._execute(container, command, timeout=timeout, max_output=max_output)

    def _execute(self, container, command, *, timeout, max_output):
        if not (
            0 < timeout <= 600
            and 1 <= max_output <= 32 * 1024**2
            and 0 < len(command.encode()) <= 32768
        ):
            raise ValueError("Sandbox command, timeout or output limit is invalid")
        with self.lock:
            self._require_owned(container)
            self._verify_configuration(container)
            occupied = self.active | self.unconfirmed
            if container.id in occupied or len(occupied) >= self.limits.execution_slots:
                raise SandboxError("Sandbox 执行资源暂忙")
            if container.attrs["State"]["Running"] or container.attrs["State"].get("Restarting"):
                raise SandboxStopUnconfirmed("已有容器未确认停止，须先核查实际状态")
            self.active.add(container.id)
            try:
                container.start()
                execution = self.client.api.exec_create(container.id, ["/bin/sh", "-c", command])
            except BaseException:
                self._end_execution(container)
                raise
        output = bytearray()
        complete: Queue = Queue(maxsize=1)

        def collect(execution_id: str):
            try:
                stream = self.client.api.exec_start(
                    execution_id, stream=True, tty=False
                )
                for chunk in stream:
                    left = max_output - len(output)
                    output.extend(chunk[:left])
                    if len(chunk) > left:
                        # SSH implementations cannot cancel CancellableStream.
                        # The caller stops the container and its output source.
                        complete.put(CommandResult(None, bytes(output), truncated=True))
                        return
                result = self.client.api.exec_inspect(execution_id)
                if result["Running"] or result["ExitCode"] is None:
                    raise SandboxError("命令退出状态无法确认")
                complete.put(CommandResult(result["ExitCode"], bytes(output)))
            except (DockerException, OSError, SandboxError) as exc:
                complete.put(exc)

        try:
            Thread(target=collect, args=(execution["Id"],), daemon=True).start()
            try:
                result = complete.get(timeout=timeout)
            except Empty:
                return CommandResult(None, bytes(output), timed_out=True)
            if isinstance(result, Exception):
                raise SandboxError("Sandbox 命令结果无法确认") from result
            return result
        finally:
            # Stop the container, not just the exec stream, to terminate descendants.
            with self.lock:
                self._end_execution(container)

    def _end_execution(self, container):
        try:
            self._stop_container(container)
        except SandboxError:
            self.unconfirmed.add(container.id)
            raise
        finally:
            self.active.remove(container.id)
