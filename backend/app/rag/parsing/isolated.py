import asyncio
import os
import signal
from pathlib import Path
from tempfile import TemporaryDirectory

from app.rag.parsing.canonical import read_canonical
from app.rag.parsing.text_loaders import ParseRejected
from app.rag.workers.rag_supervisor import stop_worker_process

_MAX_RESULT_BYTES = 32 * 1024**2


async def _wait_with_memory_limit(process, rss_bytes):
    from psutil import NoSuchProcess, Process

    measured = Process(process.pid)
    while process.returncode is None:
        try:
            if measured.memory_info().rss > rss_bytes:
                raise ParseRejected("parser_memory_limit_exceeded")
        except NoSuchProcess:
            break
        try:
            async with asyncio.timeout(0.1):
                return await process.wait()
        except TimeoutError:
            continue
    return await process.wait()


async def run_isolated_parser(
    source,
    plan,
    *,
    python,
    models,
    config_version,
    wall_seconds,
    cpu_seconds,
    rss_bytes,
    os_isolator,
):
    if not os_isolator or not Path(os_isolator[0]).is_absolute():
        raise ParseRejected("parser_os_network_isolation_required")
    if min(wall_seconds, cpu_seconds, rss_bytes) <= 0:
        raise ValueError("解析进程资源上限必须为正")
    project = Path(__file__).resolve().parents[3]
    with TemporaryDirectory(prefix="rag-parser-") as directory:
        work = Path(directory)
        task_file = work / "input.json"
        result_file = work / "result.json"
        task_file.write_text(plan.model_dump_json(), encoding="utf-8")
        # 子进程只继承运行所需的白名单环境。没有 API、数据库和对象存储凭据。
        env = {
            "PATH": os.defpath,
            "PYTHONPATH": str(project),
            "PYTHONNOUSERSITE": "1",
            "TMPDIR": directory,
            "HOME": directory,
            "HF_HOME": str(work / "hf"),
            "TOKENIZERS_PARALLELISM": "false",
            "HF_HUB_OFFLINE": "1",
            "TRANSFORMERS_OFFLINE": "1",
        }
        with (work / "parser.log").open("wb") as log:
            async with asyncio.timeout(wall_seconds):
                process = await asyncio.create_subprocess_exec(
                    *os_isolator,
                    str(Path(python).absolute()),
                    "-m",
                    "app.rag.parsing.process",
                    str(Path(source).resolve()),
                    str(task_file),
                    str(result_file),
                    config_version,
                    str(models.resolve()) if models else "-",
                    str(cpu_seconds),
                    str(_MAX_RESULT_BYTES),
                    cwd=directory,
                    env=env,
                    stdin=asyncio.subprocess.DEVNULL,
                    stdout=log,
                    stderr=log,
                )
                try:
                    code = await _wait_with_memory_limit(process, rss_bytes)
                finally:
                    if process.returncode is None:
                        await stop_worker_process(process, graceful_seconds=0.5)
        if code in (-signal.SIGXCPU, -signal.SIGXFSZ):
            raise ParseRejected("parser_resource_limit_exceeded")
        if (
            code != 0
            or not result_file.is_file()
            or result_file.stat().st_size > _MAX_RESULT_BYTES
        ):
            raise ParseRejected("parser_process_failed")
        return read_canonical(
            result_file.read_bytes(),
            plan.scope,
            plan.source.id,
            plan.source.sha256,
            require_parsed=False,
        )
