"""仅供断网容器使用的 AXIS 镜像自检。不启动任务循环，不连接数据库。"""

import asyncio
import os
import socket
import sys
import tempfile
import wave
from pathlib import Path
from types import SimpleNamespace


def prepare():
    if (
        sys.platform != "linux"
        or sys.version_info[:2] != (3, 13)
        or sys.flags.optimize
        or os.getuid() != 10001
        or {name for _, name in socket.if_nameindex()} != {"lo"}
        or (Path(__file__).resolve().parents[1] / ".env").exists()
    ):
        raise SystemExit("仅在隔离的 AXIS 检查容器内运行此验证")
    # 在导入 Settings 之前覆盖环境；库名仅用于走现有 Harness 启动校验。
    os.environ.clear()
    os.environ.update(
        HOME="/tmp",
        TMPDIR="/tmp",
        PYTHONDONTWRITEBYTECODE="1",
        DB_HOST="offline.invalid",
        DB_NAME="harness_p1_dev",
        DB_USER="offline",
        DB_PASSWORD="unused",
        HARNESS_ENABLED="true",
        DEVICE_BRIDGE_ENABLED="true",
        QW_LLM_MODEL="qwen-plus",
        QW_LLM_API_KEY="unused",
        QW_LLM_BASE_URL="https://offline.invalid/v1",
        DP_LLM_MODEL="deepseek-v4-pro",
        DP_LLM_API_KEY="unused",
        DP_LLM_BASE_URL="https://offline.invalid/v1",
        JWT_SECRET_KEY="unused",
        TAVILY_KEY="unused",
        OSS_REGION="cn-hongkong",
        OSS_BUCKET="offline",
        OSS_ACCESS_KEY_ID="unused",
        OSS_ACCESS_KEY_SECRET="unused",
        OSS_UPLOAD_ROLE_ARN="unused",
    )


async def check_peer():
    from app.core.config import settings
    from app.harness.services.harness_chat import harness_conninfo
    from app.harness.services.harness_preview import HarnessPreview
    from app.workspace.clients.device_dispatch import DeviceDispatch

    preview = HarnessPreview(harness_conninfo(settings))
    assert await DeviceDispatch(preview).request({"type": "projects", "user": 1}) == []
    event = SimpleNamespace(run_id=1, execution_id="test", attempt=1, run_generation=1)
    preview.publish(event, "跨进程测试")


async def check():
    import httpx
    import uvicorn
    from PIL import Image

    from app.assets.services.asset_validator import validate_local_file
    from app.assets.workers import asset_verification
    from app.harness.workers import harness_worker
    from app.main import app

    assert callable(harness_worker.main) and callable(asset_verification.main)
    config = uvicorn.Config(app, log_config=None)
    config.load()
    assert config.ws_protocol_class is not None
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://offline.invalid"
        ) as client:
            assert (await client.get("/api/models")).status_code == 401
        print(
            "OK: ASGI startup, unauthenticated request rejected, WebSocket, Worker imports"
        )
        preview = app.state.agent_service.events.preview
        peer = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "deploy.verify", "peer"
        )
        assert await peer.wait() == 0
        assert preview.read(1)["text"] == "跨进程测试"
        preview.clear(1)
        print("OK: device socket and preview across processes")
    with tempfile.TemporaryDirectory() as directory:
        png = Path(directory) / "probe.png"
        Image.new("RGB", (16, 16)).save(png)
        await validate_local_file(png, "image/png")
        wav = Path(directory) / "probe.wav"
        with wave.open(str(wav), "wb") as audio:
            audio.setparams((1, 2, 8000, 0, "NONE", ""))
            audio.writeframes(bytes(16000))
        await validate_local_file(wav, "audio/wav")
    print("OK: isolated PNG and WAV validation")


if __name__ == "__main__":
    prepare()
    asyncio.run(check_peer() if sys.argv[1:] == ["peer"] else check())
