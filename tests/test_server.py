import asyncio
import json
import logging
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone

import pytest
from conftest import SERVER_CODE, call_tool, error_text, make_settings, server_env, write_token
from google.auth.exceptions import RefreshError, TransportError
from google.oauth2.credentials import Credentials
from mcp import Client

from workspace_actions_mcp import auth, config
from workspace_actions_mcp.__main__ import configure_logging, main
from workspace_actions_mcp.config import ConfigError, load_settings
from workspace_actions_mcp.server import create_server

pytestmark = pytest.mark.usefixtures("restore_logging")

CALLS = [
    ("send_email", {"to": ["a@example.com"], "subject": "s", "body": "b"}),
    ("append_to_google_doc", {"document": "doc1", "text": "t"}),
]


# --- Tool definitions ---------------------------------------------------------------------------


def test_exactly_two_tools_with_simple_schemas():
    async def list_tools():
        async with Client(create_server(make_settings())) as client:
            return (await client.list_tools()).tools

    tools = {tool.name: tool for tool in asyncio.run(list_tools())}
    assert set(tools) == {"send_email", "append_to_google_doc"}
    for tool in tools.values():
        assert "immediately" in tool.description
        assert "DELIVERY_UNCERTAIN" in tool.description
        schema = json.dumps(tool.input_schema)
        assert "anyOf" not in schema
        assert "null" not in schema
        assert all(field["description"] for field in tool.input_schema["properties"].values())
        assert tool.annotations.read_only_hint is False
        assert tool.annotations.idempotent_hint is False
        assert tool.annotations.open_world_hint is True
    assert tools["send_email"].annotations.destructive_hint is True
    assert tools["append_to_google_doc"].annotations.destructive_hint is False


@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize(("name", "arguments"), CALLS)
def test_no_token_returns_auth_required(name, arguments, dry_run):
    text = error_text(call_tool(name, arguments, dry_run=dry_run))
    assert "AUTH_REQUIRED: " in text
    assert "uv run workspace-actions-mcp auth" in text


# --- Configuration ------------------------------------------------------------------------------


def test_lists_are_comma_separated(monkeypatch):
    monkeypatch.setenv("ALLOWED_RECIPIENTS", "A@b.com, @C.com,")
    monkeypatch.setenv("ALLOWED_DOC_IDS", "x1,y_2")
    monkeypatch.setenv("DRY_RUN", "")
    monkeypatch.setenv("LOG_LEVEL", "debug")
    settings = load_settings()
    assert settings.allowed_recipients == ("a@b.com", "@c.com")
    assert settings.allowed_doc_ids == ("x1", "y_2")
    assert settings.dry_run is False
    assert settings.log_level == "DEBUG"


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("ALLOWED_RECIPIENTS", " , "),
        ("ALLOWED_RECIPIENTS", "a@b.com,example.com"),
        ("ALLOWED_DOC_IDS", ","),
        ("ALLOWED_DOC_IDS", "https://docs.google.com/document/d/x/edit"),
        ("MCP_ALLOWED_HOSTS", "https://mcp.example.com"),
        ("MCP_ALLOWED_HOSTS", "*"),
        ("MAX_RECIPIENTS", "0"),
        ("MCP_HTTP_PORT", "70000"),
        ("DRY_RUN", "maybe"),
        ("LOG_LEVEL", "LOUD"),
    ],
)
def test_bad_configuration_stops_startup(monkeypatch, capsys, name, value):
    monkeypatch.setenv(name, value)
    assert main([]) == 2
    output = capsys.readouterr()
    assert f"\n{name}: " in output.err
    assert output.out == ""


