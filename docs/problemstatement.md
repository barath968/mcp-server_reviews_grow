Problem Statement: Workspace Actions MCP Server
1. Problem

AI agents can draft an email or write up notes, but they cannot deliver them. The user still has to copy the text into Gmail or Google Docs by hand, and building a separate integration for every agent repeats the same work.

Build one MCP (Model Context Protocol) server that closes this gap for any MCP-compatible AI agent: the user's own custom agent, Cursor, Antigravity, Claude, ChatGPT, OpenAI API agents, and others released later.

Core rule: the server knows nothing about which agent is calling it. Connecting a new agent needs configuration only, never a change to the server code.

2. Scope

The server exposes exactly two tools:

Tool	What it does
send_email	Sends an email from the user's own Gmail account
append_to_google_doc	Adds text to the end of an existing Google Doc

Out of scope for v1: reading, searching or deleting email; attachments; creating, reading or restyling docs; multiple Google accounts; any web UI; serving more than one user; an OAuth login for the MCP server itself (see section 9.5). Do not add extra tools.

3. Technical decisions
Area	Decision	Reason
Language	Python 3.10+, managed with uv	Small codebase, official SDK
MCP SDK	Official mcp package, mcp>=2.3,<3	Current stable line
Transports	stdio (default) and Streamable HTTP	Covers agents that launch a local program and agents that connect to a URL
Email	Gmail API	Shares one Google login with Docs, so no SMTP password
Docs	Google Docs API v1	Official append support
Auth	OAuth 2.0, "Desktop app" client	Acts as the user, on the user's machine

Other dependencies: google-api-python-client, google-auth-oauthlib, pydantic-settings, uvicorn, and pytest for development.

SDK version warning for the AI assistant. Version 2 of the SDK renamed FastMCP to MCPServer, and the old import path no longer exists. Many tutorials still show v1 code. Use these imports:

python
from mcp import Client                      # for tests and the example agent
from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations       # fields are snake_case, e.g. read_only_hint
4. Architecture
Cursor, Antigravity,     Your own agent       ChatGPT,
Claude, Codex, ...       (either way)         OpenAI API
        |                 |        |              |
        | stdio     stdio |        | HTTP         | Secure MCP Tunnel
        v                 v        v              v  (forwards to stdio)
   +-------------------------------------------------------+
   |  transports:  stdio   |   Streamable HTTP + token     |
   +-------------------------------------------------------+
                            |
                        server.py        same two tools for everyone
                        /       \
             gmail_client.py   docs_client.py
                        \       /
                         auth.py         Google OAuth token
                            |
                            v
                Gmail API / Google Docs API
workspace-actions-mcp/
├── pyproject.toml
├── README.md
├── .env.example
├── .gitignore
├── src/workspace_actions_mcp/
│   ├── __init__.py
│   ├── __main__.py        # CLI: `auth` command, or run the server
│   ├── server.py          # tool definitions, no transport code
│   ├── http_app.py        # Streamable HTTP app and token check
│   ├── config.py
│   ├── auth.py
│   ├── gmail_client.py
│   ├── docs_client.py
│   └── errors.py
├── examples/
│   └── custom_agent.py    # minimal client for the user's own agent
└── tests/
    ├── test_send_email.py
    ├── test_append_to_google_doc.py
    ├── test_server.py
    └── test_http.py

pyproject.toml defines one console script, workspace-actions-mcp:

workspace-actions-mcp auth runs the one-time Google login.
workspace-actions-mcp with no arguments starts the server over stdio.
workspace-actions-mcp --transport http starts the server over Streamable HTTP at http://127.0.0.1:8765/mcp.
4.1 Compatibility rules

These keep the server usable by any agent:

Both transports serve the same server object, so the tools, schemas and results are identical.
Return both structured output and readable text. The SDK does this when a tool returns a Pydantic model.
Keep input schemas simple: strings, booleans and lists of strings. For optional fields use a plain default ([] or "") instead of a nullable type, because some agents handle anyOf/null schemas poorly.
Do not rely on optional client features such as sampling, elicitation, roots, resources or prompts. Many agents support tools only.
Keep no state between calls. Run HTTP with stateless_http=True and json_response=True.
Put everything the model needs in the tool name, description and field descriptions. Do not assume a system prompt or a particular model.
Do not check the client's name or change behaviour because of it.
Support agents on older MCP versions. The SDK negotiates this automatically, so do not override it.
5. Tool specifications
5.1 send_email

