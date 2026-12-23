"""Google sign-in: the interactive login, token storage, and the HTTP layer for Google calls."""

import http.client
import json
import logging
import os
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, TypeVar

import httplib2
from google.auth.exceptions import GoogleAuthError, RefreshError
from google.oauth2.credentials import Credentials
from google_auth_httplib2 import AuthorizedHttp, Request
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import Resource, build

from .config import ConfigError, Settings
from .errors import auth_required, map_google_error

logger = logging.getLogger(__name__)

SCOPES = {
    "https://www.googleapis.com/auth/gmail.send": "Send email on your behalf",
    "https://www.googleapis.com/auth/documents": "See, edit, create and delete your Google Docs",
}
TIMEOUT_SECONDS = 30

_T = TypeVar("_T")
_refresh_lock = threading.Lock()


class AuthFlowError(Exception):
    """The interactive login failed. The message is safe to show to the user."""


# --- HTTP layer: every request is attempted once ------------------------------------------------


class _NoResend:
    """Stop httplib2 from sending a request a second time.

    When a server accepts a request and closes the connection without replying, httplib2 sends
    the request again, even with num_retries=0. For Gmail that could mean two emails. httplib2
    does not resend after an ordinary connection error, so raise one of those instead.
    """

    def getresponse(self) -> http.client.HTTPResponse:
        try:
            return super().getresponse()  # type: ignore[misc]
        except (http.client.BadStatusLine, http.client.ResponseNotReady) as exc:
            raise ConnectionResetError("connection closed before a response") from exc


class _NoResendHTTPS(_NoResend, httplib2.HTTPSConnectionWithTimeout):
    pass


class _NoResendHTTP(_NoResend, httplib2.HTTPConnectionWithTimeout):
    """Plain HTTP. Google is always HTTPS; the tests use this with a local server."""


class _SingleAttemptHttp(httplib2.Http):
    def request(
        self,
        uri,
        method="GET",
        body=None,
        headers=None,
        redirections=httplib2.DEFAULT_MAX_REDIRECTS,
        connection_type=None,
    ):
        if connection_type is None:
            connection_type = _NoResendHTTP if uri.startswith("http://") else _NoResendHTTPS
        return super().request(uri, method, body, headers, redirections, connection_type)


def build_service(name: str, version: str, creds: Credentials) -> Resource:
    """Build a Google service object. It is not thread-safe, so build one for each tool call."""
    authorized = AuthorizedHttp(creds, http=_SingleAttemptHttp(timeout=TIMEOUT_SECONDS))
    return build(name, version, http=authorized, cache_discovery=False)


# --- Token storage ------------------------------------------------------------------------------


def _retry_if_locked(action: Callable[[], _T]) -> _T:
    """Windows briefly refuses access to a file that another process is reading or replacing."""
    for _ in range(4):
        try:
            return action()
        except PermissionError:
            time.sleep(0.05)
    return action()


