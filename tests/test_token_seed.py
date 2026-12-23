"""GOOGLE_TOKEN_JSON: the Google token for hosts without a persistent disk."""

import json

import pytest
import uvicorn
from conftest import make_settings, write_token

from workspace_actions_mcp import auth
from workspace_actions_mcp.__main__ import main
from workspace_actions_mcp.config import ConfigError

SECRET = "refresh-SECRET-value"


def token_json(**changes):
    info = {
        "token": "access-x",
        "refresh_token": SECRET,
        "client_id": "id",
        "client_secret": "client-SECRET",
        "scopes": list(auth.SCOPES),
        **changes,
    }
    return json.dumps({k: v for k, v in info.items() if v is not None})


def seed(tmp_path, value):
    settings = make_settings(google_token_json=value, google_token_path=tmp_path / "t" / "tok.json")
    auth.seed_token_from_env(settings)
    return settings.google_token_path


def test_writes_the_file_and_signs_in(tmp_path):
    path = seed(tmp_path, token_json())
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["refresh_token"] == SECRET
    assert auth._load_token(path) is not None


def test_nothing_happens_without_the_variable(tmp_path):
    auth.seed_token_from_env(make_settings(google_token_path=tmp_path / "tok.json"))
    assert not (tmp_path / "tok.json").exists()


def test_keeps_a_file_with_the_same_refresh_token(tmp_path):
    path = tmp_path / "t" / "tok.json"
    path.parent.mkdir()
    write_token(path, token="newer-access", refresh_token=SECRET)
    seed(tmp_path, token_json())
    assert json.loads(path.read_text(encoding="utf-8"))["token"] == "newer-access"


def test_replaces_a_file_with_another_refresh_token(tmp_path):
    path = tmp_path / "t" / "tok.json"
    path.parent.mkdir()
    write_token(path, refresh_token="old-refresh")
    seed(tmp_path, token_json())
    assert json.loads(path.read_text(encoding="utf-8"))["refresh_token"] == SECRET


@pytest.mark.parametrize(
    "value",
    [
        "not json",
        "[]",
        token_json(refresh_token=None),
        token_json(refresh_token=""),
        token_json(client_secret=None),
        token_json(scopes=None),
        token_json(scopes=[next(iter(auth.SCOPES))]),
    ],
)
def test_bad_value_fails_closed_without_showing_it(tmp_path, value):
    with pytest.raises(ConfigError) as error:
        seed(tmp_path, value)
    message = str(error.value)
    assert message.startswith("GOOGLE_TOKEN_JSON: ")
    assert SECRET not in message and "client-SECRET" not in message
    assert not (tmp_path / "t" / "tok.json").exists()


def test_bad_value_stops_the_server(monkeypatch, capsys, restore_logging):
    monkeypatch.setattr(uvicorn, "run", lambda *a, **k: pytest.fail("server started"))
    monkeypatch.setenv("MCP_AUTH_TOKEN", "t" * 40)
    monkeypatch.setenv("GOOGLE_TOKEN_JSON", token_json(scopes=[]))
    assert main(["--transport", "http"]) == 2
    error = capsys.readouterr().err
    assert "GOOGLE_TOKEN_JSON: " in error
    assert SECRET not in error


def test_server_start_writes_the_token(monkeypatch, capsys, restore_logging, tmp_path):
    monkeypatch.setattr(uvicorn, "run", lambda *a, **k: None)
    monkeypatch.setenv("MCP_AUTH_TOKEN", "t" * 40)
    monkeypatch.setenv("GOOGLE_TOKEN_JSON", token_json())
    assert main(["--transport", "http"]) == 0
    assert auth._load_token(tmp_path / "token.json") is not None
    logs = capsys.readouterr().err
    assert SECRET not in logs and "client-SECRET" not in logs
