# Architecture: Workspace Actions MCP Server

This document says **how** to build the server described in [problemstatement.md](problemstatement.md), which remains the source of truth for **what** to build. If the two disagree, the problem statement wins, except for the points listed in [section 14](#14-decisions-to-confirm), which need a decision.

Facts marked **[verified]** were checked by running code against `mcp` 2.3.0, `google-api-python-client` 2.204.1, `httplib2` 0.32.1 and `pydantic-settings` 2.16.4 on Windows with Python 3.13. No Google API was called.

**Contents:** [1 Overview](#1-overview) · [2 Principles](#2-design-principles) · [3 Modules](#3-modules) · [4 Configuration](#4-configuration) · [5 Server](#5-server-and-tool-definitions) · [6 Transports](#6-transports) · [7 Google auth](#7-google-authentication) · [8 Google HTTP](#8-google-http-layer-and-the-single-attempt-rule) · [9 send_email](#9-send_email) · [10 append_to_google_doc](#10-append_to_google_doc) · [11 Errors](#11-error-handling) · [12 Security, logging, concurrency](#12-security-logging-and-concurrency) · [13 Testing and build order](#13-testing-and-build-order) · [14 Decisions to confirm](#14-decisions-to-confirm)

---

## 1. Overview

One Python process exposes two tools, `send_email` and `append_to_google_doc`, to any MCP client. It runs on the user's machine, acts as one Google user, and keeps no state between calls.

```mermaid
flowchart TB
    subgraph clients["MCP clients (the server cannot tell them apart)"]
        A["Cursor, Antigravity,<br/>Claude Desktop, Claude Code"]
        B["Custom agent,<br/>OpenAI Agents SDK"]
        C["ChatGPT,<br/>Responses API"]
    end
    T["tunnel-client<br/>(runs locally)"]
    subgraph proc["Server process"]
        STDIO["stdio transport"]
        HTTP["http_app.py<br/>token check + Host check"]
        S["server.py<br/>two tools"]
        G["gmail_client.py"]
        D["docs_client.py"]
        AU["auth.py"]
    end
    TOK[("token.json")]
    GM["Gmail API"]
    GD["Google Docs API"]

    A --> STDIO
    B --> STDIO
    B -- "127.0.0.1:8765 + bearer token" --> HTTP
    C --> T --> STDIO
    STDIO --> S
    HTTP --> S
    S --> G --> AU
    S --> D --> AU
    AU <--> TOK
    G --> GM
    D --> GD
```

There are three trust boundaries:

| Boundary | Threat | Control |
|---|---|---|
| Agent to server | Tool arguments may come from hidden instructions in a web page or file | Validation, allowlists and limits, enforced in server code |
| Local network or browser to HTTP mode | Another process or a malicious web page calls the server | Loopback bind, bearer token, Host and Origin checks |
| Server to Google | Stolen token; duplicate delivery | Two scopes only, protected token file, single-attempt writes |

## 2. Design principles

1. **Client-agnostic.** No code reads the client's name, version or model. Both transports serve the object returned by the same `create_server()` function.
2. **Check before acting.** The order is always validate, then allowlist, then credentials, then dry run, then Google. Nothing reaches Google until the earlier steps pass.
3. **At most once.** A write is attempted once. An unknown outcome is reported as unknown.
4. **Fail closed.** Invalid configuration stops startup. In particular, a malformed allowlist must never be treated as "no restriction".
5. **Never block on a human.** Only the `auth` command may open a browser or prompt.
6. **Tools only.** The server relies on no prompts, resources, sampling or elicitation.

## 3. Modules

The project root is this folder, using the layout from the problem statement.

| File | Responsibility | Must not |
|---|---|---|
| `__main__.py` | Parse the command line, set up logging, load settings, choose `auth`, stdio or HTTP | Contain tool logic |
| `config.py` | `Settings` class: load, parse and validate | Call Google |
| `server.py` | `create_server(settings)`; tool names, descriptions, schemas, annotations, result models | Know which transport is in use |
| `http_app.py` | `create_http_app(server, settings)`; bearer-token wrapper | Define tools |
| `auth.py` | Interactive login, token load, refresh and save; builds Google service objects | Open a browser outside `run_auth_flow` |
| `gmail_client.py` | Email validation, recipient policy, message building, send | Read mail or the user's profile |
| `docs_client.py` | Link parsing, document policy, tab lookup, append | Calculate character indexes |
| `errors.py` | Error codes, and mapping from Google exceptions to them | Include email or document content in messages |

Dependencies point one way: `__main__` → `http_app`, `server` → `gmail_client`, `docs_client` → `auth` → `config`, `errors`. `server.py` never imports `http_app.py`.

### Main interfaces

```python
# config.py
def load_settings() -> Settings: ...

# server.py
def create_server(settings: Settings) -> MCPServer: ...

# http_app.py
def create_http_app(server: MCPServer, settings: Settings) -> ASGIApp: ...

# auth.py
def run_auth_flow(settings: Settings) -> None: ...              # interactive, CLI only
def get_credentials(settings: Settings) -> Credentials: ...     # raises AUTH_REQUIRED
def build_service(name: str, version: str, creds: Credentials) -> Resource: ...

# gmail_client.py
def send_email(settings, *, to, subject, body, cc, bcc, is_html) -> SendEmailResult: ...

# docs_client.py
def parse_document_ref(value: str) -> tuple[str, str]: ...      # (document_id, tab_id or "")
def append_text(settings, *, document, text, tab_id) -> AppendResult: ...

# errors.py
def fail(code: ErrorCode, message: str) -> NoReturn: ...        # raises ToolError("CODE: message")
def map_google_error(exc: Exception, *, api: str, is_write: bool) -> ToolError: ...
```

`settings` is passed as an argument rather than held as a global, so tests can build servers with different settings side by side.

To avoid a circular import, define each result model in the client module that returns it, and import it into `server.py`.

### Command line

| Command | Behaviour | Exit code |
|---|---|---|
| `workspace-actions-mcp` | Serve over stdio | 0 when the client disconnects |
| `workspace-actions-mcp --transport http` | Serve at `http://127.0.0.1:8765/mcp` | 2 on bad configuration |
| `workspace-actions-mcp auth` | One-time Google login | 0 on success, 1 on failure |

Use `argparse`. Configuration errors go to stderr as one readable line per field.

The console script lives in the project's virtual environment, so it is usually not on `PATH`. The README and the `AUTH_REQUIRED` message should show the form that works from the project folder: `uv run workspace-actions-mcp auth`.

## 4. Configuration

`Settings` is a `pydantic_settings.BaseSettings` class covering every variable in section 7 of the problem statement.

```python
class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=PROJECT_ROOT / ".env",   # fixed location, not the current directory
        env_file_encoding="utf-8",
        env_ignore_empty=True,            # VAR="" counts as not set
        extra="ignore",
        hide_input_in_errors=True,        # a bad token must not be echoed in an error
    )
    allowed_recipients: Annotated[list[str], NoDecode] = []
    mcp_auth_token: SecretStr | None = None
    ...
```

| Detail | Why |
|---|---|
| Find `.env` from the package location (`Path(__file__).resolve().parents[2]`) | Clients start the server from unpredictable folders, and a `.env` in someone else's folder must not be picked up |
| `NoDecode` plus a `mode="before"` validator on list fields | By default `pydantic-settings` parses list variables as JSON and would reject `a@b.com,@c.com` **[verified]** |
| `" , "` is an error, not an empty list | Otherwise a typo would silently remove the restriction **[verified]** |
| Validate each allowlist entry | Recipients must be an address or `@domain`; document entries must be bare IDs. A pasted document URL gets an error saying to use the ID |
| `MAX_RECIPIENTS` at least 1; port 1 to 65535 | Fail at startup, not on the first call |
| Expand `~` in paths | The defaults use it |
| Check `MCP_AUTH_TOKEN` only in HTTP mode | stdio does not need it |

At startup, log one stderr line with the transport, dry-run state, and the **number** of entries in each allowlist. This makes a misspelled variable name easy to spot.

**stdio clients pass few environment variables.** The Python SDK's stdio client passes only a short default list (such as `PATH` and `USERPROFILE`) plus its `env` block **[verified]**. Variables set in the user's shell may therefore never arrive. The README should tell users to use the `env` block or `.env`.

## 5. Server and tool definitions

```python
def create_server(settings: Settings) -> MCPServer:
    server = MCPServer("workspace-actions", version=__version__)

    @server.tool(
        annotations=ToolAnnotations(
            read_only_hint=False, destructive_hint=True,
            idempotent_hint=False, open_world_hint=True,
        ),
    )
    def send_email(
        to: Annotated[list[str], Field(description="Recipient addresses, e.g. ['ana@example.com']. At least one.")],
        subject: Annotated[str, Field(description="Subject line. One line, not blank.")],
        body: Annotated[str, Field(description="Message body. Plain text unless is_html is true.")],
        cc: Annotated[list[str], Field(description="Cc addresses. Use [] for none.")] = [],
        bcc: Annotated[list[str], Field(description="Bcc addresses. Use [] for none.")] = [],
        is_html: Annotated[bool, Field(description="Set true if body is HTML.")] = False,
    ) -> SendEmailResult:
        """Sends a real email immediately from the user's own Gmail account. ..."""
        with tool_errors("send_email"):
            return gmail_client.send_email(settings, to=to, ...)
```

- Tools are plain `def` functions. The SDK runs them in worker threads, so blocking Google calls do not stall the server **[verified]**.
- Returning a Pydantic model produces both structured output and readable JSON text **[verified]**.
- These parameter types produce input schemas without `anyOf` or `null` **[verified]**. `message_id` and `thread_id` are nullable, so `anyOf` does appear in the *output* schema. The acceptance criterion covers input schemas only.
- `tool_errors` is a small context manager in `errors.py`. It lets `ToolError` through and turns any other exception into `UPSTREAM_ERROR` (see section 11).

### Tool descriptions

The description is the only guidance every agent is sure to receive, so it carries the safety rules.

**`send_email`**
> Sends a real email immediately from the user's own Gmail account. It cannot be undone. Confirm the recipients and content with the user first. Attachments are not supported. If the result contains DELIVERY_UNCERTAIN, do not call again: ask the user to check their Sent folder. A status of "dry_run" means nothing was sent.

**`append_to_google_doc`**
> Adds plain text to the end of an existing Google Doc immediately. Confirm the document and text with the user first. It cannot create, read or format documents, and Markdown is not converted. If the result contains DELIVERY_UNCERTAIN, do not call again: ask the user to check the document. A status of "dry_run" means nothing was written.

Saying that attachments are unsupported matters because the SDK **silently ignores unknown arguments** **[verified]**. An agent that invents an `attachments` argument would otherwise get a success result for an email without the file.

## 6. Transports

### 6.1 stdio

`server.run("stdio")`. All logging goes to stderr, configured before `MCPServer` is created. The SDK redirects stray output while serving, but in testing a buffered `print()` still reached stdout at shutdown **[verified]**. The rule is therefore no `print()` anywhere except in the `auth` command; enforce it with Ruff's `T20` rule or a simple test.

### 6.2 Streamable HTTP

```mermaid
flowchart LR
    R["Request"] --> U["uvicorn<br/>127.0.0.1 only"]
    U --> B{"Bearer token<br/>correct?"}
    B -- no --> E1["401"]
    B -- yes --> H{"Host and Origin<br/>allowed?"}
    H -- "bad Host" --> E2["421"]
    H -- "bad Origin" --> E3["403"]
    H -- yes --> M["MCP handler"]
```

```python
LOCAL_HOSTS = ["127.0.0.1:*", "localhost:*", "[::1]:*"]
LOCAL_ORIGINS = ["http://127.0.0.1:*", "http://localhost:*", "http://[::1]:*"]

def create_http_app(server, settings):
    app = server.streamable_http_app(
        stateless_http=True,
        json_response=True,
        transport_security=TransportSecuritySettings(
            allowed_hosts=LOCAL_HOSTS + settings.mcp_allowed_hosts,
            allowed_origins=LOCAL_ORIGINS,
        ),
    )
    return BearerTokenMiddleware(app, settings.mcp_auth_token.get_secret_value())

class BearerTokenMiddleware:
    def __init__(self, app, token):
        self.app = app
        self.expected = b"Bearer " + token.encode()

    async def __call__(self, scope, receive, send):
        if scope["type"] == "lifespan":          # starts the SDK session manager
            return await self.app(scope, receive, send)
        if scope["type"] != "http":
            return
        values = [v for k, v in scope["headers"] if k == b"authorization"]
        if len(values) != 1 or not hmac.compare_digest(values[0], self.expected):
            return await send_401(send)
        await self.app(scope, receive, send)
```

This pattern was tested with the SDK client: a valid token works, a missing or wrong token gets 401, an unknown Host gets 421, and an added hostname gets 200 **[verified]**.

Points that are easy to get wrong:

- **Pass `lifespan` events through.** Blocking them stops the session manager from starting, and every request fails.
- **Passing `transport_security` replaces the SDK's localhost defaults.** They must be listed again alongside `MCP_ALLOWED_HOSTS`.
- **Host matching is exact.** Use `mcp.example.com` for a proxy on port 443, and `mcp.example.com:8443` or `mcp.example.com:*` if the port appears in the header.
- **Compare bytes.** `hmac.compare_digest` raises an error on non-ASCII strings.
- **Run uvicorn with `host="127.0.0.1"` hard-coded** and `log_config=None`, so it uses the project's stderr logging. There is deliberately no setting for the host.
- **On Vercel there is no uvicorn.** `serverless.py` builds the same app for Vercel's Python runtime, which serves it over HTTPS. Because the runtime may not send ASGI lifespan events, that app starts a fresh SDK session manager around each request; this is safe because the server is stateless (see [deployment-plan.md](deployment-plan.md)).
- **`GET /healthz` is answered before the token and Host checks**, for uptime checks on a hosted deployment. It returns only `{"status": "ok"}`, never configuration or account details.
- The 401 may carry a plain `WWW-Authenticate: Bearer` header, but no OAuth metadata.

At startup in HTTP mode, log a warning for each empty allowlist.

### 6.3 Protocol versions

The SDK negotiates the version. A `2025-06-18` client could connect and call a tool over HTTP, and connect and call over stdio **[verified]**. The server also advertises empty `prompts` and `resources` capabilities by default. This is harmless and needs no workaround.

## 7. Google authentication

### 7.1 Login (`workspace-actions-mcp auth`)

```mermaid
sequenceDiagram
    actor U as User
    participant C as auth command
    participant G as Google
    participant F as token.json
    U->>C: run auth
    C->>F: load existing token
    alt token works and has both scopes
        C-->>U: Already signed in
    else missing, revoked or incomplete
        C->>U: open browser
        U->>G: approve both scopes
        G-->>C: authorization code on a localhost port
        C->>G: exchange code
        C->>C: check both scopes were granted
        C->>F: save atomically, mode 0600
        C-->>U: Signed in
    end
```

Use `InstalledAppFlow.from_client_secrets_file(...)` and `run_local_server(port=0, prompt="consent")`.

- `port=0` picks any free port.
- `prompt="consent"` makes Google return a refresh token even if the user approved the app before. Without a refresh token the saved file cannot be loaded.
- **Check the granted scopes before saving.** Google lets users untick individual permissions. `Credentials.to_json()` stores the *requested* scopes, not the granted ones, so this cannot be detected later from the file. Compare `creds.granted_scopes` with the two required scopes, and if one is missing, exit with a message naming the box to tick. OAuthlib may raise its own scope-changed warning as an exception at this point; handle it the same way.
- If `credentials.json` is missing, print its expected path and the README section to follow.

### 7.2 Loading and refreshing in the server

`get_credentials` runs on every tool call, so a new login takes effect without restarting the server.

1. Read `token.json`. If it is missing or malformed, raise `AUTH_REQUIRED`.
2. If the access token is still valid, return it.
3. Otherwise take a process-wide lock, read the file again (another thread may have refreshed it), refresh, and save.
4. A `RefreshError` means the token was revoked or has expired: raise `AUTH_REQUIRED`. A network failure means nothing was attempted: raise `UPSTREAM_ERROR`.

**Saving the file.** Write to a temporary file in the same folder, set mode `0600`, then call `os.replace`. Several clients may each run their own copy of the server against the same token file, so a reader must never see half a file. If the save fails, for example because Windows has the file locked, log a warning and continue with the refreshed token in memory.

On Windows, `0600` has no real effect. Protection comes from the user-profile folder's permissions, and the README should say so.

### 7.3 Two separate credentials

The Google token lives only in `auth.py` and the Google service object. `MCP_AUTH_TOKEN` is used only in `http_app.py`. No function receives both, apart from `Settings`, which holds the MCP token, the Google token's *path*, and, on Vercel, `GOOGLE_TOKEN_JSON`. Only `auth.seed_token_from_env` reads that value; it writes it to the token path at startup and never logs it.

## 8. Google HTTP layer and the single-attempt rule

This is the most important implementation detail in the project.

**Setting `num_retries=0` is not enough to prevent duplicates.** The Google client uses `httplib2`. When a server accepts a request and then closes the connection without replying, `httplib2` sends the request again by itself. In a test with a local server, one `execute(num_retries=0)` call produced **two POSTs** **[verified]**. For Gmail, that could mean two emails.

The fix is to turn that condition into a normal connection error, which `httplib2` does not retry:

```python
class _NoResendConnection(httplib2.HTTPSConnectionWithTimeout):
    def getresponse(self):
        try:
            return super().getresponse()
        except (http.client.BadStatusLine, http.client.ResponseNotReady) as exc:
            raise ConnectionResetError("connection closed before a response") from exc

class _SingleAttemptHttp(httplib2.Http):
    def request(self, uri, method="GET", body=None, headers=None,
                redirections=httplib2.DEFAULT_MAX_REDIRECTS, connection_type=None):
        return super().request(uri, method, body, headers, redirections,
                               connection_type or _NoResendConnection)

def build_service(name, version, creds):
    http = AuthorizedHttp(creds, http=_SingleAttemptHttp(timeout=30))
    return build(name, version, http=http, cache_discovery=False)
```

The same approach reduced the test to one attempt, using the plain-HTTP connection class **[verified]**. The regression test should do the same against a local socket server, because a mocked `execute()` cannot detect this bug.

Other rules for this layer:

- **Build a new service for each call.** `httplib2.Http` is not thread-safe. Building uses API descriptions bundled with the package, so it needs no network **[verified]**.
- **Call `execute(num_retries=0)` explicitly** on writes.
- **A 401 may cause a token refresh and resend** (up to twice by default). This is safe, because a 401 means Google rejected the earlier request.
- **The 30-second timeout applies to each network operation, not the whole call.** A slow append (refresh, read, write) can exceed 60 seconds. Clients with short tool timeouts may give up while the server is still working.
- **Cancelling a call does not stop it.** A worker thread already talking to Google will finish. Clients should treat their own timeout like `DELIVERY_UNCERTAIN`; put this in the README's agent rules.

## 9. `send_email`

```mermaid
flowchart TD
    A["Validate fields"] -- fail --> X1["INVALID_INPUT"]
    A --> B["Remove duplicate recipients"]
    B --> C{"Within MAX_RECIPIENTS<br/>and allowlist?"}
    C -- no --> X2["RECIPIENT_NOT_ALLOWED"]
    C -- yes --> D["Load credentials"]
    D -- fail --> X3["AUTH_REQUIRED"]
    D --> E["Build message"]
    E --> F{"DRY_RUN?"}
    F -- yes --> G["status: dry_run"]
    F -- no --> H["messages.send, once"]
    H -- ok --> I["status: sent"]
    H -- "no response" --> X4["DELIVERY_UNCERTAIN"]
    H -- "error response" --> X5["Mapped error"]
```

### Validation

| Input | Rule |
|---|---|
| Addresses | Trim spaces, then full-match a strict ASCII `local@domain` pattern. Reject display names (`Ana <a@b.com>`), commas, semicolons, spaces and control characters |
| Subject | Not blank, no line breaks (including Unicode ones) or control characters |
| Body | Not blank |

The strict address pattern is a security control. If the validator and Gmail read a value such as `ok@allowed.com,evil@other.com` differently, the allowlist could be bypassed.

### Recipient policy

- Combine `to`, `cc` and `bcc`, remove duplicates ignoring case (keeping the first place an address appears), then apply `MAX_RECIPIENTS`. `recipient_count` is this unique count.
- An `@example.com` entry matches exactly that domain. It does not match `sub.example.com` or `notexample.com`.
- If **any** recipient is blocked, reject the whole email and send nothing. Name the blocked addresses in the error, but not the contents of the allowlist.

### Message

- Use `EmailMessage`, with no `From` header. Encode `message.as_bytes(policy=policy.SMTP)` with `base64.urlsafe_b64encode`. Hindi and emoji survived a round trip in the subject and body **[verified]**.
- Set `Bcc` as a normal header. Gmail reads recipients from the raw message, and `as_bytes` keeps the header **[verified]**. The manual check in phase 3 should confirm that other recipients cannot see it.
- For HTML, call `set_content(plain_text)` first and then `add_alternative(html, subtype="html")`. Derive the plain text with the standard library's `html.parser`, skipping `<script>` and `<style>`. If nothing is left (for example, an image-only email), use a short fallback sentence.

## 10. `append_to_google_doc`

```mermaid
sequenceDiagram
    participant A as Agent
    participant S as docs_client
    participant G as Docs API
    A->>S: document, text, tab_id
    S->>S: parse link, clean text, check ALLOWED_DOC_IDS
    S->>S: load credentials
    S->>G: documents.get(includeTabsContent=true)
    G-->>S: title, tabs, content
    S->>S: find tab, decide on leading newline
    alt DRY_RUN
        S-->>A: status dry_run
    else
        S->>G: batchUpdate, one insertText
        alt response received
            G-->>S: ok
            S-->>A: status appended
        else no response
            S-->>A: DELIVERY_UNCERTAIN
        end
    end
```

### Reading the `document` input

| Input | Result |
|---|---|
| `1AbC_...` (letters, digits, `-`, `_`) | Document ID |
| `https://docs.google.com/document/d/<id>/edit?tab=t.abc#heading=h.x` | ID and tab `t.abc` |
| `https://docs.google.com/document/u/1/d/<id>/edit` | ID (the form used with several signed-in accounts) |
| `https://docs.google.com/document/d/e/<id>/pub` | `INVALID_INPUT`: a published link; ask for the editing link |
| Any other host, or a Sheets, Slides or Drive link | `INVALID_INPUT` |

Parse with `urllib.parse` and require the host to equal `docs.google.com`. Check for `/d/e/` before extracting an ID.

### Choosing the tab

Order: the `tab_id` argument, then the URL's `tab` value, then the first tab. Search `tabs` and nested `childTabs` recursively. If a requested tab does not exist, return `TAB_NOT_FOUND`; never fall back to another tab. Always send the resolved `tabId` in the write request.

### Starting on a new line

Look at the last item in the tab's `body.content`. The paragraph is **empty** if its only element is a text run containing `"\n"`.

| Document ends with | Inserted text |
|---|---|
| An empty paragraph, or the doc is empty | `text` |
| Text, an image or anything else | `"\n" + text` |

Google always inserts just before the document's final newline, so no index is needed:

```python
{"requests": [{"insertText": {
    "text": prefix + text,
    "endOfSegmentLocation": {"tabId": tab_id},
}}]}
```

### Text details

- Convert `\r\n` and `\r` to `\n` first. Google removes control characters including `\r`, which would otherwise join lines.
- Remove the other characters Google documents as stripped (U+0000–0008, U+000C–001F and U+E000–F8FF), then check for blank text. The reported count then matches what was written.
- `characters_added` is the length of the inserted string, including any added newline. Dry run reports the same number.

### Concurrent appends

Some agents call tools in parallel. Two appends that both read an empty doc would both skip the newline and end up on one line. Hold one `threading.Lock` around the read and write. This covers one server process; two separate processes writing to the same doc at the same moment can still collide, which is an accepted v1 limit. The order of parallel appends is not guaranteed.

### What dry run does not prove

Dry run only reads the document, and a **view-only** user can read it. Dry run can therefore succeed where a real append returns `PERMISSION_DENIED`. The README must say this.

## 11. Error handling

All expected failures are raised as `ToolError("CODE: what happened. What to do next.")`. Agents receive `is_error = true` and the text `Error executing tool send_email: CODE: ...` **[verified]**.

### Mapping

Check from top to bottom; the first match wins.

| Condition | Code |
|---|---|
| `google.auth` `RefreshError` | `AUTH_REQUIRED` |
| `google.auth` `TransportError` (refresh failed, nothing sent) | `UPSTREAM_ERROR` |
| Host not found or connection refused | `UPSTREAM_ERROR`, stating nothing was sent |
| Other timeout or connection error on a **write** | `DELIVERY_UNCERTAIN` |
| Other timeout or connection error on a **read** | `UPSTREAM_ERROR`, stating nothing was changed |
| HTTP 401 | `AUTH_REQUIRED` |
| HTTP 403, reason `accessNotConfigured` or `SERVICE_DISABLED` | `API_NOT_ENABLED` |
| HTTP 429, or 403 with a rate or quota reason | `RATE_LIMITED` |
| HTTP 403, any other reason | `PERMISSION_DENIED` |
| HTTP 404 from Docs | `DOC_NOT_FOUND` |
| HTTP 504 on a **write** | `DELIVERY_UNCERTAIN` |
| Other HTTP 5xx on a **write** | `UPSTREAM_ERROR`, telling the agent to check the result before trying again |
| Anything else | `UPSTREAM_ERROR` |

Read the reason from the error JSON, checking both `error.errors[].reason` and `error.details[].reason`, because Google uses both formats. Do not match on the human-readable text.

For `PERMISSION_DENIED` with reason `ACCESS_TOKEN_SCOPE_INSUFFICIENT` or `insufficientPermissions`, tell the user to run `auth` again. Otherwise, tell them to request edit access. A Word file opened in Google Docs is also rejected by the API; include a hint to convert it to a Google Doc.

### Example messages

| Code | Message |
|---|---|
| `AUTH_REQUIRED` | `AUTH_REQUIRED: Google sign-in is missing or has expired. Ask the user to run "uv run workspace-actions-mcp auth" in the server's project folder, then try again.` |
| `DELIVERY_UNCERTAIN` | `DELIVERY_UNCERTAIN: The connection dropped before Gmail confirmed the send, so the email may have been sent. Do not retry. Ask the user to check their Sent folder.` |
| `RECIPIENT_NOT_ALLOWED` | `RECIPIENT_NOT_ALLOWED: x@other.com is not on the server's allowlist. Nothing was sent. Only the user can change ALLOWED_RECIPIENTS.` |

### Unexpected exceptions

Without a catch-all, the SDK returns a generic message with no code **and logs the full traceback, including the exception's own text** **[verified]**. That text could contain email or document content. `tool_errors` therefore catches everything else, logs only the exception type and tool name, and raises `UPSTREAM_ERROR ... from None`.

Wrong types and missing fields are rejected by the SDK before the tool runs, so those errors carry no code.

## 12. Security, logging and concurrency

### Prompt injection

Assume the agent can be tricked. The server cannot judge intent, so its defence is to limit what a tricked agent can do: allowlists, `MAX_RECIPIENTS`, no read tools, and a Gmail scope that cannot read the inbox. The README should recommend allowlists for **every** agent and state that they are essential for unattended ones.

Remaining risks to document:

- With empty allowlists, a tricked agent can email anyone or append to any doc the user can edit.
- The `documents` scope technically allows reading and editing all the user's docs. The limit to appending is enforced by this code, not by Google.
- Anyone who can read `token.json` has that access until the user revokes it in their Google Account.

### Logging

| Log | Never log |
|---|---|
| Tool name, outcome, error code, duration | Tokens or `Authorization` headers |
| Recipient count, character count, dry-run state | Email subject or body, document text |
| Startup configuration summary | Allowlist contents |

- Configure the root logger with a single stderr handler **before** creating `MCPServer`. The SDK's own logging setup then has no effect.
- Keep the `mcp`, `googleapiclient`, `google` and `uvicorn` loggers at `INFO` or higher even when `LOG_LEVEL=DEBUG`. Some SDK debug messages contain whole protocol frames, which include email bodies.
- The SDK logs `ToolError` text at INFO **[verified]**, so error messages must follow the same rules. They may name a blocked address, but not content.

### Concurrency

| Shared resource | Protection |
|---|---|
| Google service object | Not shared; built for each call |
| Token refresh in one process | `threading.Lock` |
| `token.json` across processes | Atomic replace |
| Docs read then write | `threading.Lock` in one process |
| `Settings` | Read-only after startup (`frozen=True`) |

The locks are the only things kept between calls, and they hold no request data.

## 13. Testing and build order

### Test approach

Tests use no network and no credentials. An automatic fixture points every path at a temporary folder, clears the related environment variables, ignores the real `.env`, and blocks connections other than loopback.

| Level | Technique | Covers |
|---|---|---|
| Unit | Call functions directly | Parsing, validation, policy, newline rule, error mapping |
| Tool | In-memory `Client(create_server(settings))` with a fake Google service | Results, schemas, annotations, error text |
| Wire | Local socket server that reads a request and hangs up, or never replies | Exactly one attempt, and `DELIVERY_UNCERTAIN` |
| HTTP | The ASGI app on a temporary loopback port | 401, 421, matching tool lists, old protocol version |
| Process | Start the real command over stdio | Clean stdout; starts with no token |

### Acceptance criteria to tests

| Criterion | Test file |
|---|---|
| Exactly two tools; no `anyOf` or `null` in input schemas; no-token behaviour; stdout clean | `test_server.py` |
| Plain and HTML email, cc, bcc, Hindi and emoji, dry run, recipient allowlist, single attempt | `test_send_email.py` |
| ID and URL input, nested tabs, two appends, empty doc, document allowlist, single attempt | `test_append_to_google_doc.py` |
| Token rules, Host check, same tools on both transports, `2025-06-18` client | `test_http.py` |
| Every error code | The test file for the tool that raises it |
| Real delivery, real append, each real agent, README walkthrough | Manual, done by the user |

For the two-appends test, use a small fake document that applies the insert, so the second call sees the first call's result.

### Build order

Each phase ends with its check from section 10 of the problem statement. Stop if it fails.

| Phase | Files | Pay attention to |
|---|---|---|
| 1 Scaffold | `pyproject.toml`, `config.py`, `server.py`, `__main__.py`, `.gitignore`, `.env.example` | Final schemas and descriptions from the start; logging to stderr |
| 2 Auth | `auth.py` | Granted-scope check, atomic save, single-attempt HTTP class |
| 3 Email | `gmail_client.py`, start of `errors.py` | Strict addresses; the hang-up test |
| 4 Docs | `docs_client.py` | Nested tabs, newline rule, lock |
| 5 Errors | `errors.py` | Both Google error formats; catch-all |
| 6 HTTP | `http_app.py` | Lifespan events, localhost defaults |
| 7 Example and docs | `examples/custom_agent.py`, `README.md` | Every README item below |
| 8 Agents | None | Configuration only; a code change here means a design failure |

Packaging: use a `src` layout, `requires-python = ">=3.10"`, and the script `workspace-actions-mcp = "workspace_actions_mcp.__main__:main"`. Commit `uv.lock`. Declare `httplib2` and `google-auth-httplib2` as direct dependencies, because section 8 imports them. They are already installed with the Google client.

### README checklist

These are the points this document adds to the problem statement's README requirements:

- [ ] How to install `uv`, which every client configuration depends on
- [ ] `uv run workspace-actions-mcp auth` as the login command
- [ ] Put settings in `.env` or the client's `env` block, not the shell
- [ ] Tick **both** permission boxes when signing in
- [ ] Docs dry run does not prove edit access
- [ ] A client-side timeout should be treated like `DELIVERY_UNCERTAIN`
- [ ] Token file protection on Windows

## 14. Decisions to confirm

The problem statement is silent or ambiguous on these points. The recommended choice is used throughout this document.

| # | Question | Recommended | Alternative |
|---|---|---|---|
| 1 | Does a `send_email` dry run need a Google login? The spec says dry run "validates only", but also that every tool returns `AUTH_REQUIRED` with no token. | **Yes.** Dry run then also proves that login works, and the second rule always holds. | No login needed. A new user can try the tool sooner, but setup problems appear later. |
| 2 | What should a Google 504 on a write return? The spec's table could mean either code. | **`DELIVERY_UNCERTAIN`**, since it is a timeout and the write may have happened. | `UPSTREAM_ERROR`, like other 5xx responses. |
| 3 | Are display names such as `Ana <ana@example.com>` accepted? | **No.** Simpler, and safer for the allowlist. | Accept them and extract the address. |
| 4 | How are repeated recipients counted? | **Once each**, after removing duplicates. | Count every entry. |
| 5 | Does `characters_added` include the added newline? | **Yes.** It is what was actually written. | Count only the user's text. |

Only the first choice noticeably changes the setup experience, so settle it before phase 3.
