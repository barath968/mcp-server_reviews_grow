"""Error codes that agents can act on, and the mapping from Google errors to them.

Messages must never contain email or document content: the SDK logs them.
"""

import json
import logging
import re
import socket
import ssl
import time
from collections.abc import Iterator
from contextlib import contextmanager
from enum import Enum
from typing import Any, NoReturn

import httplib2
from google.auth.exceptions import RefreshError, TransportError
from googleapiclient.errors import HttpError
from mcp.server.mcpserver.exceptions import ToolError

logger = logging.getLogger(__name__)

AUTH_COMMAND = "uv run workspace-actions-mcp auth"


class ErrorCode(str, Enum):
    INVALID_INPUT = "INVALID_INPUT"
    AUTH_REQUIRED = "AUTH_REQUIRED"
    RECIPIENT_NOT_ALLOWED = "RECIPIENT_NOT_ALLOWED"
    DOC_NOT_ALLOWED = "DOC_NOT_ALLOWED"
    DOC_NOT_FOUND = "DOC_NOT_FOUND"
    TAB_NOT_FOUND = "TAB_NOT_FOUND"
    PERMISSION_DENIED = "PERMISSION_DENIED"
    API_NOT_ENABLED = "API_NOT_ENABLED"
    RATE_LIMITED = "RATE_LIMITED"
    DELIVERY_UNCERTAIN = "DELIVERY_UNCERTAIN"
    UPSTREAM_ERROR = "UPSTREAM_ERROR"


class CodedToolError(ToolError):
    def __init__(self, code: ErrorCode, message: str) -> None:
        super().__init__(f"{code.value}: {message}")
        self.code = code


def fail(code: ErrorCode, message: str) -> NoReturn:
    raise CodedToolError(code, message)


def auth_required() -> CodedToolError:
    return CodedToolError(
        ErrorCode.AUTH_REQUIRED,
        "Google sign-in is missing or has expired. Ask the user to run "
        f'"{AUTH_COMMAND}" in the server\'s project folder, then try again.',
    )


_API_DISABLED_REASONS = {"accessNotConfigured", "SERVICE_DISABLED"}
_MISSING_SCOPE_REASONS = {"ACCESS_TOKEN_SCOPE_INSUFFICIENT", "insufficientPermissions"}
_RATE_REASONS = {
    "rateLimitExceeded",
    "userRateLimitExceeded",
    "dailyLimitExceeded",
    "quotaExceeded",
    "RATE_LIMIT_EXCEEDED",
    "RESOURCE_EXHAUSTED",
}
# These fail while connecting, before any part of the request is sent.
_NOT_SENT_ERRORS = (
    httplib2.ServerNotFoundError,
    socket.gaierror,
    ConnectionRefusedError,
    ssl.SSLCertVerificationError,
)
_WORD_FILE_HINT = (
    "If the file is a Word document opened in Google Docs, it must first be converted "
    "with File > Save as Google Docs."
)


def map_google_error(exc: Exception, *, api: str, is_write: bool) -> CodedToolError:
    """Turn an exception from a Google call into a coded error. The first match wins.

    `api` is "Gmail" or "Google Docs". For a write, anything that leaves the outcome unknown
    becomes DELIVERY_UNCERTAIN.
    """
    nothing_happened = "Nothing was sent or changed."

    if isinstance(exc, RefreshError) and not exc.retryable:
        return auth_required()
    if isinstance(exc, (RefreshError, TransportError)):
        return CodedToolError(
            ErrorCode.UPSTREAM_ERROR,
            f"Could not reach Google to renew the sign-in. {nothing_happened} Try again later.",
        )
    if isinstance(exc, _NOT_SENT_ERRORS):
        return CodedToolError(
            ErrorCode.UPSTREAM_ERROR,
            f"Could not connect to {api}. {nothing_happened} "
            "Check the internet connection, then try again.",
        )
    if isinstance(exc, HttpError):
        return _map_http_error(exc, api=api, is_write=is_write)
    if is_write:
        # A timeout, a dropped connection or an unreadable reply.
        return _delivery_uncertain(api)
    return CodedToolError(
        ErrorCode.UPSTREAM_ERROR,
        f"The connection to {api} failed. {nothing_happened} Try again later.",
    )


