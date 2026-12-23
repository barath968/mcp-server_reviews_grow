"""Streamable HTTP: the SDK's app behind a fixed bearer token."""

import hmac

from mcp.server import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from starlette.types import ASGIApp, Receive, Scope, Send

from .config import Settings

# Passing transport_security replaces the SDK's own localhost defaults, so list them here.
LOCAL_HOSTS = ["127.0.0.1:*", "localhost:*", "[::1]:*"]
LOCAL_ORIGINS = ["http://127.0.0.1:*", "http://localhost:*", "http://[::1]:*"]
# For hosting platforms' health checks. Answered before the token and Host checks, and says
# nothing about the configuration or the Google account.
HEALTH_PATH = "/healthz"


def create_http_app(server: MCPServer, settings: Settings) -> ASGIApp:
    """Build the app. Raises ConfigError if MCP_AUTH_TOKEN is missing or too short."""
    token = settings.http_auth_token()
    app = server.streamable_http_app(
        stateless_http=True,
        json_response=True,
        transport_security=TransportSecuritySettings(
            allowed_hosts=[*LOCAL_HOSTS, *settings.mcp_allowed_hosts],
            allowed_origins=LOCAL_ORIGINS,
        ),
    )
    return BearerTokenMiddleware(app, token)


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
