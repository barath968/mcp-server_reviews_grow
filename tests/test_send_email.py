import base64
import email
import logging
import ssl
from email import policy

import httplib2
import pytest
from conftest import call_tool, error_text, google_error

from workspace_actions_mcp.gmail_client import html_to_text

HINDI = "नमस्ते दुनिया 🎉"


def send(**changes):
    settings = changes.pop("settings", {})
    arguments = {"to": ["ana@example.com"], "subject": "Hi", "body": "Hello", **changes}
    return call_tool("send_email", arguments, **settings)


def sent_message(google):
    assert len(google.writes) == 1
    call = google.writes[0]
    assert call.uri.startswith("https://gmail.googleapis.com/gmail/v1/users/me/messages/send")
    raw = base64.urlsafe_b64decode(call.body["raw"])
    return email.message_from_bytes(raw, policy=policy.default)


@pytest.fixture
def gmail(google):
    google.responder = lambda call: (200, {"id": "m1", "threadId": "t1"})
    return google


def test_plain_text_with_cc_and_bcc(gmail):
    result = send(subject=HINDI, body=HINDI, cc=["b@example.com"], bcc=["c@example.com"])
    assert result.structured_content == {
        "status": "sent",
        "message_id": "m1",
        "thread_id": "t1",
        "recipient_count": 3,
    }
    assert '"m1"' in result.content[0].text
    message = sent_message(gmail)
    assert message["To"] == "ana@example.com"
    assert message["Cc"] == "b@example.com"
    assert message["Bcc"] == "c@example.com"
    assert message["From"] is None
    assert message["Subject"] == HINDI
    assert message.get_content_type() == "text/plain"
    assert message.get_content().strip() == HINDI


def test_html_has_a_plain_text_alternative(gmail):
    send(body=f"<style>p {{}}</style><p>{HINDI}</p><p>Two</p>", is_html=True)
    message = sent_message(gmail)
    assert message.get_content_type() == "multipart/alternative"
    plain, html = message.iter_parts()
    assert plain.get_content().splitlines() == [HINDI, "Two"]
    assert f"<p>{HINDI}</p>" in html.get_content()


def test_html_to_text():
    assert html_to_text("<b>a</b> &amp;\n b<br>c<script>x()</script><li>d") == "a & b\nc\nd"
    assert "HTML format" in html_to_text('<img src="x.png">')


def test_many_long_addresses_survive_header_folding(gmail):
    to = [f"{'a' * 50}{n}@{'sub.' * 12}example.com" for n in range(10)]
    send(to=to)
    assert [a.addr_spec for a in sent_message(gmail)["To"].addresses] == to


@pytest.mark.parametrize(
    "address",
    [
        "",
        "ana",
        "ana@localhost",
        "Ana <ana@example.com>",
        "ana@example.com,evil@other.com",
        "ana@example.com;evil@other.com",
        "ana@example.com evil@other.com",
        "ana@example.com\nBcc: evil@other.com",
        "ana@example.com\n",
        '"a b"@example.com',
        "=?utf-8?q?evil=40other.com=2C?=@example.com",
        "аna@example.com",  # Cyrillic first letter
        "ana@exämple.com",
        "ana@example..com",
        ".ana@example.com",
    ],
)
@pytest.mark.parametrize("field", ["to", "cc", "bcc"])
def test_bad_addresses_are_rejected(gmail, field, address):
    assert "INVALID_INPUT: " in error_text(send(**{field: [address]}))
    assert not gmail.calls


@pytest.mark.parametrize(
    "changes",
    [
        {"to": []},
        {"subject": "  "},
        {"subject": "a\nb"},
        {"subject": "a\r\nBcc: evil@other.com"},
        {"subject": "a b"},
        {"subject": "a\x85b"},
        {"subject": "a\x00b"},
        {"body": " \n "},
    ],
)
def test_bad_fields_are_rejected(gmail, changes):
    assert "INVALID_INPUT: " in error_text(send(**changes))
    assert not gmail.calls


def test_spaces_around_an_address_are_trimmed(gmail):
    send(to=[" ana@example.com "])
    assert sent_message(gmail)["To"] == "ana@example.com"


def test_duplicates_are_removed_before_counting(gmail):
    result = send(
        to=["ana@example.com", "ANA@example.com"],
        cc=["ana@example.com", "b@example.com"],
        settings={"max_recipients": 2},
    )
    assert result.structured_content["recipient_count"] == 2
    message = sent_message(gmail)
    assert (message["To"], message["Cc"]) == ("ana@example.com", "b@example.com")


