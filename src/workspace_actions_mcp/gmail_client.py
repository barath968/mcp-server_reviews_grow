"""Sending email: validation, recipient policy, message building and the Gmail call."""

import base64
import unicodedata
from contextlib import closing
from email import policy
from email.message import EmailMessage
from html.parser import HTMLParser
from typing import Literal

from pydantic import BaseModel, Field

from . import auth
from .config import Settings, is_email_address
from .errors import ErrorCode, fail, map_google_error


class SendEmailResult(BaseModel):
    status: Literal["sent", "dry_run"] = Field(
        description='"sent", or "dry_run" if nothing was sent.'
    )
    message_id: str | None = Field(description="Gmail message ID. Null for a dry run.")
    thread_id: str | None = Field(description="Gmail thread ID. Null for a dry run.")
    recipient_count: int = Field(description="Number of unique recipients in to, cc and bcc.")


def send_email(
    settings: Settings,
    *,
    to: list[str],
    subject: str,
    body: str,
    cc: list[str],
    bcc: list[str],
    is_html: bool,
) -> SendEmailResult:
    if not to:
        fail(ErrorCode.INVALID_INPUT, '"to" needs at least one email address.')
    recipients = {
        "To": _clean_addresses("to", to),
        "Cc": _clean_addresses("cc", cc),
        "Bcc": _clean_addresses("bcc", bcc),
    }
    _check_subject(subject)
    _check_body(body)

    recipients = _remove_duplicates(recipients)
    count = sum(len(addresses) for addresses in recipients.values())
    _check_recipient_policy(settings, recipients, count)

    creds = auth.get_credentials(settings)
    raw = encode_message(build_message(recipients, subject, body, is_html))

    if settings.dry_run:
        return SendEmailResult(
            status="dry_run", message_id=None, thread_id=None, recipient_count=count
        )

    with closing(auth.build_service("gmail", "v1", creds)) as service:
        request = service.users().messages().send(userId="me", body={"raw": raw})
        try:
            # One attempt only: a blind retry could send the email twice.
            response = request.execute(num_retries=0)
            # An unreadable reply fails here, and is reported as an unknown outcome.
            message_id, thread_id = response["id"], response.get("threadId")
        except Exception as exc:
            raise map_google_error(exc, api="Gmail", is_write=True) from None
    return SendEmailResult(
        status="sent", message_id=message_id, thread_id=thread_id, recipient_count=count
    )


# --- Validation ---------------------------------------------------------------------------------


def _clean_addresses(field: str, values: list[str]) -> list[str]:
    addresses = []
    for number, value in enumerate(values, 1):
        address = value.strip(" ")
        if not is_email_address(address):
            fail(
                ErrorCode.INVALID_INPUT,
                f'Item {number} in "{field}" is not a plain email address. Use one address per '
                "item, such as ana@example.com, without a display name.",
            )
        addresses.append(address)
    return addresses


def _check_subject(subject: str) -> None:
    if not subject.strip():
        fail(ErrorCode.INVALID_INPUT, "The subject is blank. Provide a subject.")
    # Control characters, Unicode line and paragraph separators, and unpaired surrogates.
    if any(unicodedata.category(char) in ("Cc", "Zl", "Zp", "Cs") for char in subject):
        fail(
            ErrorCode.INVALID_INPUT,
            "The subject contains a line break or control character. Use a single line.",
        )


def _check_body(body: str) -> None:
    if not body.strip():
        fail(ErrorCode.INVALID_INPUT, "The body is blank. Provide a message body.")
    if any("\ud800" <= char <= "\udfff" for char in body):
        fail(ErrorCode.INVALID_INPUT, "The body contains invalid Unicode characters.")


# --- Recipient policy ---------------------------------------------------------------------------


def _remove_duplicates(recipients: dict[str, list[str]]) -> dict[str, list[str]]:
    """Keep the first place each address appears, ignoring case."""
    seen: set[str] = set()
    result: dict[str, list[str]] = {}
    for header, addresses in recipients.items():
        result[header] = []
        for address in addresses:
            if address.lower() not in seen:
                seen.add(address.lower())
                result[header].append(address)
    return result


def _is_allowed(address: str, allowlist: tuple[str, ...]) -> bool:
    address = address.lower()
    domain = "@" + address.rpartition("@")[2]
    return address in allowlist or domain in allowlist


def _check_recipient_policy(
    settings: Settings, recipients: dict[str, list[str]], count: int
) -> None:
    if count > settings.max_recipients:
        fail(
            ErrorCode.RECIPIENT_NOT_ALLOWED,
            f"The email has {count} recipients, but the server allows {settings.max_recipients}. "
            "Nothing was sent. Only the user can change MAX_RECIPIENTS.",
        )
    if not settings.allowed_recipients:
        return
    blocked = [
        address
        for addresses in recipients.values()
        for address in addresses
        if not _is_allowed(address, settings.allowed_recipients)
    ]
    if blocked:
        verb = "is" if len(blocked) == 1 else "are"
        fail(
            ErrorCode.RECIPIENT_NOT_ALLOWED,
            f"{', '.join(blocked)} {verb} not on the server's allowlist. Nothing was sent. "
            "Only the user can change ALLOWED_RECIPIENTS.",
        )


# --- Message ------------------------------------------------------------------------------------


def build_message(
    recipients: dict[str, list[str]], subject: str, body: str, is_html: bool
) -> EmailMessage:
    """Build the message. Gmail adds the sender, and removes Bcc before delivery."""
    message = EmailMessage()
    for header, addresses in recipients.items():
        if addresses:
            message[header] = ", ".join(addresses)
    message["Subject"] = subject
    if is_html:
        message.set_content(html_to_text(body))
        message.add_alternative(body, subtype="html")
    else:
        message.set_content(body)
    return message


def encode_message(message: EmailMessage) -> str:
    return base64.urlsafe_b64encode(message.as_bytes(policy=policy.SMTP)).decode("ascii")


class _TextExtractor(HTMLParser):
    _SKIPPED = {"script", "style", "title"}
    _BLOCKS = {
        "address", "article", "aside", "blockquote", "br", "dd", "div", "dt", "footer", "form",
        "h1", "h2", "h3", "h4", "h5", "h6", "header", "hr", "li", "main", "ol", "p", "pre",
        "section", "table", "tr", "ul",
    }  # fmt: skip

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skipping = ""

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in self._SKIPPED:
            self._skipping = self._skipping or tag
        elif tag in self._BLOCKS:
            self.parts.append("\n")
        elif tag in ("td", "th"):
            self.parts.append(" ")

    def handle_endtag(self, tag: str) -> None:
        if tag == self._skipping:
            self._skipping = ""
        elif tag in self._BLOCKS:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self._skipping:
            # Line breaks in HTML source are only spaces.
            self.parts.append(" ".join(data.split("\n")))


def html_to_text(html: str) -> str:
    """Make the plain-text alternative for an HTML email."""
    extractor = _TextExtractor()
    extractor.feed(html)
    extractor.close()
    lines = (" ".join(line.split()) for line in "".join(extractor.parts).split("\n"))
    text = "\n".join(line for line in lines if line)
    return text or "This message is in HTML format. Open it in an email app that shows HTML."
