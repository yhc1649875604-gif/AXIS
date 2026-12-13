from contextlib import asynccontextmanager
import logging
from asyncio import to_thread

from fastapi import FastAPI
from starlette.responses import JSONResponse

from app.auth.routers.auth import router as auth_router
from app.conversation.routers.conversation_controller import router as conversation_router
from app.auth.routers.users import router as users_router
from app.harness.routers.agent_chat_controller import (
    chat_run_error,
)
from app.harness.routers.agent_chat_controller import (
    router as agent_chat_router,
)
from app.assets.routers.asset_controller import (
    router as asset_router,
)
from app.rag.routers.knowledge_base_controller import router as knowledge_base_router
from app.conversation.routers.message_controller import (
    router as message_router,
)
from app.llm.routers.models import router as models_router
from app.harness.routers.subagent_controller import router as subagent_router
from app.rag.routers.rag_capability_controller import router as rag_capability_router
from app.rag.routers.rag_document_controller import router as rag_document_router
from app.rag.routers.rag_search_controller import router as rag_search_router
from app.assets.clients.asset_oss_reader import OssAssetReader, rag_source_reader
from app.assets.clients.oss_client import create_oss_client
from app.core.config import BASE_DIR, settings
from app.core.exception_handlers import (
    handle_authentication_failed,
    handle_model_provider_error,
    handle_not_found,
    handle_user_conflict,
)
from app.core.exceptions import (
    AuthenticationFailedError,
    ChatRunError,
    ConversationNotFoundError,
    ModelProviderError,
    UserConflictError,
)
from app.db.session import Async_session, async_engine
from app.extensions.routers.remote_mcp import router as remote_mcp_router
from app.extensions.routers.python_tools import router as python_tools_router
from app.extensions.routers.text_skills import router as text_skills_router
from app.extensions.services.text_skills import TextSkills
from app.workspace.routers.device_bridge import router as device_bridge_router
from app.workspace.services.device_bridge import DeviceBridge
from app.llm.services.model_factory import build_model_registry
from app.rag.runtime.deployment import development_target
from app.rag.runtime.identity import RagUnavailable
from app.rag.services.retrieval_binding import build_search_binding
from app.rag.runtime.environment import open_rag_runtime
from app.assets.services.asset_verification_service import AssetVerificationService
from app.harness.services.harness_chat import HarnessChat, harness_conninfo


def omit_oauth_callback(record):
    return not (
        isinstance(record.args, tuple) and len(record.args) >= 3
        and str(record.args[2]).split("?", 1)[0] == "/api/extensions/mcp/oauth/callback"
    )


@asynccontextmanager
async def lifespan(app: FastAPI):
    config = settings.rag
    if config.mode == "development" and not development_target(settings):
        config = config.model_copy(update={"mode": "disabled"})
    async with open_rag_runtime(config, BASE_DIR) as rag_runtime:
        app.state.rag = rag_runtime
        try:
            app.state.rag_search = await build_search_binding(
                Async_session, settings, rag_runtime, BASE_DIR
            )
        except (RagUnavailable, ValueError, OSError, ImportError):
            app.state.rag_search = None
        async with open_agent_runtime(app):
            yield