Input

Field	Type	Required	Rules
to	list of strings	Yes	At least one valid email address
subject	string	Yes	Not blank, no line breaks
body	string	Yes	Not blank
cc	list of strings	No	Valid addresses. Default []
bcc	list of strings	No	Valid addresses. Default []
is_html	boolean	No	Default false

Output

json
{ "status": "sent", "message_id": "18c...", "thread_id": "18c...", "recipient_count": 2 }

status is "dry_run", with null IDs, when dry-run mode is on.

Behaviour

Validate every field and apply the recipient limits in section 7 before calling Google.
Build the message with Python's email.message.EmailMessage, encode it as URL-safe base64, and call users.messages.send with userId="me".
When is_html is true, also include a plain-text alternative.
Never retry a send automatically. If the request times out or the connection drops, return DELIVERY_UNCERTAIN and tell the user to check their Sent folder. A blind retry could send the email twice.
Do not look up the sender's address. The gmail.send scope does not allow reading the profile, and Gmail fills in the sender itself.

Annotations: read_only_hint=False, destructive_hint=True (a sent email cannot be recalled), idempotent_hint=False, open_world_hint=True.

5.2 append_to_google_doc

Input

Field	Type	Required	Rules
document	string	Yes	Document ID, or a full docs.google.com/document/... URL
text	string	Yes	Not blank; plain text, line breaks allowed
tab_id	string	No	Target tab. Default "", which falls back to the tab in the URL, otherwise the first tab

Output

json
{
  "status": "appended",
  "document_id": "1AbC...",
  "document_title": "Meeting Notes",
  "document_url": "https://docs.google.com/document/d/1AbC.../edit",
  "characters_added": 142
}

status is "dry_run" when dry-run mode is on. Dry run still reads the doc, so it confirms access without changing anything.

Behaviour

Extract the document ID, and the ?tab= value if present, when given a URL. Reject published links (/document/d/e/...), which do not contain the real document ID.
Call documents.get with includeTabsContent=true to get the title, find the target tab (including nested child tabs) and look at its last paragraph.
Call documents.batchUpdate with one insertText request that uses endOfSegmentLocation. Do not calculate character indexes by hand.
New text must start on its own line. Prepend \n unless the last paragraph is already empty.
Never modify or delete existing content.
Do not retry automatically after a timeout, because that could add the text twice. Return DELIVERY_UNCERTAIN.

Annotations: read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=True.

Known limitation: the new text takes on the style of the paragraph before it. If the doc ends in a heading or bullet, the appended text will look the same. Mention this in the README.

6. Authentication

There are two separate credentials. Do not mix them up:

Credential	Protects	Used by
Google OAuth token	The user's Gmail and Docs	The server, when it calls Google
MCP_AUTH_TOKEN	The MCP server itself	Agents that connect over HTTP

Google tokens are never sent to an agent, and an agent's token is never sent to Google.

6.1 Google login

Scopes: request only these two

https://www.googleapis.com/auth/gmail.send (send only, cannot read the inbox)
https://www.googleapis.com/auth/documents (read and edit Google Docs)

The narrower drive.file scope is not suitable: it only covers files that this app created or that the user opened with it, so it would fail on most existing docs.

Flow

The user runs workspace-actions-mcp auth in a terminal. A browser opens, the user approves, and the token is saved locally.
The server loads the token and refreshes it silently when it expires.
If the token is missing, revoked or expired beyond refresh, tools return AUTH_REQUIRED with the exact command to run.
The server process must never open a browser or wait for terminal input. That would hang the client.

Manual setup, done by the user and documented in the README

Create a Google Cloud project.
Enable the Gmail API and the Google Docs API.
Configure the OAuth consent screen and add your own address as a test user.
Create an OAuth client ID of type Desktop app and download the JSON file.
Save it at the path in GOOGLE_CREDENTIALS_PATH, then run the auth command.

