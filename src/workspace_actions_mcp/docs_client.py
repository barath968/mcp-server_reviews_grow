"""Appending text to a Google Doc: link parsing, document policy, tab lookup and the write."""

import re
import threading
from collections.abc import Iterator
from contextlib import closing
from typing import Any, Literal
from urllib.parse import parse_qs, urlsplit

from pydantic import BaseModel, Field

from . import auth
from .config import Settings, is_document_id
from .errors import ErrorCode, fail, map_google_error

_API = "Google Docs"
_PATH_PREFIX = r"/(?:a/[^/]+/)?document(?:/u/\d+)?/d/"
_PUBLISHED_RE = re.compile(_PATH_PREFIX + r"e/.*")
_DOCUMENT_RE = re.compile(_PATH_PREFIX + r"([A-Za-z0-9_-]+)(?:/.*)?")
# Google Docs removes these characters. Removing them first keeps the reported count correct.
_STRIPPED_RE = re.compile("[\x00-\x08\x0c-\x1f-]")

# Some agents call tools in parallel. Without this lock, two appends could read the document
# before either one writes, and end up on the same line.
_append_lock = threading.Lock()


class AppendResult(BaseModel):
    status: Literal["appended", "dry_run"] = Field(
        description='"appended", or "dry_run" if nothing was written.'
    )
    document_id: str
    document_title: str
    document_url: str
    characters_added: int = Field(
        description="Characters added, including a line break before the text if one was needed."
    )


def append_text(settings: Settings, *, document: str, text: str, tab_id: str) -> AppendResult:
    document_id, url_tab_id = parse_document_ref(document)
    text = _clean_text(text)
    wanted_tab = tab_id.strip() or url_tab_id
    if settings.allowed_doc_ids and document_id not in settings.allowed_doc_ids:
        fail(
            ErrorCode.DOC_NOT_ALLOWED,
            f"Document {document_id} is not on the server's allowlist. Nothing was written. "
            "Only the user can change ALLOWED_DOC_IDS.",
        )

    creds = auth.get_credentials(settings)
    with _append_lock, closing(auth.build_service("docs", "v1", creds)) as service:
        documents = service.documents()
        try:
            content = documents.get(documentId=document_id, includeTabsContent=True).execute(
                num_retries=0
            )
        except Exception as exc:
            raise map_google_error(exc, api=_API, is_write=False) from None

        tab = _find_tab(content.get("tabs", []), wanted_tab)
        inserted = text if _ends_with_empty_paragraph(tab) else "\n" + text
        result = AppendResult(
            status="dry_run" if settings.dry_run else "appended",
            document_id=document_id,
            document_title=content.get("title", ""),
            document_url=f"https://docs.google.com/document/d/{document_id}/edit",
            characters_added=len(inserted),
        )
        if settings.dry_run:
            return result

        location = {"tabId": tab["tabProperties"]["tabId"]}
        insert = {"insertText": {"text": inserted, "endOfSegmentLocation": location}}
        request = documents.batchUpdate(documentId=document_id, body={"requests": [insert]})
        try:
            # One attempt only: a blind retry could add the text twice.
            request.execute(num_retries=0)
        except Exception as exc:
            raise map_google_error(exc, api=_API, is_write=True) from None
        return result


def parse_document_ref(value: str) -> tuple[str, str]:
    """Return (document_id, tab_id) from a document ID or link. tab_id is "" if not given."""
    value = value.strip()
    if is_document_id(value):
        return value, ""
    if value.startswith("docs.google.com/"):
        value = "https://" + value
    try:
        url = urlsplit(value)
        is_google_docs = url.scheme in ("http", "https") and url.hostname == "docs.google.com"
    except ValueError:
        is_google_docs = False
    if is_google_docs:
        if _PUBLISHED_RE.fullmatch(url.path):
            fail(
                ErrorCode.INVALID_INPUT,
                "This is a published link, which does not contain the document's ID. Ask the user "
                "for the editing link, which ends in /edit.",
            )
        match = _DOCUMENT_RE.fullmatch(url.path)
        if match:
            return match[1], parse_qs(url.query).get("tab", [""])[0].strip()
    fail(
        ErrorCode.INVALID_INPUT,
        '"document" is not a Google Docs document ID or link. Use a link such as '
        "https://docs.google.com/document/d/DOCUMENT_ID/edit.",
    )


def _clean_text(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = _STRIPPED_RE.sub("", text)
    if not text.strip():
        fail(ErrorCode.INVALID_INPUT, "The text is blank. Provide the text to add.")
    if any("\ud800" <= char <= "\udfff" for char in text):
        fail(ErrorCode.INVALID_INPUT, "The text contains invalid Unicode characters.")
    return text


def _all_tabs(tabs: list[dict[str, Any]]) -> Iterator[dict[str, Any]]:
    for tab in tabs:
        yield tab
        yield from _all_tabs(tab.get("childTabs", []))


def _find_tab(tabs: list[dict[str, Any]], tab_id: str) -> dict[str, Any]:
    """Find a tab at any depth, or the first tab if no ID is given. Never substitute another."""
    for tab in _all_tabs(tabs):
        if not tab_id or tab["tabProperties"]["tabId"] == tab_id:
            return tab
    fail(
        ErrorCode.TAB_NOT_FOUND,
        "The document does not have the requested tab. Nothing was written. Ask the user for the "
        "tab's link, or leave out the tab to use the first one.",
    )


def _ends_with_empty_paragraph(tab: dict[str, Any]) -> bool:
    content = tab.get("documentTab", {}).get("body", {}).get("content", [])
    if not content:
        return True
    elements = content[-1].get("paragraph", {}).get("elements", [])
    return len(elements) == 1 and elements[0].get("textRun", {}).get("content") == "\n"