def test_max_recipients_counts_every_field(gmail):
    result = send(cc=["b@example.com"], bcc=["c@example.com"], settings={"max_recipients": 2})
    assert "RECIPIENT_NOT_ALLOWED: " in error_text(result)
    assert not gmail.calls


ALLOWLIST = {"allowed_recipients": "Boss@Other.com, @Example.com"}


def test_allowlist_accepts_listed_addresses_and_domains(gmail):
    assert not send(cc=["BOSS@other.com", "x@EXAMPLE.com"], settings=ALLOWLIST).is_error


@pytest.mark.parametrize(
    "address", ["x@other.com", "x@sub.example.com", "x@notexample.com", "x@example.com.evil.com"]
)
@pytest.mark.parametrize("field", ["to", "cc", "bcc"])
def test_allowlist_blocks_the_whole_email(gmail, field, address):
    result = send(**{field: ["ok@example.com", address]}, settings=ALLOWLIST)
    text = error_text(result)
    assert f"RECIPIENT_NOT_ALLOWED: {address} " in text
    assert "boss" not in text.lower()
    assert not gmail.calls


def test_dry_run_sends_nothing(gmail):
    result = send(settings={"dry_run": True})
    assert result.structured_content == {
        "status": "dry_run",
        "message_id": None,
        "thread_id": None,
        "recipient_count": 1,
    }
    assert not gmail.calls


@pytest.mark.parametrize("behaviour", ["hang_up", "never_reply", "partial_reply"])
def test_lost_reply_is_uncertain_and_sent_only_once(local_google, behaviour):
    local_google.write_behaviour = behaviour
    text = error_text(send())
    assert "DELIVERY_UNCERTAIN: " in text
    assert "Sent folder" in text
    assert local_google.requests == ["POST"]


@pytest.mark.parametrize(
    ("status", "payload", "expected"),
    [
        (400, google_error("invalidArgument"), "UPSTREAM_ERROR: "),
        (401, google_error("authError"), "AUTH_REQUIRED: "),
        (403, google_error("accessNotConfigured"), "API_NOT_ENABLED: "),
        (403, google_error("SERVICE_DISABLED", style="details"), "API_NOT_ENABLED: "),
        (403, google_error("userRateLimitExceeded"), "RATE_LIMITED: "),
        (429, google_error(), "RATE_LIMITED: "),
        (403, google_error("insufficientPermissions"), "PERMISSION_DENIED: A required"),
        (
            403,
            google_error("ACCESS_TOKEN_SCOPE_INSUFFICIENT", style="details"),
            "PERMISSION_DENIED: A required",
        ),
        (403, google_error("forbidden"), "PERMISSION_DENIED: Gmail refused"),
        (404, google_error("notFound"), "UPSTREAM_ERROR: "),
        (500, google_error("backendError"), "before trying again"),
        (503, b"<html>not json</html>", "UPSTREAM_ERROR: "),
        (504, b"", "DELIVERY_UNCERTAIN: "),
        (200, b"not json", "DELIVERY_UNCERTAIN: "),
    ],
)
def test_google_errors(google, status, payload, expected):
    google.responder = lambda call: (status, payload)
    text = error_text(send())
    assert expected in text
    assert "SECRET" not in text
    assert len(google.writes) == 1


@pytest.mark.parametrize(
    "failure",
    [
        httplib2.ServerNotFoundError("x"),
        ConnectionRefusedError(),
        ssl.SSLCertVerificationError("x"),
    ],
)
def test_failure_to_connect_is_not_uncertain(google, failure):
    google.responder = lambda call: failure
    text = error_text(send())
    assert "UPSTREAM_ERROR: " in text
    assert "Nothing was sent" in text


def test_logs_and_unexpected_errors_hide_content(gmail, monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    assert not send(subject="SECRET subject", body="SECRET body").is_error
    assert "tool=send_email outcome=ok" in caplog.text
    assert "recipients=1" in caplog.text

    def crash(*args):
        raise RuntimeError("SECRET body")

    monkeypatch.setattr("workspace_actions_mcp.gmail_client.build_message", crash)
    text = error_text(send())
    assert "UPSTREAM_ERROR: " in text
    assert "RuntimeError" in caplog.text
    assert "SECRET" not in text + caplog.text
