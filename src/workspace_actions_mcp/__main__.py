"""Command line: run the server over stdio or HTTP, or sign in to Google."""

import argparse
import logging
import sys
from collections.abc import Sequence

import uvicorn

from . import __version__
from .auth import AuthFlowError, run_auth_flow, seed_token_from_env
from .config import ConfigError, Settings, load_settings
from .http_app import create_http_app
from .server import create_server

logger = logging.getLogger(__name__)


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="workspace-actions-mcp",
        description="MCP server that sends Gmail email and appends to Google Docs.",
    )
    parser.add_argument("--version", action="version", version=__version__)
    parser.add_argument(
        "command",
        nargs="?",
        choices=["auth"],
        help="sign in to Google once; leave out to run the server",
    )
    parser.add_argument(
        "--transport", choices=["stdio", "http"], default="stdio", help="default: stdio"
    )
    return parser.parse_args(argv)


def configure_logging(level: str) -> None:
    """Send all logs to stderr. In stdio mode, stdout belongs to the MCP protocol.

    Run this before creating MCPServer: the SDK's own logging setup then has no effect.
    LOG_LEVEL=DEBUG applies only to this package, because debug messages from libraries can
    contain email bodies and tokens.
    """
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    logging.basicConfig(
        level=max(logging.INFO, logging.getLevelName(level)), handlers=[handler], force=True
    )
    logging.getLogger(__package__).setLevel(level)


def _log_startup(settings: Settings, transport: str) -> None:
    logger.info(
        "Starting: transport=%s dry_run=%s allowed_recipients=%d allowed_doc_ids=%d "
        "max_recipients=%d",
        transport,
        settings.dry_run,
        len(settings.allowed_recipients),
        len(settings.allowed_doc_ids),
        settings.max_recipients,
    )
    if transport == "http":
        logger.info("Listening on %s:%d", settings.mcp_http_host, settings.http_port())
        if settings.listens_publicly():
            logger.warning(
                "Listening beyond this computer: the bearer token is the only access control. "
                "Use this only behind an HTTPS proxy."
            )
        if not settings.allowed_recipients:
            logger.warning("ALLOWED_RECIPIENTS is empty: agents can email anyone.")
        if not settings.allowed_doc_ids:
            logger.warning("ALLOWED_DOC_IDS is empty: agents can append to any doc you can edit.")


def _run(args: argparse.Namespace) -> None:
    settings = load_settings()
    configure_logging(settings.log_level)
    if args.command == "auth":
        run_auth_flow(settings)
        return

    seed_token_from_env(settings)
    server = create_server(settings)
    if args.transport == "http":
        app = create_http_app(server, settings)
        _log_startup(settings, "http")
        uvicorn.run(app, host=settings.mcp_http_host, port=settings.http_port(), log_config=None)
    else:
        _log_startup(settings, "stdio")
        server.run("stdio")


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    try:
        _run(args)
    except ConfigError as exc:
        sys.stderr.write(f"Configuration error:\n{exc}\n")
        return 2
    except AuthFlowError as exc:
        sys.stderr.write(f"{exc}\n")
        return 1
    except KeyboardInterrupt:
        return 1 if args.command == "auth" else 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
