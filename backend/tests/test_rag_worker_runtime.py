import asyncio
import os
import signal
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from uuid import uuid4

import pytest

from app.rag.runtime.embedding import EmbeddingItem
from app.rag.runtime.inference_queue import InferenceQueue, WorkerBusy, WorkerDeadline
from app.rag.runtime.retrieval_ipc import OnlineModelCalls
from app.rag.runtime.worker_ipc import (
    WorkerMessage,
    WorkerProtocolError,
    call_worker,
    open_worker_socket,
)
from app.rag.workers.rag_supervisor import stop_worker_process


@pytest.mark.asyncio
async def test_queue_fairness_and_one_active_computation():
    queue = InferenceQueue(online_limit=5)
    queue.start()
    complete_first = asyncio.Event()
    order = []
    executing = 0
    deadline = asyncio.get_running_loop().time() + 5

    async def run(label):
        nonlocal executing
        executing += 1
        assert executing == 1
        order.append(label)
        if label == "first":
            await complete_first.wait()
        executing -= 1
        return label

    async def request(label, online):
        return await queue.submit(lambda: run(label), deadline=deadline, online=online)

    try:
        first = asyncio.create_task(request("first", False))
        while not order:
            await asyncio.sleep(0)
        waiting = [asyncio.create_task(request(str(i), True)) for i in range(5)]
        batch = asyncio.create_task(request("import", False))
        await asyncio.sleep(0)
        with pytest.raises(WorkerBusy):
            await request("overflow", True)
        complete_first.set()
        await asyncio.gather(first, batch, *waiting)
        assert order == ["first", "0", "1", "2", "3", "import", "4"]
    finally:
        complete_first.set()
        await queue.close()


@pytest.mark.asyncio
async def test_expired_client_does_not_release_actually_running_slot():
    queue = InferenceQueue()
    queue.start()
    running = asyncio.Event()
    finish = asyncio.Event()
    next_start = asyncio.Event()
    clock = asyncio.get_running_loop().time

    async def first():
        running.set()
        await finish.wait()

    async def second():
        next_start.set()

    try:
        stuck = asyncio.create_task(
            queue.submit(first, deadline=clock() + 0.05, online=True)
        )
        await running.wait()
        with pytest.raises(WorkerDeadline, match="inference_timeout"):
            await stuck
        with pytest.raises(WorkerDeadline, match="queue_timeout"):
            await queue.submit(second, deadline=clock() + 0.05, online=True)
        assert not next_start.is_set()
        queued = asyncio.create_task(
            queue.submit(second, deadline=clock() + 2, online=True)
        )
        await asyncio.sleep(0.02)
        assert not next_start.is_set()
        finish.set()
        await queued
        assert next_start.is_set()
    finally:
        finish.set()
        await queue.close()


@pytest.fixture
def socket_path():
    with TemporaryDirectory(prefix="rag-w-", dir="/tmp") as directory:
        yield Path(directory) / "worker.sock"


@pytest.mark.asyncio
async def test_import_model_socket_bounds_long_document_deadline(socket_path):
    clock = asyncio.get_running_loop().time
    deadline = clock() + 120
    item = EmbeddingItem("a" * 64, "b" * 64, "c" * 64, "fixture", 2)

    def compute(request):
        assert request.operation == "import_embedding"
        assert 0 < request.deadline_monotonic - clock() <= 29
        assert request.payload["manifest_sha256"] == "d" * 64
        return {
            "items": [
                {
                    **{
                        key: request.payload["items"][0][key]
                        for key in ("chunk_id", "physical_id", "input_sha256")
                    },
                    "dense_vector": (1.0,) + (0.0,) * 1023,
                    "sparse_vector": {"7": 0.5},
                }
            ]
        }

    async with open_worker_socket(socket_path, compute):
        models = OnlineModelCalls(socket_path, "d" * 64, "e" * 64)
        (result,) = await models.embed_documents((item,), deadline)
        assert result.physical_id == item.physical_id and result.sparse_vector == {
            7: 0.5
        }