def test_env_file(monkeypatch, tmp_path):
    env_file = tmp_path / ".env"
    monkeypatch.setattr(config, "ENV_FILE", env_file)
    # Some Windows editors add a byte order mark. It must not hide the first variable.
    env_file.write_text("ALLOWED_RECIPIENTS=a@b.com\nMAX_RECIPIENTS=3\n", encoding="utf-8-sig")
    monkeypatch.setenv("MAX_RECIPIENTS", "5")
    settings = load_settings()
    assert settings.allowed_recipients == ("a@b.com",)
    assert settings.max_recipients == 5

    env_file.write_text("DRY_RUN=true", encoding="utf-16")
    with pytest.raises(ConfigError, match="UTF-8"):
        load_settings()


# --- Token loading and refresh ------------------------------------------------------------------


class Refreshes(list):
    """Records each refresh. Set `failure` to make refreshes fail."""

    failure = None
    granted = list(auth.SCOPES)


@pytest.fixture
def refreshes(monkeypatch):
    log = Refreshes()

    def refresh(self, request):
        log.append(self.token)
        time.sleep(0.02)
        if log.failure:
            raise log.failure
        self.token = "access-2"
        self.expiry = (datetime.now(timezone.utc) + timedelta(hours=1)).replace(tzinfo=None)
        self._granted_scopes = log.granted

    monkeypatch.setattr(Credentials, "refresh", refresh)
    return log


def test_valid_token_is_not_refreshed(token_file, refreshes):
    assert auth.get_credentials(make_settings()).token == "access-1"
    assert not refreshes


def test_expired_token_is_refreshed_and_saved(token_file, refreshes):
    write_token(token_file, expires_in=-10)
    assert auth.get_credentials(make_settings()).token == "access-2"
    saved = json.loads(token_file.read_text())
    assert (saved["token"], saved["refresh_token"]) == ("access-2", "refresh-1")
    assert [path.name for path in token_file.parent.iterdir()] == ["token.json"]