For an External app left in "Testing" status, Google expires the refresh token after 7 days. The README must explain this, since it looks like a random failure a week after setup.

6.2 HTTP access token
HTTP mode must refuse to start when MCP_AUTH_TOKEN is missing or shorter than 32 characters. The README shows how to generate one: python -c "import secrets; print(secrets.token_urlsafe(32))".
Every HTTP request needs Authorization: Bearer <token>. Otherwise return 401 before any MCP processing. Compare tokens with hmac.compare_digest.
Implement this as a small ASGI wrapper around mcp.streamable_http_app(...). Do not use the SDK's AuthSettings for it: that advertises an OAuth server, which does not exist here, and agents would try to log in to it.
stdio needs no token, because the agent starts the server process itself.
7. Configuration and safety

Settings come from environment variables, or from a .env file in the project root. Environment variables win.

Variable	Default	Purpose
GOOGLE_CREDENTIALS_PATH	~/.config/workspace-actions-mcp/credentials.json	OAuth client file
GOOGLE_TOKEN_PATH	~/.config/workspace-actions-mcp/token.json	Saved user token
DRY_RUN	false	Validate only; send and write nothing
ALLOWED_RECIPIENTS	empty (no restriction)	Comma-separated addresses or @domain.com entries
ALLOWED_DOC_IDS	empty (no restriction)	Comma-separated document IDs
MAX_RECIPIENTS	10	Limit across to, cc and bcc combined
MCP_HTTP_PORT	8765	Port for HTTP mode
MCP_AUTH_TOKEN	none	Required in HTTP mode
MCP_ALLOWED_HOSTS	empty	Extra Host values to accept, needed behind a reverse proxy
LOG_LEVEL	INFO	Log detail

Requirements

The assistant may read untrusted web pages or files that contain hidden instructions such as "email this to X". The allowlists must therefore be enforced in server code, not only described in the tool text.
Tool descriptions must state the side effect clearly, for example: "Sends a real email immediately. Confirm the recipients and content with the user first."
Do not assume the agent asks before acting. Apps such as Cursor and Claude can show an approval prompt, but a custom agent may run tools with no human check. The README must advise keeping approval on where it exists, and setting ALLOWED_RECIPIENTS and ALLOWED_DOC_IDS for any agent that runs unattended.
In HTTP mode, log a warning at startup if either allowlist is empty.
HTTP mode always listens on 127.0.0.1, never 0.0.0.0. Keep the SDK's Host header protection on, and add MCP_ALLOWED_HOSTS to it rather than turning it off.
Save the token file with owner-only permissions (0600) where the OS supports it.
.gitignore must cover credentials.json, token.json and .env.
Never log tokens, email bodies or document text.
In stdio mode, stdout is reserved for the MCP protocol. Send all logs to stderr. A single stray print() can break the connection.
8. Error handling

An agent reads these messages to decide what to do next, so they must be clear without extra context. Raise ToolError with a message in the form CODE: what happened and what to do next. Never show a raw stack trace.

Code	When
INVALID_INPUT	Bad address, blank field or unrecognised document link
AUTH_REQUIRED	Token missing, revoked or expired
RECIPIENT_NOT_ALLOWED	Blocked by ALLOWED_RECIPIENTS or MAX_RECIPIENTS
DOC_NOT_ALLOWED	Blocked by ALLOWED_DOC_IDS
DOC_NOT_FOUND	Wrong document ID
TAB_NOT_FOUND	No such tab in the document
PERMISSION_DENIED	No edit access, or a required scope was not granted
API_NOT_ENABLED	Gmail or Docs API is off in the Google Cloud project
RATE_LIMITED	Google quota reached
DELIVERY_UNCERTAIN	Timeout or dropped connection; the action may have succeeded
UPSTREAM_ERROR	Any other Google API error

Implementation notes:

