import asyncio
import json
import os
import stat
from collections.abc import Callable
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from time import monotonic
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.rag.runtime.identity import canonical_json
from app.rag.runtime.inference_queue import InferenceQueue, WorkerBusy, WorkerDeadline

MAX_FRAME_BYTES = 1024 * 1024


class WorkerMessage(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    request_id: UUID
    operation: Literal["query_embedding", "rerank", "import_embedding"]
    deadline_monotonic: float = Field(gt=0, allow_inf_nan=False)
    payload: dict


class WorkerProtocolError(Exception):
    """IPC 响应格式、身份或权限异常。"""


def _private_socket_directory(path: Path):
    if not path.is_absolute() or len(os.fsencode(path)) > 103:
        raise WorkerProtocolError("Worker socket 需要可移植的短绝对路径")
    info = path.parent.lstat()
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.geteuid()
        or info.st_mode & 0o077
    ):
        raise WorkerProtocolError("Worker socket 父目录须由当前服务账号独享")


async def _frame(reader):
    try:
        data = await reader.readline()
    except ValueError:
        raise WorkerProtocolError("Worker 消息超出传输上限") from None
    if not data or len(data) > MAX_FRAME_BYTES or not data.endswith(b"\n"):
        raise WorkerProtocolError("Worker 消息帧不完整或超出传输上限")
    return data


async def _reply(writer, payload):
    packet = canonical_json(payload) + b"\n"
    if len(packet) > MAX_FRAME_BYTES:
        raise WorkerProtocolError("Worker 结果超出传输上限")
    writer.write(packet)
    async with asyncio.timeout(2):
        await writer.drain()


async def _run_request(queue, call, reader, request, deadline):
    # 单连接承载一条消息。客户端取消后连接关闭，等待中的任务退出。
    # 已进入实际模型的任务仍由队列持有设备槽，直到模型真正返回。
    compute = asyncio.create_task(
        queue.submit(
            lambda: asyncio.to_thread(call, request),
            deadline=deadline,
            online=request.operation != "import_embedding",
        )
    )
    closed = asyncio.create_task(reader.read(1))
    try:
        done, _ = await asyncio.wait(
            (compute, closed), return_when=asyncio.FIRST_COMPLETED
        )
        if closed in done:
            raise ConnectionError
        return await compute
    finally:
        for task in (compute, closed):
            if not task.done():
                task.cancel()
        await asyncio.gather(compute, closed, return_exceptions=True)


@asynccontextmanager
async def open_worker_socket(path: Path, call: Callable, *, connection_limit: int = 21):
    _private_socket_directory(path)
    if path.exists() or path.is_symlink():
        raise WorkerProtocolError("现有 socket 必须由原运行实例收尾")
    queue = InferenceQueue()
    queue.start()
    active: set[asyncio.Task] = set()

    async def handler(reader, writer):
        task = asyncio.current_task()
        # 容量覆盖排队及处理，额外连接不消费模型或创建无界等候。
        if len(active) >= connection_limit:
            writer.close()
            return
        active.add(task)
        request = None
        try:
            async with asyncio.timeout(2):
                request = WorkerMessage.model_validate_json(await _frame(reader))
            remaining = request.deadline_monotonic - monotonic()
            if not 0 < remaining <= 30:
                raise WorkerDeadline("queue_timeout")
            # 推理队列使用本进程的事件循环时钟，排队仍只消费 IPC 剩余期限。
            deadline = asyncio.get_running_loop().time() + remaining
            result = await _run_request(queue, call, reader, request, deadline)
            await _reply(
                writer, {"request_id": str(request.request_id), "result": result}
            )
        except (BrokenPipeError, ConnectionError):
            pass
        except (
            WorkerBusy,
            WorkerDeadline,
            WorkerProtocolError,
            ValidationError,
            TimeoutError,
        ) as error:
            status = (
                "busy"
                if isinstance(error, WorkerBusy)
                else error.stage
                if isinstance(error, WorkerDeadline)
                else "deadline"
                if isinstance(error, TimeoutError)
                else "protocol"
            )
            with suppress(OSError, WorkerProtocolError, TimeoutError):
                await _reply(
                    writer,
                    {
                        "request_id": str(request.request_id) if request else None,
                        "error": status,
                    },
                )
        except Exception:
            # 模型异常文本可能包含原文及本地路径，IPC 只返回稳定错误码。
            with suppress(OSError, WorkerProtocolError, TimeoutError):
                await _reply(
                    writer,
                    {
                        "request_id": str(request.request_id) if request else None,
                        "error": "inference_failed",
                    },
                )
        finally:
            active.discard(task)
            writer.close()
            with suppress(OSError):
                await writer.wait_closed()

    try:
        async with await asyncio.start_unix_server(
            handler, path=str(path), limit=MAX_FRAME_BYTES, backlog=connection_limit
        ):
            path.chmod(0o600)
            yield
    finally:
        await queue.close()
        if active:
            await asyncio.gather(*tuple(active), return_exceptions=True)


def require_worker_socket(path: Path):
    _private_socket_directory(path)
    info = path.lstat()
    if (
        not stat.S_ISSOCK(info.st_mode)
        or info.st_uid != os.geteuid()
        or info.st_mode & 0o077
    ):
        raise WorkerProtocolError("Worker socket 类型、所有者或权限不正确")


async def call_worker(path: Path, request: WorkerMessage, *, reply_deadline=None):
    require_worker_socket(path)
    # 同一主机的单调时钟用于同一个绝对截止，包括连接和排队开销。
    if not 0 < request.deadline_monotonic - monotonic() <= 30:
        raise WorkerDeadline
    if reply_deadline is None:
        reply_deadline = request.deadline_monotonic
    if (
        not request.deadline_monotonic
        <= reply_deadline
        <= request.deadline_monotonic + 0.05
    ):
        raise WorkerProtocolError("响应期限不在有界传输窗口内")
    async with asyncio.timeout(reply_deadline - monotonic()):
        reader, writer = await asyncio.open_unix_connection(
            str(path), limit=MAX_FRAME_BYTES
        )
        try:
            await _reply(writer, request.model_dump(mode="json"))
            message = json.loads(await _frame(reader))
            if message.get("request_id") != str(request.request_id):
                raise WorkerProtocolError("Worker 响应关联 ID 不符")
            if "error" in message:
                error = message["error"]
                if error == "busy":
                    raise WorkerBusy
                if error in {
                    "deadline",
                    "queue_timeout",
                    "inference_timeout",
                    "retrieval_timeout",
                }:
                    raise WorkerDeadline(
                        "retrieval_timeout" if error == "deadline" else error
                    )
                raise WorkerProtocolError("Worker 无法交付模型结果")
            return message["result"]
        finally:
            writer.close()
            with suppress(OSError):
                await writer.wait_closed()
