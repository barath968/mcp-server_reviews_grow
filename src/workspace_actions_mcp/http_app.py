"""Streamable HTTP: the SDK's app behind a fixed bearer token."""

import hmac
from collections.abc import Callable

from mcp.server import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette
from starlette.types import ASGIApp, Receive, Scope, Send

from .config import Settings

# Passing transport_security replaces the SDK's own localhost defaults, so list them here.
LOCAL_HOSTS = ["127.0.0.1:*", "localhost:*", "[::1]:*"]
LOCAL_ORIGINS = ["http://127.0.0.1:*", "http://localhost:*", "http://[::1]:*"]
# For uptime checks on a hosted deployment. Answered before the token and Host checks, and says
# nothing about the configuration or the Google account.
HEALTH_PATH = "/healthz"


def create_http_app(server: MCPServer, settings: Settings, *, per_request: bool = False) -> ASGIApp:
    """Build the app. Raises ConfigError if MCP_AUTH_TOKEN is missing or too short.

    per_request=True is for serverless hosts such as Vercel; see PerRequestApp.
    """
    token = settings.http_auth_token()

    def build() -> Starlette:
        return server.streamable_http_app(
            stateless_http=True,
            json_response=True,
            transport_security=TransportSecuritySettings(
                allowed_hosts=[*LOCAL_HOSTS, *settings.mcp_allowed_hosts],
                allowed_origins=LOCAL_ORIGINS,
            ),
        )

    app: ASGIApp = PerRequestApp(build) if per_request else build()
    return BearerTokenMiddleware(app, token)


class PerRequestApp:
    """Give each request its own SDK app, started and stopped around that request.

    The SDK's session manager only works after the ASGI lifespan has started it, and a
    serverless runtime may never send lifespan events. Stateless mode keeps nothing between
    requests, so a fresh session manager per request changes no behaviour. Each SDK app holds
    its own session manager, so concurrent requests do not share one.
    """

    def __init__(self, build: Callable[[], Starlette]) -> None:
        self.build = build

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            await _accept_lifespan(receive, send)
            return
        if scope["type"] != "http":
            return
        app = self.build()
        async with app.router.lifespan_context(app):
            await app(scope, receive, send)


async def _accept_lifespan(receive: Receive, send: Send) -> None:
    """Nothing to start or stop: each request starts its own session manager."""
    while True:
        message = await receive()
        if message["type"] == "lifespan.startup":
            await send({"type": "lifespan.startup.complete"})
        elif message["type"] == "lifespan.shutdown":
            await send({"type": "lifespan.shutdown.complete"})
            return


class BearerTokenMiddleware:
    """Reject any request without the token before it reaches the MCP code.

    The SDK's AuthSettings is not used because it advertises an OAuth server, which does not
    exist here, and agents would try to log in to it.
    """

    def __init__(self, app: ASGIApp, token: str) -> None:
        self.app = app
        self.expected = b"Bearer " + token.encode()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":  # Starts the SDK's session manager.
            await self.app(scope, receive, send)
            return
        if scope["type"] != "http":
            return
        if scope["path"] == HEALTH_PATH and scope["method"] == "GET":
            await _send_json(send, 200, b'{"status": "ok"}')
            return
        values = [value for name, value in scope["headers"] if name == b"authorization"]
        # Compare bytes: compare_digest raises an error for non-ASCII strings.
        if len(values) != 1 or not hmac.compare_digest(values[0], self.expected):
            await _send_json(
                send,
                401,
                b'{"error": "Missing or wrong bearer token"}',
                [(b"www-authenticate", b"Bearer")],
            )
            return
        await self.app(scope, receive, send)


async def _send_json(
    send: Send, status: int, body: bytes, extra_headers: list[tuple[bytes, bytes]] | None = None
) -> None:
    headers = [
        (b"content-type", b"application/json"),
        (b"content-length", str(len(body)).encode()),
        *(extra_headers or []),
    ]
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": body})
