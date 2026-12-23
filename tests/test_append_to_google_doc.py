import threading
import time

import pytest
from conftest import call_tool, error_text, google_error

from workspace_actions_mcp.docs_client import parse_document_ref

DOC = "1AbC_d-9"
URL = f"https://docs.google.com/document/d/{DOC}/edit"


class FakeDoc:
    """A document that applies inserts, so a later call sees the result of an earlier one.

    `tabs` maps a tab ID to its text. The tab "t.child" is nested two levels below "t.0".
    """

    def __init__(self):
        self.tabs = {"t.0": "\n"}
        self.last_elements = None  # Replaces the content of the last paragraph.

    def _tab(self, tab_id):
        content = [
            {"paragraph": {"elements": [{"textRun": {"content": text}}]}}
            for text in self.tabs[tab_id].splitlines(keepends=True)
        ]
        if self.last_elements:
            content[-1] = {"paragraph": {"elements": self.last_elements}}
        return {
            "tabProperties": {"tabId": tab_id},
            "documentTab": {"body": {"content": [{"sectionBreak": {}}, *content]}},
        }

    def __call__(self, call):
        if call.method == "GET":
            assert f"/documents/{DOC}?" in call.uri
            assert "includeTabsContent=true" in call.uri
            top = [self._tab(tab_id) for tab_id in self.tabs if tab_id != "t.child"]
            if "t.child" in self.tabs:
                middle = {"tabProperties": {"tabId": "t.mid"}, "childTabs": [self._tab("t.child")]}
                top[0]["childTabs"] = [middle]
            return 200, {"title": "Notes", "tabs": top}

        assert f"/documents/{DOC}:batchUpdate" in call.uri
        (request,) = call.body["requests"]
        assert set(request) == {"insertText"}
        insert = request["insertText"]
        assert set(insert) == {"text", "endOfSegmentLocation"}
        tab_id = insert["endOfSegmentLocation"]["tabId"]
        self.tabs[tab_id] = self.tabs[tab_id][:-1] + insert["text"] + "\n"
        return 200, {"documentId": DOC}


@pytest.fixture
def doc(google):
    google.responder = FakeDoc()
    return google.responder


def append(text="Hello", document=DOC, tab_id=None, **settings):
    arguments = {"document": document, "text": text}
    if tab_id is not None:
        arguments["tab_id"] = tab_id
    return call_tool("append_to_google_doc", arguments, **settings)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (DOC, (DOC, "")),
        (f"  {URL} ", (DOC, "")),
        (f"{URL}?tab=t.abc#heading=h.x", (DOC, "t.abc")),
        (f"https://docs.google.com/document/u/1/d/{DOC}/edit", (DOC, "")),
        (f"https://docs.google.com/a/example.com/document/d/{DOC}/edit", (DOC, "")),
        (f"https://docs.google.com/document/d/{DOC}", (DOC, "")),
        (f"docs.google.com/document/d/{DOC}/edit", (DOC, "")),
    ],
)
def test_document_references(value, expected):
    assert parse_document_ref(value) == expected


@pytest.mark.parametrize(
    "value",
    [
        "",
        "my notes",
        f"https://docs.google.com/document/d/e/{DOC}/pub",
        f"https://docs.google.com/document/u/0/d/e/{DOC}/pub",
        f"https://docs.google.com/spreadsheets/d/{DOC}/edit",
        f"https://drive.google.com/file/d/{DOC}/view",
        f"https://docs.google.com.evil.com/document/d/{DOC}/edit",
        f"https://docs.google.com@evil.com/document/d/{DOC}/edit",
        f"https://evil.com/?u=https://docs.google.com/document/d/{DOC}/edit",
        f"ftp://docs.google.com/document/d/{DOC}/edit",
        "https://docs.google.com/document/d/",
        "https://[bad/document/d/x",
    ],
)
def test_bad_document_references(google, value):
    text = error_text(append(document=value))
    assert "INVALID_INPUT: " in text
    assert ("published link" in text) == ("/d/e/" in value)
    assert not google.calls


@pytest.mark.parametrize("document", [DOC, URL])
def test_two_appends_make_two_lines(doc, document):
    doc.tabs["t.0"] = "Existing\n"
    first = append("नमस्ते 🎉", document)
    append("second", document)
    assert doc.tabs["t.0"] == "Existing\nनमस्ते 🎉\nsecond\n"
    assert first.structured_content == {
        "status": "appended",
        "document_id": DOC,
        "document_title": "Notes",
        "document_url": URL,
        "characters_added": len("\nनमस्ते 🎉"),
    }


