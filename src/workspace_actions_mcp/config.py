"""Settings, loaded from environment variables or the project's .env file."""

import re
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field, SecretStr, ValidationError, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parents[2]
# A fixed location: clients start the server from unpredictable folders, and a .env file in
# someone else's folder must not be picked up.
ENV_FILE: Path | None = PROJECT_ROOT / ".env"
DEFAULT_DIR = Path("~/.config/workspace-actions-mcp")
MIN_AUTH_TOKEN_LENGTH = 32
LOOPBACK_HOST = "127.0.0.1"
LOOPBACK_HOSTS = frozenset({LOOPBACK_HOST, "::1", "localhost"})

_LABEL = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
_DOMAIN = rf"{_LABEL}(?:\.{_LABEL})+"
_ATOM = r"[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+"
_ADDRESS_RE = re.compile(rf"{_ATOM}(?:\.{_ATOM})*@{_DOMAIN}")
_DOMAIN_ENTRY_RE = re.compile(rf"@{_DOMAIN}")
_DOCUMENT_ID_RE = re.compile(r"[A-Za-z0-9_-]+")
_HOST_ENTRY_RE = re.compile(r"(?:[A-Za-z0-9.-]+|\[[0-9A-Fa-f:]+\])(?::(?:\d+|\*))?")
_BIND_HOST_RE = re.compile(r"[A-Za-z0-9.-]+|[0-9A-Fa-f:]+")


class ConfigError(Exception):
    """The configuration is invalid. The message is safe to show and has one line per problem."""


def is_email_address(value: str) -> bool:
    """Accept only a plain ASCII local@domain address.

    This is a security control: if this check and Gmail read a value differently, the allowlist
    could be bypassed. "=?" starts an encoded word, which mail software may decode into a
    different address.
    """
    return len(value) <= 254 and "=?" not in value and bool(_ADDRESS_RE.fullmatch(value))


def is_document_id(value: str) -> bool:
    return bool(_DOCUMENT_ID_RE.fullmatch(value))


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        # utf-8-sig also accepts the byte order mark that some Windows editors add. With plain
        # utf-8, the mark would become part of the first variable's name and hide that variable.
        env_file_encoding="utf-8-sig",
        env_ignore_empty=True,
        extra="ignore",
        hide_input_in_errors=True,
        frozen=True,
        validate_default=True,
    )

    google_credentials_path: Path = DEFAULT_DIR / "credentials.json"
    google_token_path: Path = DEFAULT_DIR / "token.json"
    # For hosts with no persistent disk: the content of a token.json file. Written to
    # google_token_path at startup (see auth.seed_token_from_env).
    google_token_json: SecretStr | None = None
    dry_run: bool = False
    allowed_recipients: Annotated[tuple[str, ...], NoDecode] = ()
    allowed_doc_ids: Annotated[tuple[str, ...], NoDecode] = ()
    max_recipients: int = Field(default=10, ge=1)
    # Loopback by default. Only a container behind a proxy (such as Railway) should use 0.0.0.0.
    mcp_http_host: str = LOOPBACK_HOST
    mcp_http_port: int = Field(default=8765, ge=1, le=65535)
    # Injected by Railway and most other hosting platforms. Wins over MCP_HTTP_PORT when set.
    port: int | None = Field(default=None, ge=1, le=65535)
    mcp_auth_token: SecretStr | None = None
    mcp_allowed_hosts: Annotated[tuple[str, ...], NoDecode] = ()
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"

    @field_validator("google_credentials_path", "google_token_path")
    @classmethod
    def _expand_home(cls, value: Path) -> Path:
        return value.expanduser()

    @field_validator("log_level", mode="before")
    @classmethod
    def _upper(cls, value: object) -> object:
        return value.strip().upper() if isinstance(value, str) else value

    @field_validator("allowed_recipients", "allowed_doc_ids", "mcp_allowed_hosts", mode="before")
    @classmethod
    def _split_list(cls, value: object) -> object:
        if not isinstance(value, str):
            return value
        entries = [entry.strip() for entry in value.split(",") if entry.strip()]
        if not entries:
            # Never treat a typo as "no restriction".
            raise ValueError("has no entries. Remove the variable if you want no entries.")
        return entries

    @field_validator("allowed_recipients")
    @classmethod
    def _check_recipients(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        for number, entry in enumerate(value, 1):
            if not (is_email_address(entry) or _DOMAIN_ENTRY_RE.fullmatch(entry)):
                raise ValueError(
                    f"entry {number} must be an email address or @domain, "
                    "such as ana@example.com or @example.com."
                )
        return tuple(entry.lower() for entry in value)

    @field_validator("allowed_doc_ids")
    @classmethod
    def _check_doc_ids(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        for number, entry in enumerate(value, 1):
            if not is_document_id(entry):
                raise ValueError(
                    f"entry {number} must be a document ID, not a URL. "
                    "The ID is the part between /d/ and /edit."
                )
        return value

    @field_validator("mcp_allowed_hosts")
    @classmethod
    def _check_hosts(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        for number, entry in enumerate(value, 1):
            if not _HOST_ENTRY_RE.fullmatch(entry):
                raise ValueError(
                    f"entry {number} must be a hostname without http://, "
                    "such as mcp.example.com or mcp.example.com:8443."
                )
        return value

    @field_validator("mcp_http_host")
    @classmethod
    def _check_bind_host(cls, value: str) -> str:
        value = value.strip()
        if not _BIND_HOST_RE.fullmatch(value):
            raise ValueError(
                "must be an IP address or hostname without a port, such as 127.0.0.1 or 0.0.0.0."
            )
        return value

    def http_port(self) -> int:
        """The port to listen on in HTTP mode: PORT if the platform set it, else MCP_HTTP_PORT."""
        return self.port if self.port is not None else self.mcp_http_port

    def listens_publicly(self) -> bool:
        return self.mcp_http_host not in LOOPBACK_HOSTS

    def http_auth_token(self) -> str:
        """Return the HTTP access token, or raise ConfigError. Only HTTP mode needs one."""
        token = self.mcp_auth_token.get_secret_value() if self.mcp_auth_token else ""
        if len(token) < MIN_AUTH_TOKEN_LENGTH:
            raise ConfigError(
                f"MCP_AUTH_TOKEN: HTTP mode needs a token of at least {MIN_AUTH_TOKEN_LENGTH} "
                "characters. Generate one with: "
                'python -c "import secrets; print(secrets.token_urlsafe(32))"'
            )
        if not all("!" <= char <= "~" for char in token):
            raise ConfigError(
                "MCP_AUTH_TOKEN: use only ASCII letters, digits and symbols, with no spaces."
            )
        return token


def load_settings() -> Settings:
    """Load settings, or raise ConfigError with one readable line per invalid variable."""
    try:
        return Settings(_env_file=ENV_FILE)
    except ValidationError as exc:
        lines = [
            f"{'.'.join(str(part) for part in error['loc']).upper()}: "
            f"{error['msg'].removeprefix('Value error, ')}"
            for error in exc.errors(include_input=False, include_url=False)
        ]
        raise ConfigError("\n".join(lines)) from None
    except UnicodeDecodeError:
        raise ConfigError(f"{ENV_FILE} is not a UTF-8 text file. Save it as UTF-8.") from None
