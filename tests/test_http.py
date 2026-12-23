import asyncio
import contextlib
import threading
import time

import httpx2
import pytest
import uvicorn
from conftest import make_settings
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from workspace_actions_mcp.__main__ import main
from workspace_actions_mcp.http_app import create_http_app
from workspace_actions_mcp.server import create_server

TOKEN = "t" * 40
AUTH = {"Authorization": f"Bearer {TOKEN}"}


@contextlib.contextmanager
def running_server(**values):
    settings = make_settings(mcp_auth_token=TOKEN, **values)
    app = create_http_app(create_server(settings), settings)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_config=None))
    thread = threading.Thread(target=server.run)
    thread.start()
    try:
        deadline = time.monotonic() + 10
        while not server.started:
            assert thread.is_alive() and time.monotonic() < deadline, "server did not start"
            time.sleep(0.01)
        yield f"http://127.0.0.1:{server.servers[0].sockets[0].getsockname()[1]}/mcp"
    finally:
        server.should_exit = True
        thread.join()


@pytest.fixture
def url():
    with running_server(dry_run=True, mcp_allowed_hosts="mcp.example.com") as address:
        yield address


def post(url, method="tools/list", params=None, headers=None):
    message = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}
    accept = {"Accept": "application/json, text/event-stream"}
    return httpx2.post(url, json=message, headers={**accept, **(headers or {})})


def initialize(url, **headers):
    params = {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "old", "version": "1"},
    }
    return post(url, "initialize", params, {**AUTH, **headers})


def test_wrong_token_gets_401(url):
    values = [
        None,
        "",
        TOKEN,
        "Bearer",
        "Bearer wrong",
        f"Bearer {TOKEN}x",
        f"Bearer {TOKEN[:-1]}",
        f"Basic {TOKEN}",
        "Bearer é".encode(),
    ]
    for value in values:
        response = post(url, headers={} if value is None else {"Authorization": value})
        assert response.status_code == 401, value
        assert response.headers["www-authenticate"] == "Bearer"

    twice = [("Authorization", AUTH["Authorization"])] * 2
    assert httpx2.post(url, json={}, headers=twice).status_code == 401
    assert httpx2.get(url.replace("/mcp", "/other")).status_code == 401


def test_host_and_origin_checks(url):
    assert initialize(url).status_code == 200
    assert initialize(url, Host="evil.com").status_code == 421
    assert initialize(url, Host="mcp.example.com").status_code == 200
    assert initialize(url, Origin="http://evil.com").status_code == 403
    assert initialize(url, Origin="http://localhost:3000").status_code == 200


def test_same_tools_on_both_transports(url):
    async def list_tools(target):
        async with Client(target) as client:
            return [tool.model_dump() for tool in (await client.list_tools()).tools]

    async def run():
        async with httpx2.AsyncClient(headers=AUTH) as http:
            over_http = await list_tools(streamable_http_client(url, http_client=http))
        in_memory = await list_tools(create_server(make_settings()))
        assert over_http == in_memory
        assert len(over_http) == 2

    asyncio.run(run())


def test_old_client_can_call_both_tools(google, url):
    reply = {"title": "N", "tabs": [{"tabProperties": {"tabId": "t.0"}}]}
    google.responder = lambda call: (200, reply)
    calls = [
        ("send_email", {"to": ["a@example.com"], "subject": "s", "body": "b"}),
        ("append_to_google_doc", {"document": "doc1", "text": "t"}),
    ]
    assert initialize(url).json()["result"]["protocolVersion"] == "2025-06-18"
    headers = {**AUTH, "MCP-Protocol-Version": "2025-06-18"}
    for name, arguments in calls:
        response = post(url, "tools/call", {"name": name, "arguments": arguments}, headers)
        assert response.json()["result"]["structuredContent"]["status"] == "dry_run"


@pytest.mark.parametrize("token", [None, "", "short", "t" * 31, "é" * 40, "a b" * 20])
def test_http_needs_a_good_token_to_start(monkeypatch, capsys, restore_logging, token):
    monkeypatch.setattr(uvicorn, "run", lambda *a, **k: pytest.fail("server started"))
    if token is not None:
        monkeypatch.setenv("MCP_AUTH_TOKEN", token)
    assert main(["--transport", "http"]) == 2
    error = capsys.readouterr().err
    assert "MCP_AUTH_TOKEN: " in error
    assert not token or token not in error


@pytest.mark.parametrize("restricted", [True, False])
def test_http_startup(monkeypatch, capsys, restore_logging, restricted):
    started = {}
    monkeypatch.setattr(uvicorn, "run", lambda app, **options: started.update(options))
    monkeypatch.setenv("MCP_AUTH_TOKEN", TOKEN)
    if restricted:
        monkeypatch.setenv("ALLOWED_RECIPIENTS", "boss@example.com")
        monkeypatch.setenv("ALLOWED_DOC_IDS", "doc1")
    assert main(["--transport", "http"]) == 0
    assert started == {"host": "127.0.0.1", "port": 8765, "log_config": None}
    logs = capsys.readouterr().err
    assert logs.count("is empty") == (0 if restricted else 2)
    assert "boss" not in logs
    assert TOKEN not in logs


def test_health_needs_no_token_and_reveals_nothing(url):
    health = url.replace("/mcp", "/healthz")
    response = httpx2.get(health, headers={"Host": "healthcheck.railway.app"})
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
    assert httpx2.post(health).status_code == 401
    assert httpx2.get(health + "/x").status_code == 401
    assert post(url).status_code == 401


def test_http_listens_where_the_platform_says(monkeypatch, restore_logging, capsys):
    started = {}
    monkeypatch.setattr(uvicorn, "run", lambda app, **options: started.update(options))
    monkeypatch.setenv("MCP_AUTH_TOKEN", TOKEN)
    monkeypatch.setenv("MCP_HTTP_HOST", "0.0.0.0")
    monkeypatch.setenv("MCP_HTTP_PORT", "9000")
    monkeypatch.setenv("PORT", "8080")
    assert main(["--transport", "http"]) == 0
    assert started == {"host": "0.0.0.0", "port": 8080, "log_config": None}
    assert "bearer token is the only access control" in capsys.readouterr().err


def test_mcp_http_port_is_used_without_port(monkeypatch, restore_logging):
    started = {}
    monkeypatch.setattr(uvicorn, "run", lambda app, **options: started.update(options))
    monkeypatch.setenv("MCP_AUTH_TOKEN", TOKEN)
    monkeypatch.setenv("MCP_HTTP_PORT", "9000")
    assert main(["--transport", "http"]) == 0
    assert started["port"] == 9000
    assert started["host"] == "127.0.0.1"


@pytest.mark.parametrize("host", ["http://0.0.0.0", "0.0.0.0:80", "a b", "[::1]"])
def test_bad_bind_host_stops_startup(monkeypatch, capsys, restore_logging, host):
    monkeypatch.setattr(uvicorn, "run", lambda *a, **k: pytest.fail("server started"))
    monkeypatch.setenv("MCP_AUTH_TOKEN", TOKEN)
    monkeypatch.setenv("MCP_HTTP_HOST", host)
    assert main(["--transport", "http"]) == 2
    assert "MCP_HTTP_HOST: " in capsys.readouterr().err