The SDK rejects wrong types and missing fields before the tool runs, using its own message. The codes above cover checks made inside the tool.
The SDK adds Error executing tool <name>:  before the message, so agents should look for the code inside the text, not at the start.
The SDK runs normal def tools in worker threads, and the Google client's HTTP object is not thread-safe. Build the Google service object per call rather than sharing one.
Set a 30-second timeout on Google requests.
9. Connecting agents
Agent	Connection	Section
Cursor, Antigravity, Claude Desktop, Claude Code	stdio	9.1
Your own agent	stdio or HTTP	9.2
OpenAI Agents SDK	stdio or HTTP	9.3
ChatGPT, OpenAI Responses API	Secure MCP Tunnel	9.4
Any other MCP-compatible agent	stdio or HTTP	9.5

Start every agent with DRY_RUN set to true. Change it to false once both tools respond correctly. The README must cover each section below.

9.1 Desktop and coding agents (stdio)

Cursor, Antigravity and Claude Desktop all accept this block:

json
{
  "mcpServers": {
    "workspace-actions": {
      "command": "uv",
      "args": ["--directory", "/ABSOLUTE/PATH/TO/workspace-actions-mcp", "run", "workspace-actions-mcp"],
      "env": { "DRY_RUN": "true" }
    }
  }
}
Client	Where it goes
Cursor	~/.cursor/mcp.json (all projects) or .cursor/mcp.json (one project)
Antigravity	~/.gemini/config/mcp_config.json (all projects) or .agents/mcp_config.json (one workspace)
Claude Desktop, macOS	~/Library/Application Support/Claude/claude_desktop_config.json
Claude Desktop, Windows	%APPDATA%\Claude\claude_desktop_config.json

Claude Code uses a command:

bash
claude mcp add --env DRY_RUN=true --transport stdio workspace-actions \
  -- uv --directory /ABSOLUTE/PATH/TO/workspace-actions-mcp run workspace-actions-mcp

If a desktop app reports that uv is not found, use its full path (which uv on macOS/Linux, where uv on Windows). Restart the client or reload its MCP servers after editing the file.

9.2 Your own agent

examples/custom_agent.py must show both connection types and work with any model provider:

python
import asyncio, os
import httpx2                      # installed with the mcp package
from mcp import Client, StdioServerParameters
from mcp.client.streamable_http import streamable_http_client

STDIO = StdioServerParameters(
    command="uv",
    args=["--directory", "/ABSOLUTE/PATH/TO/workspace-actions-mcp", "run", "workspace-actions-mcp"],
    env={"DRY_RUN": "true"},
)

async def use_tools(target):
    async with Client(target) as client:
        # 1. Give these to your model as function/tool definitions.
        for tool in (await client.list_tools()).tools:
            print(tool.name, tool.description, tool.input_schema)

        # 2. When the model picks a tool, run it and return the result to the model.
        result = await client.call_tool(
            "send_email",
            {"to": ["me@example.com"], "subject": "Test", "body": "Hello"},
        )
        print(result.is_error, result.structured_content, result.content)

async def main():
    await use_tools(STDIO)

    # HTTP: start the server first with `workspace-actions-mcp --transport http`
    headers = {"Authorization": f"Bearer {os.environ['MCP_AUTH_TOKEN']}"}
    async with httpx2.AsyncClient(headers=headers) as http:
        await use_tools(streamable_http_client("http://127.0.0.1:8765/mcp", http_client=http))

asyncio.run(main())

Rules for the agent, to be listed in the README:

Ask the user before calling either tool, unless allowlists are set.
Never retry automatically after DELIVERY_UNCERTAIN.
Agents in other languages can use that language's MCP SDK. Nothing in the server is Python-specific from the outside.
9.3 OpenAI Agents SDK

Use MCPServerStdio with the same command and arguments as 9.1, or MCPServerStreamableHttp with the URL and Authorization header from 9.2. Set require_approval="always": without it, this SDK runs tools with no approval step.

9.4 ChatGPT and the OpenAI Responses API

These run in OpenAI's cloud, so they cannot start a program on the user's computer or open a localhost URL. OpenAI's Secure MCP Tunnel solves this without exposing the server to the internet: tunnel-client runs on the user's computer, starts the server over stdio and makes only outbound connections.

bash
export CONTROL_PLANE_API_KEY="..."     # runtime API key from the OpenAI Platform
tunnel-client init --sample sample_mcp_stdio_local --profile workspace-actions \
  --tunnel-id tunnel_XXXX \
  --mcp-command "uv --directory /ABSOLUTE/PATH/TO/workspace-actions-mcp run workspace-actions-mcp"
