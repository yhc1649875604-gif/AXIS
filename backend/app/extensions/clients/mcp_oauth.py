"""Constrain all outbound targets used by the official MCP OAuth provider."""

import logging
from urllib.parse import parse_qs

import httpx2
from mcp.client.auth import OAuthClientProvider
from mcp.shared.auth import OAuthClientMetadata

from app.extensions.clients.remote_mcp import MCPTransport, MCPUnavailable, RemoteMCP, public_address, reject_reflected_credential, validate_endpoint

OAUTH_RESPONSE_BYTES = 240_000
# The SDK exception logger can include OAuth response bodies or callback state.
logging.getLogger("mcp.client.auth.oauth2").addFilter(lambda _record: False)


def same_origin(left, right):
    return (left.scheme, left.host, left.port or 443) == (right.scheme, right.host, right.port or 443)


class OAuthStorage:
    def __init__(self):
        self.tokens = None
        self.client = None

    async def get_tokens(self):
        return self.tokens

    async def set_tokens(self, tokens):
        self.tokens = tokens

    async def get_client_info(self):
        return self.client

    async def set_client_info(self, client_info):
        self.client = client_info


class OAuthTransport(MCPTransport):
    def __init__(self, endpoint, issuer, provider, scopes):
        super().__init__(endpoint, limit=OAUTH_RESPONSE_BYTES)
        self.issuer = issuer
        self.provider = provider
        self.scopes = scopes

    async def handle_async_request(self, request):
        url = validate_endpoint(str(request.url))
        if url == self.endpoint and (
            request.method != "POST" or request.headers.get("Content-Type", "").split(";")[0] == "application/json"
        ):
            if request.method not in {"POST", "GET", "DELETE"}:
                raise MCPUnavailable("OAuth 发现的方法超出授权范围")
        elif request.method == "GET":
            resource_prefix = "/.well-known/oauth-protected-resource"
            if url.path.startswith(resource_prefix) and same_origin(url, self.endpoint):
                if url.path not in {resource_prefix, resource_prefix + self.endpoint.path}:
                    raise MCPUnavailable("OAuth 资源元数据目标无效")
            elif not self.issuer_metadata(url):
                raise MCPUnavailable("OAuth 发行方元数据目标无效")
            if request.headers.get("Authorization"):
                raise MCPUnavailable("OAuth 元数据不接受认证材料")
        elif request.method == "POST":
            metadata = self.provider.context.oauth_metadata
            if metadata is None or not same_origin(url, self.issuer):
                raise MCPUnavailable("OAuth 发行方未经核验")
            protected = self.provider.context.protected_resource_metadata
            if (
                protected is None or not protected.authorization_servers
                or validate_endpoint(str(protected.authorization_servers[0])) != self.issuer
                or validate_endpoint(str(metadata.issuer)) != self.issuer
            ):
                raise MCPUnavailable("OAuth 发行方与确认结果不一致")
            if str(url) == str(metadata.registration_endpoint):
                scope = self.provider.context.client_metadata.scope or ""
                if not set(scope.split()) <= self.scopes:
                    raise MCPUnavailable("OAuth 要求的权限超出用户确认范围")
            elif str(url) == str(metadata.token_endpoint):
                fields = parse_qs((await request.aread()).decode("ascii"), max_num_fields=20)
                if fields.get("grant_type") != ["authorization_code"] or not fields.get("code_verifier"):
                    raise MCPUnavailable("OAuth 仅受理带 PKCE 的授权码交换")
            else:
                raise MCPUnavailable("OAuth 请求超出指定端点")
        else:
            raise MCPUnavailable("OAuth 请求目标超出授权范围")
        return await self.send_checked(request)

    def issuer_metadata(self, url):
        if not same_origin(url, self.issuer):
            return False
        suffix = self.issuer.path.rstrip("/")
        return url.path in {
            "/.well-known/oauth-authorization-server" + suffix,
            "/.well-known/openid-configuration" + suffix,
            suffix + "/.well-known/openid-configuration",
        }


async def authorize_discovery(remote, issuer, scopes, redirect_uri, present, receive):
    issuer = validate_endpoint(issuer)
    storage = OAuthStorage()
    await public_address(issuer.host, issuer.port or 443)
    allowed = frozenset(scopes)

    async def display(link):
        parsed = httpx2.URL(link)
        endpoint = validate_endpoint(str(parsed.copy_with(query=None)))
        metadata = provider.context.oauth_metadata
        if (
            metadata is None
            or not same_origin(endpoint, issuer)
            or str(endpoint) != str(metadata.authorization_endpoint)
            or parsed.fragment
            or not set(parsed.params.get("scope", "").split()) <= allowed
        ):
            raise MCPUnavailable("OAuth 授权页面目标或权限超出用户确认范围")
        methods = metadata.code_challenge_methods_supported
        if not methods or "S256" not in methods:
            raise MCPUnavailable("授权服务未声明支持 PKCE S256")
        for target in (metadata.token_endpoint, metadata.registration_endpoint):
            if target is None or not same_origin(validate_endpoint(str(target)), issuer):
                raise MCPUnavailable("OAuth 注册或令牌端点不属于确认的发行方")
        await public_address(endpoint.host, endpoint.port or 443)
        await present(link)

    async def validate_resource(server, resource):
        # Require an explicitly matched resource and issuer. No legacy guessing.
        if not resource or validate_endpoint(resource) != validate_endpoint(server):
            raise MCPUnavailable("OAuth 资源或授权发行方与用户确认目标不一致")

    provider = OAuthClientProvider(
        str(remote.endpoint), OAuthClientMetadata(
            client_name="AXIS", redirect_uris=[redirect_uri], application_type="web",
            token_endpoint_auth_method="none", grant_types=["authorization_code"],
        ), storage, redirect_handler=display, callback_handler=receive, validate_resource_url=validate_resource,
    )
    transport = OAuthTransport(remote.endpoint, issuer, provider, allowed)
    async with remote.session(auth_header=None, oauth=provider, oauth_transport=transport) as session:
        snapshot = await RemoteMCP.tool_snapshot(session)
    tokens = storage.tokens
    if (
        not tokens or not tokens.expires_in or not 0 < tokens.expires_in <= 86400 * 30
        or not 0 < len(tokens.access_token) <= 8170
        or not all(33 <= ord(char) < 127 for char in tokens.access_token)
        or not set((tokens.scope or provider.context.client_metadata.scope or "").split()) <= allowed
    ):
        raise MCPUnavailable("OAuth 未获得符合当前授权范围的有效令牌")
    for secret in (tokens.access_token, tokens.refresh_token, storage.client.client_secret if storage.client else None):
        if secret:
            reject_reflected_credential(snapshot.tools, ("x-api-key", secret))
    return snapshot, tokens