def _load_token(path: Path) -> Credentials | None:
    """Return the saved credentials, or None if the file is missing, malformed or incomplete."""
    try:
        info = json.loads(_retry_if_locked(lambda: path.read_text(encoding="utf-8")))
        if not set(SCOPES) <= set(info["scopes"]):
            return None
        return Credentials.from_authorized_user_info(info)
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def _save_token(path: Path, creds: Credentials) -> None:
    """Replace the token file in one step, so another process never reads half a file."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    # mkstemp creates the file with mode 0600 where the OS supports it.
    descriptor, temp_name = tempfile.mkstemp(dir=path.parent, prefix="token-", suffix=".json")
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as file:
            file.write(creds.to_json())
        _retry_if_locked(lambda: os.replace(temp_name, path))
    except BaseException:
        Path(temp_name).unlink(missing_ok=True)
        raise


def _parse_token_json(text: str) -> Credentials:
    """Check the content of GOOGLE_TOKEN_JSON. Error messages never include the value."""
    try:
        info = json.loads(text)
    except ValueError:
        raise ConfigError(
            "GOOGLE_TOKEN_JSON: is not valid JSON. Paste the whole content of token.json."
        ) from None
    if not isinstance(info, dict):
        raise ConfigError("GOOGLE_TOKEN_JSON: must be the JSON object from token.json.")
    for field in ("refresh_token", "client_id", "client_secret"):
        if not isinstance(info.get(field), str) or not info[field]:
            raise ConfigError(
                f"GOOGLE_TOKEN_JSON: has no {field}. Run the auth command again and use the "
                "new token.json."
            )
    scopes = info.get("scopes")
    if not isinstance(scopes, list) or not set(SCOPES) <= set(scopes):
        raise ConfigError(
            "GOOGLE_TOKEN_JSON: does not grant both permissions. Run the auth command again, "
            "tick every box, and use the new token.json."
        )
    try:
        return Credentials.from_authorized_user_info(info)
    except (ValueError, KeyError, TypeError):
        raise ConfigError("GOOGLE_TOKEN_JSON: is not a usable Google token.") from None


def seed_token_from_env(settings: Settings) -> None:
    """Write GOOGLE_TOKEN_JSON to GOOGLE_TOKEN_PATH, for hosts with no persistent disk.

    An existing file with the same refresh token is kept: it may hold a newer access token. A
    file with a different refresh token is replaced, so rotating the variable always takes
    effect, even on a persistent volume. Raises ConfigError if the variable is unusable.
    """
    if settings.google_token_json is None:
        return
    creds = _parse_token_json(settings.google_token_json.get_secret_value())
    path = settings.google_token_path
    existing = _load_token(path)
    if existing is not None and existing.refresh_token == creds.refresh_token:
        logger.info("Google token: using the saved file")
        return
    try:
        _save_token(path, creds)
    except OSError as exc:
        raise ConfigError(
            f"GOOGLE_TOKEN_PATH: could not write {path} ({type(exc).__name__})."
        ) from None
    logger.info("Google token: written from GOOGLE_TOKEN_JSON")


def _refresh(creds: Credentials) -> None:
    creds.refresh(Request(_SingleAttemptHttp(timeout=TIMEOUT_SECONDS)))


def get_credentials(settings: Settings) -> Credentials:
    """Return working credentials, refreshing them if needed. Never opens a browser or prompts."""
    path = settings.google_token_path
    creds = _load_token(path)
    if creds is None:
        raise auth_required()
    if creds.valid:
        return creds

    with _refresh_lock:
        # Another thread may have refreshed the token while this one waited.
        creds = _load_token(path)
        if creds is None:
            raise auth_required()
        if creds.valid:
            return creds
        try:
            _refresh(creds)
        except (GoogleAuthError, httplib2.HttpLib2Error, OSError) as exc:
            # Only the sign-in was attempted, so this is never an uncertain write.
            raise map_google_error(exc, api="Google sign-in", is_write=False) from None
        try:
            _save_token(path, creds)
        except OSError as exc:
            logger.warning("Could not save the refreshed Google token (%s)", type(exc).__name__)
        return creds


# --- Interactive login (the `auth` command only) ------------------------------------------------


def _say(message: str) -> None:
    print(message, file=sys.stdout, flush=True)  # noqa: T201 - the auth command is not an MCP server


def _missing_scopes(creds: Credentials) -> list[str]:
    granted: Any = creds.granted_scopes
    if granted is None:  # The server may leave this out when every requested scope was granted.
        return []
    if isinstance(granted, str):
        granted = granted.split()
    return [scope for scope in SCOPES if scope not in granted]


def _already_signed_in(path: Path) -> bool:
    creds = _load_token(path)
    if creds is None:
        return False
    try:
        # Refresh even if the token has not expired: it may have been revoked.
        _refresh(creds)
    except RefreshError as exc:
        if not exc.retryable:
            return False
        raise AuthFlowError("Google could not check the sign-in. Try again later.") from None
    except (GoogleAuthError, httplib2.HttpLib2Error, OSError):
        raise AuthFlowError(
            "Could not reach Google. Check the internet connection, then try again."
        ) from None
    if _missing_scopes(creds):
        return False
    _save_or_fail(path, creds)
    return True


def _save_or_fail(path: Path, creds: Credentials) -> None:
    try:
        _save_token(path, creds)
    except OSError as exc:
        raise AuthFlowError(f"Could not write {path} ({type(exc).__name__}).") from None


def _check_client_file(path: Path) -> None:
    try:
        content = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise AuthFlowError(
            f"The Google OAuth client file was not found at {path}\n"
            'Follow "Set up Google" in README.md, save the downloaded file there, then try again.'
        ) from None
    except (OSError, ValueError):
        raise AuthFlowError(f"{path} could not be read as a JSON file.") from None
    if not isinstance(content, dict) or "installed" not in content:
        raise AuthFlowError(
            f"{path} is not a Desktop app client file. In Google Cloud, create an OAuth client "
            'ID of type "Desktop app" and download its JSON file.'
        )


def run_auth_flow(settings: Settings) -> None:
    """Sign in to Google in a browser and save the token. Raises AuthFlowError on failure."""
    token_path = settings.google_token_path
    if _already_signed_in(token_path):
        _say("Already signed in to Google. Nothing to do.")
        return

    client_path = settings.google_credentials_path
    _check_client_file(client_path)

    # Google lets users untick individual permissions. Without this setting OAuthlib raises a bare
    # Warning in that case; with it, the check below can name the box to tick.
    os.environ["OAUTHLIB_RELAX_TOKEN_SCOPE"] = "1"
    _say("Opening a browser to sign in to Google. Tick every permission box.")
    try:
        flow = InstalledAppFlow.from_client_secrets_file(str(client_path), list(SCOPES))
        # prompt="consent" makes Google return a refresh token even after an earlier approval.
        creds = flow.run_local_server(port=0, prompt="consent")
    except Exception as exc:
        raise AuthFlowError(
            f"Google sign-in did not finish ({type(exc).__name__}). Run the command again."
        ) from None

    missing = _missing_scopes(creds)
    if missing:
        boxes = "\n".join(f'  - "{SCOPES[scope]}" ({scope})' for scope in missing)
        raise AuthFlowError(
            f"These permissions were not granted:\n{boxes}\n"
            "Nothing was saved. Run the command again and tick every box."
        )
    if not creds.refresh_token:
        raise AuthFlowError("Google did not return a refresh token. Run the command again.")
    _save_or_fail(token_path, creds)
    _say(f"Signed in. The token was saved to {token_path}")
