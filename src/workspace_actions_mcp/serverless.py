"""The app for serverless hosts such as Vercel. See docs/deployment-plan.md.

The host imports the root module vercel_app.py, which calls create_app() once per cold start.
There is no uvicorn here: the host's Python runtime serves the ASGI app over HTTPS.
"""

import logging
import os
import tempfile
from collections.abc import MutableMapping
from pathlib import Path

from starlette.types import ASGIApp

from .__main__ import _log_startup, configure_logging
from .auth import seed_token_from_env
from .config import ConfigError, load_settings
from .http_app import create_http_app
from .server import create_server

logger = logging.getLogger(__name__)

# Serverless functions can write only to the temporary folder.
DEFAULT_TOKEN_PATH = Path(tempfile.gettempdir()) / "workspace-actions-mcp" / "token.json"


def _apply_platform_defaults(environ: MutableMapping[str, str]) -> None:
    """Fill in values the platform makes obvious. A value the user set always wins."""
    environ.setdefault("GOOGLE_TOKEN_PATH", str(DEFAULT_TOKEN_PATH))
    # Vercel exposes the production hostname, such as my-project.vercel.app.
    production_host = environ.get("VERCEL_PROJECT_PRODUCTION_URL", "").strip()
    if production_host and not environ.get("MCP_ALLOWED_HOSTS", "").strip():
        environ["MCP_ALLOWED_HOSTS"] = production_host


def create_app() -> ASGIApp:
    """Build the HTTP app from the environment. Raises ConfigError if it is unusable."""
    _apply_platform_defaults(os.environ)
    settings = load_settings()
    configure_logging(settings.log_level)
    if settings.google_token_json is None:
        # Without it every call would fail with AUTH_REQUIRED: fail at startup instead.
        raise ConfigError(
            "GOOGLE_TOKEN_JSON: required on Vercel. Set it to the whole content of token.json."
        )
    seed_token_from_env(settings)
    app = create_http_app(create_server(settings), settings, per_request=True)
    _log_startup(settings, "http")
    logger.info("Allowed hosts: %s", ", ".join(settings.mcp_allowed_hosts) or "(local only)")
    return app