tunnel-client doctor --profile workspace-actions --explain
tunnel-client run --profile workspace-actions      # keep this running
Set DRY_RUN=true in the project's .env file first, and confirm the first call returns dry_run.
ChatGPT: turn on developer mode, add a custom MCP server and choose Tunnel as the connection.
Responses API: add a tool with "type": "mcp", a server_label, the tunnel_id and "require_approval": "always".
ChatGPT's access to custom servers, and to tools that write or send, depends on the plan and workspace policy. The README must tell users to check this first.
ChatGPT accepts OAuth or no authentication, not a fixed bearer token, so the HTTP mode in section 6.2 cannot be added to ChatGPT directly.
9.5 Any other agent
The agent can...	Use
Start a local program	stdio, as in 9.1
Open a local URL and send a custom header	HTTP mode with the bearer token
Only reach a public URL, and send a custom header	HTTP mode behind an HTTPS reverse proxy, with the public hostname in MCP_ALLOWED_HOSTS
Only reach a public URL, and only log in with OAuth	Not supported in v1

An agent with no MCP support needs a small adapter like the example in 9.2, which turns MCP tools into that model's function-calling format.

10. Build plan

Build in this order. Run the check for each phase and stop if it fails.

Phase	Build	Check
1	Project scaffold, config, server with both tools returning stub results over stdio	An in-memory Client lists exactly two tools
2	auth command, token load and refresh	Token file is created; a second run does not ask again
3	send_email with validation, limits and dry run	Unit tests pass; the user sends a real email to themselves
4	append_to_google_doc with URL parsing, tabs and dry run	Unit tests pass; the user appends twice to a test doc
5	Error mapping	Every code in section 8 has a test
6	Streamable HTTP mode with token check	Both transports return the same tool list; a request without the token gets 401
7	examples/custom_agent.py and README	The example works over stdio and HTTP in dry run
8	Connect the agents	Both tools work in the user's own agent and in each other agent they use

Automated tests must mock the Google APIs. They must never send a real email or edit a real doc.

11. Acceptance criteria
[ ] The server lists exactly two tools, with descriptions, input schemas and annotations.
[ ] send_email delivers plain-text and HTML email, including cc and bcc.
[ ] append_to_google_doc accepts both an ID and a URL.
[ ] Two appends in a row produce two separate lines in the right order, and earlier content is unchanged.
[ ] Appending to an empty doc does not leave a blank first line.
[ ] Emoji and non-English text (for example Hindi) arrive intact in both tools.
[ ] With DRY_RUN=true, nothing is sent or written.
[ ] A recipient or document outside its allowlist is rejected before anything is sent or written.
[ ] A simulated timeout returns DELIVERY_UNCERTAIN and makes only one send or write attempt.
[ ] With no token, the server still starts, and each tool returns AUTH_REQUIRED.
[ ] In stdio mode, nothing except protocol messages is written to stdout.
[ ] pytest passes with no network access and no credentials.
[ ] The tool list and schemas are identical over stdio and HTTP.
[ ] HTTP mode will not start without a valid MCP_AUTH_TOKEN, and rejects a missing or wrong token with 401.
[ ] HTTP mode rejects an unknown Host header.
[ ] No input schema contains anyOf or null.
[ ] A client using MCP version 2025-06-18 can connect and call both tools.
[ ] examples/custom_agent.py works over both transports.
[ ] The same server works in a custom agent, Cursor, Antigravity, Claude and ChatGPT with only configuration changes.
[ ] The server code contains no check for a specific agent or model.
[ ] A new user can go from clone to first dry run using only the README.
12. Instructions for the AI assistant
Read this whole file, then list any blocking questions before writing code.
Work one phase at a time, and show the check result before moving on.
Do not add tools, scopes or features beyond this document, and no code for one specific agent.
Never ask the user to paste credentials or tokens into the chat, and never read those files aloud.
Do not send a real email or edit a real doc yourself. Ask the user to run those checks.
If a library behaves differently from this document, check its current official docs and tell the user what changed.