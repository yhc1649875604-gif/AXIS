import asyncio
from contextlib import suppress


async def stop_worker_process(process, *, graceful_seconds: float):
    if process.returncode is None:
        with suppress(ProcessLookupError):
            process.terminate()
        try:
            async with asyncio.timeout(graceful_seconds):
                await process.wait()
        except TimeoutError:
            with suppress(ProcessLookupError):
                process.kill()
            await process.wait()
    # 进程退出是必要证据。已经发往 OSS/Milvus 的请求仍须独立确认收敛。
    return process.returncode