def _delivery_uncertain(api: str) -> CodedToolError:
    if api == "Gmail":
        detail = (
            "The connection failed before Gmail confirmed the send, so the email may have been "
            "sent. Do not retry. Ask the user to check their Sent folder."
        )
    else:
        detail = (
            f"The connection failed before {api} confirmed the change, so the text may have been "
            "added. Do not retry. Ask the user to check the end of the document."
        )
    return CodedToolError(ErrorCode.DELIVERY_UNCERTAIN, detail)


def _map_http_error(exc: HttpError, *, api: str, is_write: bool) -> CodedToolError:
    status = int(exc.resp.status)
    reasons = _error_reasons(exc.content)

    if status == 401:
        return auth_required()
    if status == 403 and reasons & _API_DISABLED_REASONS:
        return CodedToolError(
            ErrorCode.API_NOT_ENABLED,
            f"The {api} API is turned off. Ask the user to enable it in their Google Cloud "
            "project, wait a few minutes, then try again.",
        )
    if status == 429 or (status == 403 and reasons & _RATE_REASONS):
        return CodedToolError(
            ErrorCode.RATE_LIMITED,
            f"The {api} quota has been reached. Nothing was sent or changed. "
            "Wait before trying again.",
        )
    if status == 403:
        if reasons & _MISSING_SCOPE_REASONS:
            return CodedToolError(
                ErrorCode.PERMISSION_DENIED,
                "A required Google permission was not granted. Ask the user to run "
                f'"{AUTH_COMMAND}" in the server\'s project folder and tick every permission box.',
            )
        if api == "Gmail":
            hint = "Ask the user to check that their Google account is allowed to send email."
        else:
            hint = f"Ask the user to get edit access to the document. {_WORD_FILE_HINT}"
        return CodedToolError(ErrorCode.PERMISSION_DENIED, f"{api} refused the request. {hint}")
    if status == 404 and api != "Gmail":
        return CodedToolError(
            ErrorCode.DOC_NOT_FOUND,
            "No document has this ID, or the user cannot open it. Ask the user for the "
            "document's link.",
        )
    if status == 504 and is_write:
        return _delivery_uncertain(api)
    if status >= 500:
        advice = (
            "Ask the user to check whether the action happened before trying again."
            if is_write
            else "Nothing was sent or changed. Try again later."
        )
        return CodedToolError(
            ErrorCode.UPSTREAM_ERROR, f"{api} had an internal error (HTTP {status}). {advice}"
        )
    hint = f" {_WORD_FILE_HINT}" if status == 400 and api != "Gmail" else ""
    return CodedToolError(
        ErrorCode.UPSTREAM_ERROR,
        f"{api} rejected the request (HTTP {status}{_reason_suffix(reasons)}). "
        f"Nothing was sent or changed.{hint}",
    )


def _error_reasons(content: bytes | str) -> set[str]:
    """Collect machine-readable reasons. Google uses both `errors` and `details`."""
    try:
        error = json.loads(content)["error"]
    except (ValueError, KeyError, TypeError):
        return set()
    if not isinstance(error, dict):
        return set()
    reasons = set()
    for key in ("errors", "details"):
        items = error.get(key)
        for item in items if isinstance(items, list) else []:
            reason = item.get("reason") if isinstance(item, dict) else None
            if isinstance(reason, str):
                reasons.add(reason)
    return reasons


def _reason_suffix(reasons: set[str]) -> str:
    safe = sorted(reason for reason in reasons if re.fullmatch(r"[A-Za-z_]{1,60}", reason))
    return f", {', '.join(safe)}" if safe else ""


@contextmanager
def tool_errors(tool: str) -> Iterator[dict[str, Any]]:
    """Log one line for each call, and let nothing but a coded error out of a tool.

    The caller adds safe facts, such as counts, to the yielded dict. Without the catch-all, the
    SDK would log the exception's own text, which could contain email or document content.
    """
    started = time.monotonic()
    facts: dict[str, Any] = {}
    outcome = "ok"
    try:
        yield facts
    except CodedToolError as exc:
        outcome = exc.code.value
        raise
    except Exception as exc:
        outcome = f"{ErrorCode.UPSTREAM_ERROR.value} ({type(exc).__name__})"
        raise CodedToolError(
            ErrorCode.UPSTREAM_ERROR,
            "The server had an unexpected problem. Ask the user to check whether the action "
            "happened before trying again.",
        ) from None
    finally:
        details = "".join(f" {key}={value}" for key, value in facts.items())
        duration = time.monotonic() - started
        logger.info("tool=%s outcome=%s duration=%.2fs%s", tool, outcome, duration, details)
