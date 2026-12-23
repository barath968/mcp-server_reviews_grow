"""Shared fixtures. No test uses the internet, real credentials or the project's .env file."""

import asyncio
import contextlib
import json
import logging
import os
import socket
import threading
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httplib2
import pytest
from googleapiclient.discovery import build
from mcp import Client

from workspace_actions_mcp import auth, config
from workspace_actions_mcp.config import Settings
from workspace_actions_mcp.server import create_server

LOOPBACK = {"127.0.0.1", "::1", "localhost"}


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    """Use temporary paths, ignore the user's settings, and block non-local connections."""
    for name in Settings.model_fields:
        monkeypatch.delenv(name.upper(), raising=False)
    monkeypatch.setattr(config, "ENV_FILE", None)
    monkeypatch.setenv("GOOGLE_TOKEN_PATH", str(tmp_path / "token.json"))
    monkeypatch.setenv("GOOGLE_CREDENTIALS_PATH", str(tmp_path / "credentials.json"))

    real_connect, real_getaddrinfo = socket.socket.connect, socket.getaddrinfo

    def connect(self, address):
        if isinstance(address, tuple) and address[0] not in LOOPBACK:
            raise AssertionError(f"Test tried to connect to {address}")
        return real_connect(self, address)

    def getaddrinfo(host, *args, **kwargs):
        if host not in LOOPBACK | {None}:
            raise AssertionError(f"Test tried to look up {host}")
        return real_getaddrinfo(host, *args, **kwargs)

    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)


@pytest.fixture
def restore_logging():
    """Undo configure_logging, which replaces the root logger's handlers."""
    root, package = logging.getLogger(), logging.getLogger("workspace_actions_mcp")
    handlers, levels = root.handlers[:], (root.level, package.level)
    yield
    root.handlers[:] = handlers
    root.setLevel(levels[0])
    package.setLevel(levels[1])


def write_token(path, *, expires_in=3600, **changes):
    expiry = datetime.now(timezone.utc) + timedelta(seconds=expires_in)
    info = {
        "token": "access-1",
        "refresh_token": "refresh-1",
        "client_id": "id",
        "client_secret": "secret",
        "scopes": list(auth.SCOPES),
        "expiry": expiry.strftime("%Y-%m-%dT%H:%M:%SZ"),
        **changes,
    }
    path.write_text(json.dumps(info), encoding="utf-8")


@pytest.fixture
def token_file(tmp_path):
    path = tmp_path / "token.json"
    write_token(path)
    return path


class FakeHttp:
    """Stands in for the network below the real Google client library."""

    def __init__(self):
        self.calls = []
        self.responder = lambda call: (200, {})

    def request(self, uri, method="GET", body=None, headers=None, **_):
        call = SimpleNamespace(uri=uri, method=method, body=json.loads(body) if body else None)
        self.calls.append(call)
        outcome = self.responder(call)
        if isinstance(outcome, Exception):
            raise outcome
        status, payload = outcome
        content = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        return httplib2.Response({"status": str(status)}), content

    def close(self):
        pass

    @property
    def writes(self):
        return [call for call in self.calls if call.method == "POST"]


@pytest.fixture
def google(monkeypatch, token_file):
    """A signed-in user and a fake Google."""
    http = FakeHttp()
    monkeypatch.setattr(
        auth,
        "build_service",
        lambda name, version, creds: build(name, version, http=http, cache_discovery=False),
    )
    return http


class LocalGoogle:
    """A real socket server that counts requests. It can hang up or never reply to a write."""

    def __init__(self):
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.url = f"http://127.0.0.1:{self.listener.getsockname()[1]}/"
        self.write_behaviour = "hang_up"
        self.read_reply = {}
        self.requests = []
        self._open = []
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        while True:
            try:
                connection, _ = self.listener.accept()
            except OSError:
                return
            self._open.append(connection)
            with contextlib.suppress(OSError):
                self._handle(connection)

    def _handle(self, connection):
        data = b""
        while b"\r\n\r\n" not in data:
            data += connection.recv(65536)
        head, _, body = data.partition(b"\r\n\r\n")
        for line in head.lower().split(b"\r\n"):
            if line.startswith(b"content-length:"):
                while len(body) < int(line.split(b":")[1]):
                    body += connection.recv(65536)
        method = head.split(b" ")[0].decode()
        self.requests.append(method)
        if method == "GET":
            payload = json.dumps(self.read_reply).encode()
            connection.sendall(
                b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nConnection: close\r\n"
                b"Content-Length: %d\r\n\r\n%s" % (len(payload), payload)
            )
        elif self.write_behaviour == "partial_reply":
            connection.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 500\r\n\r\n{")
        if method == "GET" or self.write_behaviour != "never_reply":
            connection.shutdown(socket.SHUT_RDWR)
            connection.close()

    def close(self):
        for connection in [self.listener, *self._open]:
            connection.close()


@pytest.fixture
def local_google(monkeypatch, token_file):
    """Send the project's real HTTP layer to a local server instead of Google."""
    server = LocalGoogle()
    real_build_service = auth.build_service

    def build_local(name, version, creds):
        service = real_build_service(name, version, creds)
        service._baseUrl = server.url
        return service

    monkeypatch.setattr(auth, "build_service", build_local)
    monkeypatch.setattr(auth, "TIMEOUT_SECONDS", 1)
    yield server
    server.close()


def make_settings(**values):
    return Settings(_env_file=None, **values)


def call_tool(name, arguments, **settings):
    """Call a tool through the in-memory MCP client."""

    async def run():
        async with Client(create_server(make_settings(**settings))) as client:
            return await client.call_tool(name, arguments)

    return asyncio.run(run())


def error_text(result):
    assert result.is_error, result
    return result.content[0].text


def google_error(reason=None, *, style="errors"):
    """An error body in either of the two formats that Google uses."""
    error = {"message": "SECRET detail"}
    if reason:
        error[style] = [{"reason": reason, "message": "SECRET detail"}]
    return {"error": error}


# Starts the real command line, but ignores the project's .env file.
SERVER_CODE = (
    "import sys; from workspace_actions_mcp import config; config.ENV_FILE = None; "
    "from workspace_actions_mcp.__main__ import main; sys.exit(main(sys.argv[1:]))"
)


def server_env(tmp_path, **extra):
    """Environment for a real server process."""
    return {
        **{k: v for k, v in os.environ.items() if k.lower() not in Settings.model_fields},
        "GOOGLE_TOKEN_PATH": str(tmp_path / "token.json"),
        "GOOGLE_CREDENTIALS_PATH": str(tmp_path / "credentials.json"),
        **extra,
    }