@asynccontextmanager
async def open_agent_runtime(app: FastAPI):
    if settings.harness_enabled:
        harness_conninfo(settings)
    elif settings.db_name == "harness_p1_dev":
        raise RuntimeError("隔离开发库只允许 Harness 入口，禁止旧执行器进入")
    app.state.device_bridge = (
        DeviceBridge(Async_session) if settings.harness_enabled and settings.device_bridge_enabled else None
    )
    app.state.remote_mcp = None
    app.state.mcp_oauth = None
    if settings.harness_enabled and settings.remote_mcp_key is not None:
        from app.extensions.services.credentials import configured_mcp_cipher
        from app.extensions.services.remote_mcp import RemoteMCPAdmission

        app.state.remote_mcp = RemoteMCPAdmission(
            Async_session, configured_mcp_cipher(settings.remote_mcp_key),
        )
        if settings.mcp_oauth_callback_url:
            from app.extensions.services.mcp_oauth import MCPOAuthGrants

            app.state.mcp_oauth = MCPOAuthGrants(app.state.remote_mcp, settings.mcp_oauth_callback_url)
            access_logger = logging.getLogger("uvicorn.access")
            if omit_oauth_callback not in access_logger.filters:
                access_logger.addFilter(omit_oauth_callback)
    app.state.text_skills = None
    if settings.harness_enabled and settings.text_skills_enabled:
        app.state.text_skills = TextSkills(Async_session, settings.skill_storage_root)
        await app.state.text_skills.check_catalog()
    registry = build_model_registry()
    app.state.model_registry = registry
    daily_rag = development_target(settings)
    oss_client = create_oss_client()
    app.state.oss_client = oss_client
    app.state.artifact_delivery_enabled = settings.harness_enabled and settings.artifact_delivery_enabled
    app.state.verified_assets = AssetVerificationService(
        session_factory=Async_session,
        lock_engine=async_engine,
        reader=OssAssetReader(settings.oss_bucket),
    )
    if daily_rag:
        app.state.rag_verified_assets = AssetVerificationService(
            session_factory=Async_session,
            lock_engine=async_engine,
            reader=rag_source_reader(),
        )
    app.state.python_tools = None
    sandbox = None
    try:
        if settings.harness_enabled and settings.sandbox is not None:
            from app.extensions.services.python_tools import PythonTools
            from app.sandbox.services.configured import open_managed_sandbox
            from app.sandbox.services.downloads import configured_wheels

            sandbox = await to_thread(open_managed_sandbox, settings.sandbox)
            app.state.python_tools = PythonTools(Async_session, sandbox, await to_thread(configured_wheels, sandbox, settings.sandbox))
            if app.state.text_skills is not None:
                app.state.text_skills.sandbox = sandbox
        app.state.terminal_workspace = None
        app.state.user_artifact_publication = None
        if settings.harness_enabled and settings.workspace is not None:
            from app.workspace.clients.remote_files import RemoteWorkspaceFiles
            from app.workspace.services.workspace import WorkspaceService

            profile = settings.workspace
            files = RemoteWorkspaceFiles(profile.ssh_host, profile.storage_root, profile.files_image)
            workspace = WorkspaceService(Async_session, files)
            if sandbox is not None and settings.sandbox.run_commands_enabled:
                from app.sandbox.services.run_environment import RunEnvironment

                workspace.sandbox = RunEnvironment(sandbox, files)
            app.state.terminal_workspace = workspace
            if settings.internal_artifact_capacity_bytes is not None and settings.sandbox is not None:
                from app.assets.services.artifact_publication import ArtifactPublication

                app.state.user_artifact_publication = ArtifactPublication(
                    Async_session, async_engine, workspace, OssAssetReader(settings.oss_bucket),
                    platform_bytes=settings.internal_artifact_capacity_bytes,
                    host_disk_reserve_bytes=settings.sandbox.host_disk_reserve_bytes,
                )
        app.state.agent_service = (
            HarnessChat(Async_session, registry, app.state.verified_assets, settings)
            if settings.harness_enabled else None
        )
        if app.state.device_bridge is not None:
            await app.state.device_bridge.listen(app.state.agent_service.events.preview)
        yield
    finally:
        if app.state.device_bridge is not None:
            await app.state.device_bridge.close()
        if app.state.mcp_oauth is not None:
            await app.state.mcp_oauth.close()
        if sandbox is not None:
            await to_thread(sandbox.engine.client.close)
        await oss_client.close()


# 创建FastAPI应用实例
app = FastAPI(lifespan=lifespan)


class LocalDevelopmentOnly:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if settings.rag.mode == "development" and scope["type"] == "http":
            local = {"127.0.0.1", "::1"}
            server = (scope.get("server") or (None,))[0]
            client = (scope.get("client") or (None,))[0]
            if server not in local or client not in local:
                response = JSONResponse({"detail": "日常开发 RAG 仅允许本机连接"}, 403)
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)


app.add_middleware(LocalDevelopmentOnly)
# 会话路由
app.include_router(conversation_router)
app.include_router(text_skills_router)
app.include_router(remote_mcp_router)
app.include_router(python_tools_router)
app.include_router(device_bridge_router)
# 用户认证路由
app.include_router(auth_router)
# 用户路由
app.include_router(users_router)
# 模型路由
app.include_router(models_router)
# 注册新版 Agent 聊天接口，暂时与旧版聊天接口并存
app.include_router(agent_chat_router)
app.include_router(subagent_router)
# oss资产路由
app.include_router(asset_router)
app.include_router(knowledge_base_router)
app.include_router(rag_capability_router)
app.include_router(rag_document_router)
app.include_router(rag_search_router)
# 会话历史消息分页接口
app.include_router(message_router)
# 会话错误处理
app.add_exception_handler(
    ConversationNotFoundError,
    handle_not_found,
)
# 模型提供者错误处理
app.add_exception_handler(
    ModelProviderError,
    handle_model_provider_error,
)

app.add_exception_handler(
    UserConflictError,
    handle_user_conflict,
)

app.add_exception_handler(
    AuthenticationFailedError,
    handle_authentication_failed,
)

app.add_exception_handler(ChatRunError, chat_run_error)
