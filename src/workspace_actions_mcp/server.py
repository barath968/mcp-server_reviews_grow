"""The two tools. This module does not know which transport or agent is in use."""

from typing import Annotated

from mcp.server import MCPServer
from mcp.types import ToolAnnotations
from pydantic import Field

from . import __version__, docs_client, gmail_client
from .config import Settings
from .docs_client import AppendResult
from .errors import tool_errors
from .gmail_client import SendEmailResult

# Agents may see nothing but these descriptions, so they carry the safety rules.
SEND_EMAIL_DESCRIPTION = (
    "Sends a real email immediately from the user's own Gmail account. It cannot be undone. "
    "Confirm the recipients and content with the user first. Attachments are not supported. "
    "If the result contains DELIVERY_UNCERTAIN, do not call again: ask the user to check their "
    'Sent folder. A status of "dry_run" means nothing was sent.'
)
APPEND_DESCRIPTION = (
    "Adds plain text to the end of an existing Google Doc immediately. Confirm the document and "
    "text with the user first. It cannot create, read or format documents, and Markdown is not "
    "converted. If the result contains DELIVERY_UNCERTAIN, do not call again: ask the user to "
    'check the document. A status of "dry_run" means nothing was written.'
)


def create_server(settings: Settings) -> MCPServer:
    server = MCPServer("workspace-actions", version=__version__)

    # The tools are plain functions, so the SDK runs them in worker threads and slow Google calls
    # do not block other requests. Empty defaults, not null, keep the input schemas simple.
    @server.tool(
        description=SEND_EMAIL_DESCRIPTION,
        annotations=ToolAnnotations(
            read_only_hint=False,
            destructive_hint=True,
            idempotent_hint=False,
            open_world_hint=True,
        ),
    )
    def send_email(
        to: Annotated[
            list[str],
            Field(description="Recipient addresses, e.g. ['ana@example.com']. At least one."),
        ],
        subject: Annotated[str, Field(description="Subject line. One line, not blank.")],
        body: Annotated[str, Field(description="Message body. Plain text unless is_html is true.")],
        cc: Annotated[list[str], Field(description="Cc addresses. Use [] for none.")] = [],  # noqa: B006
        bcc: Annotated[list[str], Field(description="Bcc addresses. Use [] for none.")] = [],  # noqa: B006
        is_html: Annotated[bool, Field(description="Set true if body is HTML.")] = False,
    ) -> SendEmailResult:
        with tool_errors("send_email") as facts:
            facts["dry_run"] = settings.dry_run
            result = gmail_client.send_email(
                settings, to=to, subject=subject, body=body, cc=cc, bcc=bcc, is_html=is_html
            )
            facts["recipients"] = result.recipient_count
            return result

    @server.tool(
        description=APPEND_DESCRIPTION,
        annotations=ToolAnnotations(
            read_only_hint=False,
            destructive_hint=False,
            idempotent_hint=False,
            open_world_hint=True,
        ),
    )
    def append_to_google_doc(
        document: Annotated[
            str,
            Field(description="Document ID, or a full https://docs.google.com/document/... link."),
        ],
        text: Annotated[
            str, Field(description="Plain text to add. Not blank. Line breaks are allowed.")
        ],
        tab_id: Annotated[
            str,
            Field(
                description="ID of the tab to add to, e.g. 't.abc123'. Use '' for the tab in the "
                "link, or the first tab if the link has none."
            ),
        ] = "",
    ) -> AppendResult:
        with tool_errors("append_to_google_doc") as facts:
            facts["dry_run"] = settings.dry_run
            result = docs_client.append_text(settings, document=document, text=text, tab_id=tab_id)
            facts["characters"] = result.characters_added
            return result

    return server