def test_empty_doc_gets_no_blank_first_line(doc):
    assert append("first").structured_content["characters_added"] == 5
    append("second")
    assert doc.tabs["t.0"] == "first\nsecond\n"


def test_trailing_empty_paragraph_is_used(doc):
    doc.tabs["t.0"] = "Existing\n\n"
    append("new")
    assert doc.tabs["t.0"] == "Existing\nnew\n"


def test_last_paragraph_with_an_image_is_not_empty(doc):
    image = {"inlineObjectElement": {"inlineObjectId": "x"}}
    doc.last_elements = [image, {"textRun": {"content": "\n"}}]
    assert append("new").structured_content["characters_added"] == 4


def test_text_is_cleaned_before_counting(doc):
    result = append("a\r\nb\rc\x00\x1f\td")
    assert doc.tabs["t.0"] == "a\nb\nc\td\n"
    assert result.structured_content["characters_added"] == len("a\nb\nc\td")


@pytest.mark.parametrize("text", ["", "  \n", "\x00", "\r"])
def test_blank_text_is_rejected(google, text):
    assert "INVALID_INPUT: " in error_text(append(text))
    assert not google.calls


@pytest.mark.parametrize(
    ("document", "tab_id", "expected"),
    [
        (URL, None, "t.0"),
        (URL, "", "t.0"),
        (f"{URL}?tab=t.1", None, "t.1"),
        (f"{URL}?tab=t.1", "t.child", "t.child"),
        (f"{URL}?tab=t.child", "", "t.child"),
    ],
)
def test_tab_choice(doc, document, tab_id, expected):
    doc.tabs = {"t.0": "\n", "t.1": "\n", "t.child": "\n"}
    append("x", document, tab_id)
    assert [name for name, text in doc.tabs.items() if text == "x\n"] == [expected]


def test_unknown_tab_never_falls_back(google, doc):
    assert "TAB_NOT_FOUND: " in error_text(append(tab_id="t.missing"))
    assert "TAB_NOT_FOUND: " in error_text(append(document=f"{URL}?tab=t.missing"))
    assert not google.writes


def test_allowlist(google, doc):
    assert not append(allowed_doc_ids=f"other,{DOC}").is_error
    google.calls.clear()
    for document in (DOC, URL):
        assert "DOC_NOT_ALLOWED: " in error_text(append(document=document, allowed_doc_ids="other"))
    assert not google.calls


def test_dry_run_reads_but_does_not_write(google, doc):
    doc.tabs["t.0"] = "Existing\n"
    result = append("new", dry_run=True).structured_content
    assert result["status"] == "dry_run"
    assert result["document_title"] == "Notes"
    assert result["characters_added"] == 4
    assert [call.method for call in google.calls] == ["GET"]


def test_parallel_appends_stay_on_separate_lines(google, doc):
    def slow_read(call):
        reply = doc(call)
        if call.method == "GET":
            time.sleep(0.05)
        return reply

    google.responder = slow_read
    threads = [threading.Thread(target=append, args=(f"line{n}",)) for n in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(doc.tabs["t.0"].splitlines()) == ["line0", "line1", "line2", "line3"]


@pytest.mark.parametrize("behaviour", ["hang_up", "never_reply", "partial_reply"])
def test_lost_reply_is_uncertain_and_written_only_once(local_google, behaviour):
    local_google.write_behaviour = behaviour
    local_google.read_reply = {"title": "N", "tabs": [{"tabProperties": {"tabId": "t.0"}}]}
    assert "DELIVERY_UNCERTAIN: " in error_text(append())
    assert local_google.requests == ["GET", "POST"]


@pytest.mark.parametrize(
    ("status", "reason", "expected"),
    [
        (400, "failedPrecondition", "Word document"),
        (403, "forbidden", "PERMISSION_DENIED: "),
        (404, "notFound", "DOC_NOT_FOUND: "),
        (429, None, "RATE_LIMITED: "),
        (500, None, "Nothing was sent or changed"),
        (504, None, "UPSTREAM_ERROR: "),
    ],
)
def test_errors_while_reading(google, status, reason, expected):
    google.responder = lambda call: (status, google_error(reason))
    assert expected in error_text(append())
    assert not google.writes


def test_timeout_while_reading_is_not_uncertain(google):
    google.responder = lambda call: TimeoutError()
    text = error_text(append())
    assert "UPSTREAM_ERROR: " in text
    assert "Nothing was sent or changed" in text


def test_view_only_user_gets_permission_denied(google, doc):
    google.responder = lambda call: (
        doc(call) if call.method == "GET" else (403, google_error("forbidden"))
    )
    assert not append(dry_run=True).is_error
    assert "edit access" in error_text(append())
