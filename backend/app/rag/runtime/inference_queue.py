import asyncio
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass


class WorkerBusy(Exception):
    """Worker 未就绪或队列已满。"""


class WorkerDeadline(TimeoutError):
    """请求在同一截止时间内无法交付。"""

    def __init__(self, stage="retrieval_timeout"):
        super().__init__(stage)
        self.stage = stage


@dataclass(frozen=True)
class WorkItem:
    call: Callable[[], Awaitable]
    deadline: float
    output: asyncio.Future


class InferenceQueue:
    def __init__(self, online_limit: int = 16, online_streak: int = 4):
        if online_limit < 1 or online_streak < 1:
            raise ValueError("推理队列容量与连续在线批次必须为正")
        self._online = deque()
        self._imports = deque()
        self._online_limit = online_limit
        self._online_streak = online_streak
        self._streak = 0
        self._changed = asyncio.Event()
        self._runner = None
        self._accepting = False

    def start(self):
        if self._runner is not None:
            raise RuntimeError("推理调度器已启动")
        self._accepting = True
        self._runner = asyncio.create_task(self._run())

    async def submit(self, call, *, deadline, online: bool):
        loop = asyncio.get_running_loop()
        if deadline <= loop.time():
            raise WorkerDeadline("queue_timeout")
        queue = self._online if online else self._imports
        if not self._accepting or len(queue) >= (self._online_limit if online else 1):
            raise WorkerBusy
        item = WorkItem(call, deadline, loop.create_future())
        queue.append(item)
        self._changed.set()
        try:
            async with asyncio.timeout_at(deadline):
                return await item.output
        except WorkerDeadline:
            raise
        except TimeoutError:
            stage = "queue_timeout" if item in queue else "inference_timeout"
            raise WorkerDeadline(stage) from None
        finally:
            # 若仍排队，移除可立即归还等待容量。若已经执行，实际调用结束前由 _run 继续持槽。
            if item in queue:
                queue.remove(item)

    def _take(self):
        if self._imports and (not self._online or self._streak >= self._online_streak):
            self._streak = 0
            return self._imports.popleft()
        if self._online:
            self._streak += 1
            return self._online.popleft()
        return None

    async def _run(self):
        loop = asyncio.get_running_loop()
        while self._accepting:
            self._changed.clear()
            item = self._take()
            if item is None:
                await self._changed.wait()
                continue
            if item.output.done():
                continue
            if item.deadline <= loop.time():
                item.output.set_exception(WorkerDeadline("queue_timeout"))
                continue
            try:
                # 客户端期限和取消均关闭交付，绝不取消这里已在运行的模型调用。
                result = await item.call()
            except Exception as error:
                if not item.output.done():
                    item.output.set_exception(error)
            else:
                if not item.output.done():
                    if item.deadline <= loop.time():
                        item.output.set_exception(WorkerDeadline("inference_timeout"))
                    else:
                        item.output.set_result(result)

    async def close(self):
        self._accepting = False
        for queue in (self._online, self._imports):
            while queue:
                item = queue.popleft()
                if not item.output.done():
                    item.output.set_exception(WorkerBusy())
        self._changed.set()
        if self._runner is not None:
            # 对同步推理仅等待真实退出。卡死时由独立监督进程终止整个子进程。
            await asyncio.shield(self._runner)
