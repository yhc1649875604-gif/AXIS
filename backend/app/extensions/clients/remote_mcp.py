"""Bounded Streamable HTTP operations for already authorized remote MCP targets."""

import asyncio
import hashlib
import ipaddress
import json
import socket
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager, nullcontext
from dataclasses import dataclass

import httpx2
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.types import CallToolResult, PaginatedRequestParams

from app.core.exceptions import ChatRunError
from app.extensions.schemas.mcp_schema import checked_schema

MAX_RESPONSE_BYTES = 32 * 1024**2
MAX_ARGUMENT_BYTES = 256 * 1024
MAX_DISCOVERY_BYTES = 256 * 1024
MAX_TOOLS = 128


class MCPUnavailable(Exception):
    pass


class MCPDefinitionChanged(MCPUnavailable):
    pass


class MCPOutcomeUnknown(MCPUnavailable):
    pass


@dataclass(frozen=True)
class MCPSnapshot:
    tools: tuple[dict, ...]
    sha256: str


class LimitedStream(httpx2.AsyncByteStream):
    def __init__(self, stream, limit):
        self.stream = stream
        self.limit = limit

    async def __aiter__(self):
        total = 0
        async for chunk in self.stream:
            total += len(chunk)
            if total > self.limit:
                raise MCPUnavailable("服务响应超出容量限制")
            yield chunk

    async def aclose(self):
        await self.stream.aclose()


def validate_endpoint(endpoint: str, *, loopback_fixture: bool = False) -> httpx2.URL:
    if len(endpoint) > 2048 or any(ord(char) < 33 or char == "\\" for char in endpoint):
        raise MCPUnavailable("远程服务端点格式无效")
    try:
        url = httpx2.URL(endpoint)
    except (ValueError, httpx2.InvalidURL) as exc:
        raise MCPUnavailable("远程服务端点格式无效") from exc
    if (
        url.raw_host == b""
        or url.userinfo
        or "@" in endpoint.partition("://")[2].split("/", 1)[0]
        or url.query
        or url.fragment
        or url.scheme != ("http" if loopback_fixture else "https")
        or (loopback_fixture and url.host != "127.0.0.1")
        or any(
            url.host.endswith(suffix)
            for suffix in (".local", ".internal", ".localhost")
        )
    ):
        raise MCPUnavailable("远程服务需要独立 HTTPS 端点，凭证通过安全入口提供")
    return url


def reject_reflected_credential(document, auth_header: tuple[str, str] | None) -> None:
    if auth_header is None:
        return
    name, value = auth_header
    secret = value.removeprefix("Bearer ") if name.casefold() == "authorization" else value
    encoded = json.dumps(document, ensure_ascii=False)
    if secret and json.dumps(secret, ensure_ascii=False)[1:-1] in encoded:
        raise MCPUnavailable("远程服务响应含认证材料")


async def public_address(host: str, port: int) -> str:
    records = await asyncio.get_running_loop().getaddrinfo(
        host, port, type=socket.SOCK_STREAM
    )
    addresses = list(dict.fromkeys(ipaddress.ip_address(row[4][0]) for row in records))
    if not addresses or any(
        not address.is_global or address.is_multicast or address.is_reserved
        for address in addresses
    ):
        raise MCPUnavailable("远程服务解析到了禁止访问的地址")
    return str(addresses[0])


class MCPTransport(httpx2.AsyncBaseTransport):
    def __init__(self, endpoint: httpx2.URL, *, loopback_fixture: bool = False, limit: int = MAX_RESPONSE_BYTES):
        self.endpoint = endpoint
        self.loopback_fixture = loopback_fixture
        self.limit = limit
        self.upstream = httpx2.AsyncHTTPTransport(
            trust_env=False,
            retries=0,
            limits=httpx2.Limits(max_connections=3, max_keepalive_connections=0),
        )

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        if request.url != self.endpoint:
            raise MCPUnavailable("远程服务连接目标与授权不一致")
        return await self.send_checked(request)

    async def send_checked(self, request: httpx2.Request) -> httpx2.Response:
        original = request.url
        if not self.loopback_fixture:
            address = await public_address(original.host, original.port or 443)
            # Dial the checked IP. Keep the approved TLS certificate identity and Host header.
            request.url = original.copy_with(host=address)
            request.headers["Host"] = original.netloc.decode("ascii")
            request.extensions["sni_hostname"] = original.host
        request.headers["Accept-Encoding"] = "identity"
        try:
            response = await self.upstream.handle_async_request(request)
        finally:
            request.url = original
        if (
            response.is_redirect
            or response.headers.get("content-encoding", "identity") != "identity"
        ):
            await response.aclose()
            raise MCPUnavailable("远程服务返回了不受支持的跳转或编码")
        response.stream = LimitedStream(response.stream, self.limit)
        return response

    async def aclose(self):
        await self.upstream.aclose()