def test_parallel_calls_refresh_once(token_file, refreshes):
    write_token(token_file, expires_in=-10)
    settings = make_settings()
    threads = [threading.Thread(target=auth.get_credentials, args=(settings,)) for _ in range(5)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(refreshes) == 1


def test_failed_save_still_works(token_file, refreshes, monkeypatch, caplog):
    write_token(token_file, expires_in=-10)

    def locked(*args):
        raise PermissionError

    monkeypatch.setattr(auth.os, "replace", locked)
    assert auth.get_credentials(make_settings()).token == "access-2"
    assert "Could not save" in caplog.text
    assert [path.name for path in token_file.parent.iterdir()] == ["token.json"]


@pytest.mark.parametrize(
    ("failure", "expected"),
    [
        (RefreshError("invalid_grant"), "AUTH_REQUIRED: "),
        (RefreshError("internal_failure", retryable=True), "UPSTREAM_ERROR: "),
        (TransportError("x"), "UPSTREAM_ERROR: "),
        (TimeoutError(), "UPSTREAM_ERROR: "),
    ],
)
@pytest.mark.parametrize(("name", "arguments"), CALLS)
def test_refresh_failures(token_file, refreshes, name, arguments, failure, expected):
    write_token(token_file, expires_in=-10)
    refreshes.failure = failure
    assert expected in error_text(call_tool(name, arguments))


@pytest.mark.parametrize(
    "content", [b"", b"{", b"[]", b"{}", b'{"scopes": null}', b'{"scopes": ["one"]}', b"\xff"]
)
def test_malformed_token_file(token_file, content):
    token_file.write_bytes(content)
    assert "AUTH_REQUIRED: " in error_text(call_tool(*CALLS[0]))


def test_token_without_both_scopes_is_rejected(token_file):
    write_token(token_file, scopes=list(auth.SCOPES)[:1])
    assert "AUTH_REQUIRED: " in error_text(call_tool(*CALLS[0]))


# --- The auth command ---------------------------------------------------------------------------


class FakeFlow:
    granted = list(auth.SCOPES)
    runs = 0

    @classmethod
    def from_client_secrets_file(cls, path, scopes):
        assert set(scopes) == set(auth.SCOPES)
        return cls()

    def run_local_server(self, **options):
        assert options == {"port": 0, "prompt": "consent"}
        type(self).runs += 1
        return Credentials(
            "access-1",
            refresh_token="refresh-1",
            client_id="id",
            client_secret="secret",
            scopes=list(auth.SCOPES),
            granted_scopes=self.granted,
        )


@pytest.fixture
def flow(monkeypatch, tmp_path):
    (tmp_path / "credentials.json").write_text('{"installed": {}}')
    monkeypatch.setattr(auth, "InstalledAppFlow", FakeFlow)
    monkeypatch.setattr(FakeFlow, "runs", 0)
    monkeypatch.setenv("OAUTHLIB_RELAX_TOKEN_SCOPE", "1")  # Restored after the test.
    return FakeFlow


def test_auth_saves_a_token_and_does_not_ask_again(flow, refreshes, tmp_path, capsys):
    assert main(["auth"]) == 0
    assert (tmp_path / "token.json").exists()
    assert main(["auth"]) == 0
    assert flow.runs == 1
    assert "Already signed in" in capsys.readouterr().out


def test_auth_asks_again_after_the_token_is_revoked(flow, refreshes, token_file):
    refreshes.failure = RefreshError("invalid_grant")
    assert main(["auth"]) == 0
    assert flow.runs == 1


def test_auth_asks_again_if_a_permission_was_removed(flow, refreshes, token_file):
    refreshes.granted = list(auth.SCOPES)[:1]
    assert main(["auth"]) == 0
    assert flow.runs == 1


def test_auth_rejects_an_unticked_permission(flow, monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(flow, "granted", "https://www.googleapis.com/auth/gmail.send")
    assert main(["auth"]) == 1
    assert "auth/documents" in capsys.readouterr().err
    assert not (tmp_path / "token.json").exists()


def test_auth_explains_a_missing_or_wrong_client_file(tmp_path, capsys):
    assert main(["auth"]) == 1
    assert str(tmp_path / "credentials.json") in capsys.readouterr().err
    (tmp_path / "credentials.json").write_text('{"web": {}}')
    assert main(["auth"]) == 1
    assert "Desktop app" in capsys.readouterr().err


# --- The real process over stdio, and logging ---------------------------------------------------


def test_stdio_process_with_an_old_client(tmp_path):
    """No token, an old protocol version, and nothing but protocol messages on stdout."""
    params = {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "old", "version": "1"},
    }
    messages = [
        {"id": 1, "method": "initialize", "params": params},
        {"method": "notifications/initialized"},
        {"id": 2, "method": "tools/list"},
        *(
            {"id": n, "method": "tools/call", "params": {"name": name, "arguments": arguments}}
            for n, (name, arguments) in enumerate(CALLS, 3)
        ),
    ]
    process = subprocess.Popen(
        [sys.executable, "-c", SERVER_CODE],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=server_env(tmp_path, LOG_LEVEL="DEBUG"),
    )
    replies = {}
    try:
        for message in messages:
            process.stdin.write(json.dumps({"jsonrpc": "2.0", **message}).encode() + b"\n")
            process.stdin.flush()
            if "id" in message:
                reply = json.loads(process.stdout.readline())
                replies[reply["id"]] = reply["result"]
        rest, logs = process.communicate(timeout=20)
    finally:
        process.kill()
    assert rest == b""
    assert process.returncode == 0
    assert replies[1]["protocolVersion"] == "2025-06-18"
    assert len(replies[2]["tools"]) == 2
    for n in (3, 4):
        assert replies[n]["isError"]
        assert "AUTH_REQUIRED: " in replies[n]["content"][0]["text"]
    assert b"transport=stdio" in logs
    assert b"a@example.com" not in logs


def test_debug_level_applies_only_to_this_package():
    configure_logging("DEBUG")
    assert logging.getLogger("workspace_actions_mcp.auth").isEnabledFor(logging.DEBUG)
    for name in ("mcp.server", "requests_oauthlib", "googleapiclient", "uvicorn"):
        assert not logging.getLogger(name).isEnabledFor(logging.DEBUG)
