"""The Vercel app: serverless.create_app() and the per-request SDK app."""

import asyncio
import json
from datetime import datetime, timedelta, timezone

import httpx2
import pytest

from workspace_actions_mcp import auth, serverless
from workspace_actions_mcp.config import ConfigError

TOKEN = "t" * 40
AUTH = {"Authorization": f"Bearer {TOKEN}"}
HOST = "my-mcp.vercel.app"
SECRET = "refresh-SECRET-value"
GOOGLE_TOKEN = json.dumps(
    {
        "token": "access-x",
        "refresh_token": SECRET,
        "client_id": "id",
        "client_secret": "client-SECRET",
        "scopes": list(auth.SCOPES),
        "expiry": (datetime.now(timezone.utc) + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
)
INIT = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "t", "version": "1"},
    },
}


@pytest.fixture
def vercel_env(monkeypatch, restore_logging, tmp_path):
    monkeypatch.setenv("MCP_AUTH_TOKEN", TOKEN)
    monkeypatch.setenv("GOOGLE_TOKEN_JSON", GOOGLE_TOKEN)
    monkeypatch.setenv("DRY_RUN", "true")
    monkeypatch.setenv("VERCEL_PROJECT_PRODUCTION_URL", HOST)
    # create_app() writes defaults into os.environ. Recording these two variables makes
    # monkeypatch remove those writes after the test.
    monkeypatch.delenv("GOOGLE_TOKEN_PATH")
    monkeypatch.setenv("MCP_ALLOWED_HOSTS", "placeholder.example")
    monkeypatch.delenv("MCP_ALLOWED_HOSTS")
    monkeypatch.setattr(serverless, "DEFAULT_TOKEN_PATH", tmp_path / "tmp" / "token.json")
    return tmp_path / "tmp" / "token.json"


def request(app, message, *, host=HOST, headers=AUTH, path="/mcp"):
    """Send one request with no ASGI lifespan events, as a serverless runtime may do."""

    async def run():
        transport = httpx2.ASGITransport(app=app)
        async with httpx2.AsyncClient(transport=transport, base_url=f"https://{host}") as client:
            accept = {"Accept": "application/json, text/event-stream"}
            if message is None:
                return await client.get(path, headers={**accept, **headers})
            return await client.post(path, json=message, headers={**accept, **headers})

    return asyncio.run(run())


def test_works_without_lifespan_events(vercel_env):
    app = serverless.create_app()
    response = request(app, INIT)
    assert response.status_code == 200
    assert response.json()["result"]["protocolVersion"] == "2025-06-18"
    # A second request gets a fresh session manager, not one that was already used.
    assert request(app, {**INIT, "id": 2}).status_code == 200


def test_concurrent_requests(vercel_env):
    app = serverless.create_app()

    async def run():
        transport = httpx2.ASGITransport(app=app)
        accept = {"Accept": "application/json, text/event-stream", **AUTH}
        async with httpx2.AsyncClient(transport=transport, base_url=f"https://{HOST}") as client:
            calls = [client.post("/mcp", json={**INIT, "id": n}, headers=accept) for n in range(5)]
            return await asyncio.gather(*calls)

    assert [r.status_code for r in asyncio.run(run())] == [200] * 5


def test_tool_call_in_dry_run(vercel_env, google):
    app = serverless.create_app()
    call = {
        "jsonrpc": "2.0",
        "id": 3,
        "method": "tools/call",
        "params": {
            "name": "send_email",
            "arguments": {"to": ["a@example.com"], "subject": "s", "body": "b"},
        },
    }
    headers = {**AUTH, "MCP-Protocol-Version": "2025-06-18"}
    response = request(app, call, headers=headers)
    assert response.json()["result"]["structuredContent"]["status"] == "dry_run"
    assert google.writes == []


def test_token_and_host_checks(vercel_env):
    app = serverless.create_app()
    assert request(app, INIT, headers={}).status_code == 401
    assert request(app, INIT, host="evil.example").status_code == 421
    # Preview deployments have other hostnames, and are refused unless listed.
    assert request(app, INIT, host="my-mcp-git-main-team.vercel.app").status_code == 421
    health = request(app, None, headers={}, path="/healthz")
    assert health.status_code == 200 and health.json() == {"status": "ok"}


def test_explicit_allowed_hosts_win(vercel_env, monkeypatch):
    monkeypatch.setenv("MCP_ALLOWED_HOSTS", "mcp.example.com")
    app = serverless.create_app()
    assert request(app, INIT, host="mcp.example.com").status_code == 200
    assert request(app, INIT).status_code == 421


def test_writes_the_token_to_the_temp_folder(vercel_env, capsys):
    serverless.create_app()
    assert auth._load_token(vercel_env).refresh_token == SECRET
    logs = capsys.readouterr().err
    assert SECRET not in logs and "client-SECRET" not in logs and TOKEN not in logs


def test_needs_the_google_token(vercel_env, monkeypatch):
    monkeypatch.delenv("GOOGLE_TOKEN_JSON")
    with pytest.raises(ConfigError, match="GOOGLE_TOKEN_JSON: required"):
        serverless.create_app()


def test_needs_the_auth_token(vercel_env, monkeypatch):
    monkeypatch.delenv("MCP_AUTH_TOKEN")
    with pytest.raises(ConfigError, match="MCP_AUTH_TOKEN"):
        serverless.create_app()