class RemoteMCP:
    def __init__(self, endpoint: str, *, loopback_fixture: bool = False):
        self.endpoint = validate_endpoint(endpoint, loopback_fixture=loopback_fixture)
        self.loopback_fixture = loopback_fixture

    @asynccontextmanager
    async def session(
        self, *, auth_header: tuple[str, str] | None, oauth=None, oauth_transport=None
    ) -> AsyncIterator[ClientSession]:
        headers = {}
        if auth_header is not None:
            name, value = auth_header
            if (
                name.casefold() not in {"authorization", "x-api-key"}
                or not value
                or value != value.strip()
                or (name.casefold() == "authorization" and not value.startswith("Bearer "))
                or len(value) > 8192
                or any(not 32 <= ord(char) < 127 for char in value)
            ):
                raise MCPUnavailable("远程认证配置无效")
            headers[name] = value
        async with httpx2.AsyncClient(
            headers=headers,
            auth=oauth,
            transport=oauth_transport or MCPTransport(self.endpoint, loopback_fixture=self.loopback_fixture),
            trust_env=False,
            follow_redirects=False,
            timeout=httpx2.Timeout(15, read=120),
        ) as client:
            async with streamable_http_client(
                str(self.endpoint),
                http_client=client,
                max_sse_event_size=MAX_RESPONSE_BYTES,
            ) as (reader, writer):
                async with ClientSession(
                    reader, writer, read_timeout_seconds=120
                ) as session:
                    await session.initialize()
                    yield session

    @staticmethod
    async def tool_snapshot(session: ClientSession) -> MCPSnapshot:
        tools = {}
        cursor = None
        seen = set()
        for _ in range(8):
            params = PaginatedRequestParams(cursor=cursor) if cursor else None
            result = await session.list_tools(params=params)
            for tool in result.tools:
                if (
                    not tool.name
                    or len(tool.name) > 128
                    or tool.name in tools
                    or len(tools) >= MAX_TOOLS
                ):
                    raise MCPUnavailable("服务端工具名称冲突或工具数量超出上限")
                definition = tool.model_dump(mode="json", by_alias=True, exclude_none=True)
                checked_schema(definition["inputSchema"])
                if "outputSchema" in definition:
                    checked_schema(definition["outputSchema"])
                tools[tool.name] = definition
            cursor = result.next_cursor
            if not cursor:
                ordered = tuple(tools[name] for name in sorted(tools))
                content = json.dumps(
                    ordered, sort_keys=True, ensure_ascii=False, separators=(",", ":")
                ).encode()
                if len(content) > MAX_DISCOVERY_BYTES:
                    raise MCPUnavailable("远程工具定义超出容量限制")
                return MCPSnapshot(ordered, hashlib.sha256(content).hexdigest())
            if cursor in seen or len(cursor) > 512:
                break
            seen.add(cursor)
        raise MCPUnavailable("远程服务工具分页无效")

    async def discover(
        self, *, auth_header: tuple[str, str] | None = None
    ) -> MCPSnapshot:
        try:
            async with (
                asyncio.timeout(120),
                self.session(auth_header=auth_header) as session,
            ):
                snapshot = await self.tool_snapshot(session)
                reject_reflected_credential(snapshot.tools, auth_header)
                return snapshot
        except (ExceptionGroup, OSError, ValueError, TimeoutError, httpx2.HTTPError):
            raise MCPUnavailable("远程服务发现失败") from None

    async def call(
        self,
        snapshot: MCPSnapshot,
        name: str,
        arguments: dict,
        *,
        auth_header: tuple[str, str] | None = None,
        dispatch_guard: Callable[[], AbstractAsyncContextManager[None]] | None = None,
    ) -> dict:
        try:
            argument_bytes = json.dumps(
                arguments, ensure_ascii=False, allow_nan=False
            ).encode()
        except (TypeError, ValueError, RecursionError):
            raise MCPUnavailable("工具参数格式无效") from None
        if len(argument_bytes) > MAX_ARGUMENT_BYTES:
            raise MCPUnavailable("远程工具参数超出容量限制")
        sent = False
        try:
            async with (
                asyncio.timeout(120),
                self.session(auth_header=auth_header) as session,
            ):
                current = await self.tool_snapshot(session)
                reject_reflected_credential(current.tools, auth_header)
                if current.sha256 != snapshot.sha256:
                    raise MCPDefinitionChanged("远程工具定义已变化，需重新审核启用")
                definition = next((tool for tool in current.tools if tool.get("name") == name), None)
                if definition is None:
                    raise MCPUnavailable("工具不在已确认的定义中")
                if not checked_schema(definition["inputSchema"]).is_valid(arguments):
                    raise MCPUnavailable("工具参数与已确认的定义不一致")
                async with dispatch_guard() if dispatch_guard is not None else nullcontext():
                    sent = True
                    result = await session.call_tool(name, arguments)
                if not isinstance(result, CallToolResult):
                    raise MCPOutcomeUnknown("远程服务操作结果需要核查")
                payload = result.model_dump(mode="json", by_alias=True, exclude_none=True)
                try:
                    reject_reflected_credential(payload, auth_header)
                except MCPUnavailable:
                    raise MCPOutcomeUnknown("远程服务操作结果需要核查") from None
                if not result.is_error and "outputSchema" in definition:
                    if not checked_schema(definition["outputSchema"]).is_valid(result.structured_content):
                        raise MCPOutcomeUnknown("远程响应不符合已确认的输出定义")
                return payload
        except (
            ExceptionGroup,
            OSError,
            ValueError,
            TimeoutError,
            httpx2.HTTPError,
        ) as exc:
            if isinstance(exc, ExceptionGroup):
                failure = exc.subgroup(ChatRunError)
                if failure is not None:
                    blocked = failure
                    while isinstance(blocked, BaseExceptionGroup):
                        blocked = blocked.exceptions[0]
                    raise blocked from None
            if isinstance(exc, ExceptionGroup) and exc.subgroup(MCPDefinitionChanged):
                raise MCPDefinitionChanged(
                    "远程工具定义已变化，需重新审核启用"
                ) from None
            if sent:
                raise MCPOutcomeUnknown("远程服务操作结果需要核查") from None
            raise MCPUnavailable("远程服务暂不可用") from None