@pytest.mark.asyncio
async def test_online_ipc_distinguishes_deadlines_and_holds_actual_model_slot(
    socket_path,
):
    loop = asyncio.get_running_loop()
    clock = loop.time
    started = asyncio.Event()
    drain = Event()
    calls = []

    def compute(message):
        query = message.payload["query"]
        calls.append(query)
        if query == "running":
            loop.call_soon_threadsafe(started.set)
            assert drain.wait(3)
        return {"dense": [1.0], "sparse": {"7": 0.5}}

    async with open_worker_socket(socket_path, compute):
        models = OnlineModelCalls(socket_path, "a" * 64, "b" * 64)
        running = asyncio.create_task(models.query("running", clock() + 0.8))
        try:
            await asyncio.wait_for(started.wait(), 1)
            with pytest.raises(WorkerDeadline, match="queue_timeout"):
                await models.query("queued", clock() + 0.35)
            with pytest.raises(WorkerDeadline, match="inference_timeout"):
                await running
            assert calls == ["running"]
        finally:
            drain.set()
            await asyncio.gather(running, return_exceptions=True)
        assert await models.query("next", clock() + 2) == ([1.0], {7: 0.5})
        assert calls == ["running", "next"]


@pytest.mark.asyncio
async def test_real_child_private_unix_socket_and_sigterm_cleanup(socket_path):
    path = socket_path
    code = """
import asyncio
import sys
from pathlib import Path
from app.rag.workers.rag_worker import serve_model_worker

def build():
    def infer(request):
        return {"pid": __import__("os").getpid(), "marker": request.payload["marker"]}
    return infer

asyncio.run(serve_model_worker(Path(sys.argv[1]), build))
"""
    child = await asyncio.create_subprocess_exec(sys.executable, "-c", code, str(path))
    try:
        async with asyncio.timeout(8):
            # bind 后系统先创建节点，Worker 再收紧权限；两步完成才可用。
            while not path.is_socket() or path.stat().st_mode & 0o777 != 0o600:
                assert child.returncode is None
                await asyncio.sleep(0.01)
        assert path.stat().st_mode & 0o777 == 0o600
        msg = WorkerMessage(
            request_id=uuid4(),
            operation="query_embedding",
            deadline_monotonic=asyncio.get_running_loop().time() + 2,
            payload={"marker": "controlled"},
        )
        assert await call_worker(path, msg) == {
            "pid": child.pid,
            "marker": "controlled",
        }
        assert child.pid != os.getpid()
    finally:
        assert await stop_worker_process(child, graceful_seconds=3) == 0
    assert not path.exists()


@pytest.mark.asyncio
async def test_model_ipc_uses_host_clock_across_different_event_loops(socket_path):
    def infer(request):
        assert request.payload["query"] == "linked clocks"
        return {"dense": [1.0], "sparse": {"7": 0.5}}

    def run_client():
        async def query():
            loop = asyncio.get_running_loop()
            original_time = loop.time
            # 模拟独立客户端的循环时钟基准偏移，服务端循环保持原时钟。
            loop.time = lambda: original_time() + 6000
            models = OnlineModelCalls(socket_path, "0" * 64, "1" * 64)
            return await models.query("linked clocks", loop.time() + 2)

        return asyncio.run(query())

    async with open_worker_socket(socket_path, infer):
        assert await asyncio.to_thread(run_client) == ([1.0], {7: 0.5})


@pytest.mark.asyncio
async def test_supervisor_confirmed_hard_exit_for_unresponsive_child():
    source = "import signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); print('ready',flush=True); time.sleep(30)"
    worker = await asyncio.create_subprocess_exec(
        sys.executable, "-c", source, stdout=asyncio.subprocess.PIPE
    )
    try:
        assert await asyncio.wait_for(worker.stdout.readline(), 5) == b"ready\n"
    finally:
        assert (
            await stop_worker_process(worker, graceful_seconds=0.05) == -signal.SIGKILL
        )


@pytest.mark.asyncio
async def test_ipc_refuses_nonprivate_directory(socket_path):
    public = socket_path.parent / "visible"
    public.mkdir(mode=0o755)
    with pytest.raises(WorkerProtocolError, match="独享"):
        async with open_worker_socket(public / "sock", lambda _payload: None):
            pytest.fail("公共目录不能创建 Worker socket")
