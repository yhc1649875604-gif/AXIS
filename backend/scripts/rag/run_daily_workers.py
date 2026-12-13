"""日常 5173 工作台的本机 Worker 入口。前后端仍使用现有启动命令。"""

import os
import signal
import socket
import subprocess
import sys
import time

from app.core.config import BASE_DIR, settings
from app.rag.runtime.deployment import development_target

OFFLINE_MODEL = """
import asyncio, socket, sys
def offline(event, args):
    if event == 'socket.getaddrinfo' or (
        event in {'socket.connect', 'socket.sendto'}
        and args[0].family in {socket.AF_INET, socket.AF_INET6}
    ):
        raise RuntimeError('model worker network denied')
sys.addaudithook(offline)
from app.rag.workers.model_worker import main
asyncio.run(main())
"""


def socket_state(path):
    if not path.exists():
        return False
    if path.is_symlink() or not path.is_socket():
        raise ValueError("模型 socket 路径冲突")
    with socket.socket(socket.AF_UNIX) as client:
        client.settimeout(1)
        try:
            client.connect(str(path))
        except ConnectionRefusedError:
            return False
    return True


def main():
    if not development_target(settings) or not settings.rag.model_socket:
        return
    model_socket = settings.rag.model_socket
    if not model_socket.is_absolute() or model_socket.parent.stat().st_mode & 0o077:
        raise ValueError("日常模型 socket 必须在本机私有目录")
    if socket_state(model_socket):
        raise ValueError("日常模型 Worker 已在运行")
    os.umask(0o077)
    env = os.environ | {"HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1"}
    processes = []

    def stop(*_):
        raise KeyboardInterrupt

    def start(*args):
        process = subprocess.Popen([sys.executable, *args], cwd=BASE_DIR, env=env)
        processes.append(process)
        return process

    signal.signal(signal.SIGTERM, stop)
    try:
        model_start = time.monotonic()
        model = start("-c", OFFLINE_MODEL)
        for _ in range(90):
            if model.poll() is not None:
                raise RuntimeError("日常模型 Worker 启动失败")
            if socket_state(model_socket):
                break
            time.sleep(1)
        else:
            raise RuntimeError("日常模型 Worker 就绪超时")
        print(
            f"rag_daily_model_ready elapsed_ms={int((time.monotonic() - model_start) * 1000)}",
            flush=True,
        )
        start("-m", "app.assets.workers.asset_verification")
        start("-m", "app.rag.workers.import_worker")
        print("日常 Asset、模型及导入 Worker 已启动", flush=True)
        while all(process.poll() is None for process in processes):
            time.sleep(1)
        raise RuntimeError("日常 Worker 意外退出")
    except KeyboardInterrupt:
        pass
    finally:
        for process in reversed(processes):
            if process.poll() is None:
                process.terminate()
        for process in reversed(processes):
            process.wait(timeout=110)


if __name__ == "__main__":
    main()
