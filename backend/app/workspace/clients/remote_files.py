"""Private SSH transport to the VM's pinned trusted-file worker image."""

import asyncio
import base64
import json
import re
import shlex
from hashlib import sha256
from io import BytesIO
from pathlib import PurePosixPath
from uuid import UUID

import anyio

from app.workspace.services.files import (
    ARTIFACT_BYTES,
    FILE_BUFFER,
    RESULT_BYTES,
    WorkspaceError,
)

MAX_REPLY_BYTES = 2 * 1024**2


class RemoteWorkspaceFiles:
    def __init__(self, host: str, root: str, image: str):
        if (
            not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._@-]{0,127}", host)
            or not re.fullmatch(r"sha256:[0-9a-f]{64}", image)
            or not re.fullmatch(r"/[a-zA-Z0-9_./-]{6,200}", root)
            or root != str(PurePosixPath(root))
            or ".." in PurePosixPath(root).parts
        ):
            raise ValueError(
                "Workspace 管理入口必须使用固定 SSH 目标、独立目录及镜像内容标识"
            )
        self.host = host
        self.root = root
        self.image = image

    async def request(self, operation: str, user_id: int, run_id: int, *, volume=None, output=None, input_stream=None, **arguments):
        if (output is not None) != (operation == "export_output"):
            raise WorkspaceError("invalid_operation")
        if input_stream is not None and (
            operation != "stage_input" or not 0 < arguments.get("size", 0) <= ARTIFACT_BYTES
        ):
            raise WorkspaceError("invalid_operation")
        content = arguments.get("content")
        if operation == "write" and isinstance(content, bytes) and len(content) > 1024**2:
            if len(content) > RESULT_BYTES:
                raise WorkspaceError("capacity_exceeded")
            arguments.pop("content")
            arguments.update(size=len(content), source_sha256=sha256(content).hexdigest())
            input_stream = BytesIO(content)
            content = None
        if operation == "edit":
            texts = [arguments[key].encode() for key in ("old_text", "new_text")]
            total = sum(map(len, texts))
            if total > RESULT_BYTES:
                raise WorkspaceError("capacity_exceeded")
            if total > 1024**2:
                for key in ("old_text", "new_text"):
                    arguments.pop(key)
                arguments.update(text_sizes=list(map(len, texts)), source_sha256=sha256(b"".join(texts)).hexdigest())
                input_stream = BytesIO(b"".join(texts))
        if isinstance(content, bytes):
            if len(content) > RESULT_BYTES:
                raise WorkspaceError("capacity_exceeded")
            arguments["content"] = base64.b64encode(content).decode("ascii")
        if isinstance(arguments.get("execution_id"), UUID):
            arguments["execution_id"] = str(arguments["execution_id"])
        payload = json.dumps(
            {
                "operation": operation,
                "user_id": user_id,
                "run_id": run_id,
                "arguments": arguments,
            },
            separators=(",", ":"),
        ).encode()
        if len(payload) > 4 * ((RESULT_BYTES + 2) // 3) + 8192:
            raise WorkspaceError("capacity_exceeded")
        if input_stream is not None:
            if len(payload) > 8192:
                raise WorkspaceError("invalid_request")
            payload = len(payload).to_bytes(4, "big") + payload
        source = self.root if volume is None else str(PurePosixPath(volume).parent)
        scope_args = [] if volume is None else [f"run-{user_id}-{run_id}"]
        command = shlex.join(
            [
                "docker",
                "run",
                "--pull",
                "never",
                "--rm",
                "-i",
                "--label",
                "axis.service=workspace-files",
                "--network",
                "none",
                "--read-only",
                "--cap-drop",
                "ALL",
                *([] if volume is None else ["--cap-add", "CHOWN", "--cap-add", "DAC_OVERRIDE"]),
                "--security-opt",
                "no-new-privileges",
                "--pids-limit",
                "16",
                "--memory",
                "192m",
                "--memory-swap",
                "192m",
                "--cpus",
                "0.25",
                "--log-driver",
                "none",
                "--mount",
                f"type=bind,src={source},dst=/authority",
                self.image,
                "python",
                "-B",
                "-m",
                "app.workspace.workers.files_worker",
                "/authority",
                *scope_args,
                *(["--binary-output"] if output is not None else []),
                *(["--binary-input"] if input_stream is not None else []),
            ]
        )
        if volume is not None:
            # A bare mount point is never accepted as the authority. The file
            # worker also checks the persistent scope marker after binding it.
            command = f"mountpoint -q -- {shlex.quote(source)} && {command}"
        try:
            process = await asyncio.create_subprocess_exec(
                "ssh",
                "-o",
                "BatchMode=yes",
                "-o",
                "ConnectTimeout=5",
                "-o",
                "StrictHostKeyChecking=yes",
                "--",
                self.host,
                command,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
        except OSError as exc:
            raise WorkspaceError("storage_unavailable") from exc
        try:
            async with asyncio.timeout(35):
                async with asyncio.TaskGroup() as tasks:
                    tasks.create_task(self.send(process, payload, input_stream))
                    response_task = tasks.create_task(
                        self.collect(process) if output is None else self.collect_output(process, output)
                    )
                if (status := await process.wait()) != 0:
                    raise WorkspaceError("workspace_unavailable_before_write" if status in {125, 126, 127} else "storage_unavailable")
            if output is not None:
                return response_task.result()
            response = json.loads(response_task.result())
            if not isinstance(response, dict) or not (
                "result" in response or "error" in response
            ):
                raise ValueError("Invalid Workspace reply")
        except ExceptionGroup as exc:
            errors = exc.subgroup(WorkspaceError)
            if errors is not None and len(errors.exceptions) == 1:
                raise errors.exceptions[0] from exc
            raise WorkspaceError("storage_unavailable") from exc
        except (TimeoutError, OSError, ValueError) as exc:
            raise WorkspaceError("storage_unavailable") from exc
        finally:
            if process.returncode is None:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
                await process.wait()
        if "error" in response:
            raise WorkspaceError(response["error"])
        return response["result"]

    @staticmethod
    async def send(process, payload, input_stream=None):
        try:
            process.stdin.write(payload)
            await process.stdin.drain()
            if input_stream is not None:
                while chunk := await anyio.to_thread.run_sync(input_stream.read, FILE_BUFFER):
                    process.stdin.write(chunk)
                    await process.stdin.drain()
        finally:
            process.stdin.close()

    @staticmethod
    async def collect(process):
        try:
            await process.stdout.readexactly(MAX_REPLY_BYTES + 1)
        except asyncio.IncompleteReadError as end:
            return end.partial
        raise ValueError("Workspace reply exceeded limit")

    @staticmethod
    async def collect_output(process, open_output):
        try:
            size = int.from_bytes(await process.stdout.readexactly(8), "big")
        except asyncio.IncompleteReadError as exc:
            raise WorkspaceError("storage_unavailable") from exc
        if not 0 < size <= ARTIFACT_BYTES:
            raise WorkspaceError("artifact_size_limit")
        target = open_output(size)
        copied = 0
        while chunk := await process.stdout.read(FILE_BUFFER):
            copied += len(chunk)
            if copied > size:
                raise WorkspaceError("output_changed")
            target.write(chunk)
        if copied != size:
            raise WorkspaceError("output_changed")
        target.flush()
        return copied
