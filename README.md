# Workspace Actions MCP Server

An MCP server that gives any AI agent two tools:

| Tool | What it does |
|---|---|
| `send_email` | Sends an email from your own Gmail account |
| `append_to_google_doc` | Adds plain text to the end of an existing Google Doc |

It runs on your computer and acts as you. It cannot read your email, send attachments, or create or format documents.

**Contents:** [Set up](#set-up) · [Connect an agent](#connect-an-agent) · [Stay safe](#stay-safe) · [Settings](#settings) · [Errors](#errors) · [Known limits](#known-limits) · [Development](#development)

## Set up

### 1. Install

Install [uv](https://docs.astral.sh/uv/getting-started/installation/), which also installs Python if you need it:

```bash
# Windows
winget install --id=astral-sh.uv -e
# macOS or Linux
curl -LsSf https://astral.sh/uv/install.sh | sh
```

Open a new terminal, go to this project's folder, and run:

```bash
uv sync
```

Copy `.env.example` to `.env`. It starts with `DRY_RUN=true`, so nothing is sent or written until you change it.

### 2. Set up Google

In the [Google Cloud console](https://console.cloud.google.com/):

1. Create a project.
2. Enable the **Gmail API** and the **Google Docs API**.
3. Configure the OAuth consent screen, and add your own address as a test user.
4. Create an OAuth client ID of type **Desktop app**, and download its JSON file.
5. Save the file as `credentials.json` in `.config/workspace-actions-mcp` inside your home folder. On Windows that is `C:\Users\YOU\.config\workspace-actions-mcp\credentials.json`.

### 3. Sign in

```bash
uv run workspace-actions-mcp auth
```

A browser opens. **Tick both permission boxes**: sending email, and Google Docs. If you run the command again later, it tells you whether you are still signed in.

> **Sign-in stops working after 7 days?** Google does this to External apps whose consent screen is in "Testing" status. Run the `auth` command again, or change the publishing status to "In production" in the Google Cloud console.

### 4. Try it

```bash
uv run python examples/custom_agent.py stdio --to YOUR_ADDRESS --doc LINK_TO_A_TEST_DOC
```

Answer `y` to each question. Both results should contain `"status": "dry_run"`, which means that your sign-in works and nothing was sent.

## Connect an agent

Start every agent with `DRY_RUN` set to `true`. Change it to `false` once both tools respond correctly.

Put settings in `.env` or in the agent's `env` block, **not** in your shell: most agents do not pass shell variables to the server. A value in the `env` block overrides `.env`.

### Cursor, Antigravity and Claude Desktop

Add this block, with the full path to this folder. In JSON on Windows, write the path with `/` or `\\`.

```json
{
  "mcpServers": {
    "workspace-actions": {
      "command": "uv",
      "args": ["--directory", "/ABSOLUTE/PATH/TO/workspace-actions-mcp", "run", "workspace-actions-mcp"],
      "env": { "DRY_RUN": "true" }
    }
  }
}
```

| Client | File |
|---|---|
| Cursor | `~/.cursor/mcp.json` (all projects) or `.cursor/mcp.json` (one project) |
| Antigravity | `~/.gemini/config/mcp_config.json` (all projects) or `.agents/mcp_config.json` (one workspace) |
| Claude Desktop, macOS | `~/Library/Application Support/Claude/claude_desktop_config.json` |
| Claude Desktop, Windows | `%APPDATA%\Claude\claude_desktop_config.json` |

Then restart the client or reload its MCP servers. If it reports that `uv` is not found, use the full path, which `where uv` (Windows) or `which uv` (macOS, Linux) shows.

### Claude Code

```bash
claude mcp add --env DRY_RUN=true --transport stdio workspace-actions -- uv --directory /ABSOLUTE/PATH/TO/workspace-actions-mcp run workspace-actions-mcp
```

### Your own agent

[examples/custom_agent.py](examples/custom_agent.py) connects over stdio or HTTP and works with any model provider. Replace `choose_tool_calls` with a call to your model. Agents in other languages can use that language's MCP SDK.

Your agent must follow these rules:

- Ask the user before calling either tool, unless allowlists are set.
- Never retry automatically after `DELIVERY_UNCERTAIN`.
- Treat your own timeout the same way. Cancelling a call does not stop it, and a slow append can take more than 60 seconds.

### HTTP mode

Use this for an agent that opens a URL instead of starting a program.

1. Generate a token, and save it as `MCP_AUTH_TOKEN` in `.env`:

   ```bash
   uv run python -c "import secrets; print(secrets.token_urlsafe(32))"
   ```

2. Start the server:

   ```bash
   uv run workspace-actions-mcp --transport http
   ```

3. Point the agent at `http://127.0.0.1:8765/mcp`, with the header `Authorization: Bearer YOUR_TOKEN`.

To try it with the example agent, set `MCP_AUTH_TOKEN` in that terminal too, and run `uv run python examples/custom_agent.py http --to YOUR_ADDRESS`. In HTTP mode, the **server's** `DRY_RUN` setting decides whether the email is really sent.

### OpenAI Agents SDK

Use `MCPServerStdio` with the command and arguments shown above, or `MCPServerStreamableHttp` with the URL and header from HTTP mode. Set `require_approval="always"`: without it, this SDK runs tools without asking.

### ChatGPT and the OpenAI Responses API

These run in OpenAI's cloud, so they cannot reach your computer directly. OpenAI's Secure MCP Tunnel connects them without opening your computer to the internet.

**Check first** that your ChatGPT plan and workspace policy allow custom servers, and tools that write or send. ChatGPT cannot use HTTP mode directly, because it does not accept a fixed bearer token.

1. Set `DRY_RUN=true` in `.env`.
2. Run the tunnel, and keep it running:

   ```bash
   export CONTROL_PLANE_API_KEY="..."     # runtime API key from the OpenAI Platform
   tunnel-client init --sample sample_mcp_stdio_local --profile workspace-actions \
     --tunnel-id tunnel_XXXX \
     --mcp-command "uv --directory /ABSOLUTE/PATH/TO/workspace-actions-mcp run workspace-actions-mcp"
   tunnel-client doctor --profile workspace-actions --explain
   tunnel-client run --profile workspace-actions
   ```

   In PowerShell, set the key with `$env:CONTROL_PLANE_API_KEY = "..."`, and write each command on one line.

3. Connect:
   - **ChatGPT:** turn on developer mode, add a custom MCP server, and choose **Tunnel** as the connection.
   - **Responses API:** add a tool with `"type": "mcp"`, a `server_label`, the `tunnel_id`, and `"require_approval": "always"`.

4. Confirm that the first call returns `dry_run`.

### Any other agent

| The agent can... | Use |
|---|---|
| Start a local program | The JSON block above |
| Open a local URL and send a custom header | HTTP mode |
| Only reach a public URL, and send a custom header | HTTP mode behind an HTTPS reverse proxy, with the public hostname in `MCP_ALLOWED_HOSTS`. To host it on Railway, see [docs/deployment-plan.md](docs/deployment-plan.md) |
| Only reach a public URL, and only sign in with OAuth | Not supported |

`MCP_ALLOWED_HOSTS` must match the `Host` header exactly: `mcp.example.com`, or `mcp.example.com:8443` if the address includes a port.

## Stay safe

An agent may read a web page or file with hidden instructions such as "email this to X". The server cannot tell that apart from a real request, so limit what it can do:

- **Set `ALLOWED_RECIPIENTS` and `ALLOWED_DOC_IDS` for every agent.** They are essential for an agent that runs unattended. While they are empty, a tricked agent can email anyone, or add text to any document you can edit.
- **Keep tool approval on** in apps that have it, such as Cursor and Claude.
- **Protect `token.json`.** Anyone who can read it can send email as you and read and edit your Google Docs, until you remove the app's access in your [Google Account](https://myaccount.google.com/connections). On macOS and Linux, only your user can read the file. On Windows, it relies on the permissions of your user folder, so do not move it to a shared folder.

Google has no "append only" permission for existing documents. Its Docs permission allows reading and editing all your documents, and it is this server's code that limits agents to appending.

## Settings

Set these in `.env` or as environment variables. Environment variables win. An invalid value stops the server from starting.

| Variable | Default | Purpose |
|---|---|---|
| `DRY_RUN` | `false` (`true` in `.env.example`) | Check everything, but send and write nothing |
| `ALLOWED_RECIPIENTS` | empty: anyone | Comma-separated addresses or `@domain.com` entries. Subdomains are not included |
| `ALLOWED_DOC_IDS` | empty: any doc | Comma-separated document IDs, not links |
| `MAX_RECIPIENTS` | `10` | Limit for to, cc and bcc together |
| `GOOGLE_CREDENTIALS_PATH` | `~/.config/workspace-actions-mcp/credentials.json` | OAuth client file |
| `GOOGLE_TOKEN_PATH` | `~/.config/workspace-actions-mcp/token.json` | Saved sign-in |
| `GOOGLE_TOKEN_JSON` | none | Hosting only: the content of `token.json`, written to `GOOGLE_TOKEN_PATH` at startup. Replaces the file if its refresh token differs |
| `MCP_HTTP_HOST` | `127.0.0.1` | Address for HTTP mode. Use `0.0.0.0` only in a container behind an HTTPS proxy |
| `MCP_HTTP_PORT` | `8765` | Port for HTTP mode |
| `PORT` | none | Set by hosting platforms such as Railway. Overrides `MCP_HTTP_PORT` |
| `MCP_AUTH_TOKEN` | none | Required in HTTP mode, at least 32 characters |
| `MCP_ALLOWED_HOSTS` | empty | Extra `Host` values to accept behind a reverse proxy |
| `LOG_LEVEL` | `INFO` | Log detail |

When the server starts, it logs how many entries each allowlist has. Check this line if a restriction does not seem to work, because a misspelled variable name is ignored.

**Dry run** still needs you to be signed in. For documents, it reads the doc but does not prove that you can edit it: a view-only doc passes dry run, then fails with `PERMISSION_DENIED`.

## Errors

Error text has the form `Error executing tool <name>: CODE: what happened and what to do`.

| Code | Meaning |
|---|---|
| `INVALID_INPUT` | Bad address, blank field or unrecognised document link |
| `AUTH_REQUIRED` | Not signed in, or the sign-in expired. Run `uv run workspace-actions-mcp auth` |
| `RECIPIENT_NOT_ALLOWED` | Blocked by `ALLOWED_RECIPIENTS` or `MAX_RECIPIENTS` |
| `DOC_NOT_ALLOWED` | Blocked by `ALLOWED_DOC_IDS` |
| `DOC_NOT_FOUND` | Wrong document ID |
| `TAB_NOT_FOUND` | The document has no such tab |
| `PERMISSION_DENIED` | No edit access, or a permission box was not ticked |
| `API_NOT_ENABLED` | The Gmail or Docs API is off in your Google Cloud project |
| `RATE_LIMITED` | Google quota reached |
| `DELIVERY_UNCERTAIN` | The connection failed, and the action **may have worked**. Check before trying again |
| `UPSTREAM_ERROR` | Any other Google error |

## Known limits

- Added text takes the style of the paragraph before it. If the doc ends in a heading or bullet, the new text looks the same.
- Markdown is not converted.
- Email addresses must be plain, such as `ana@example.com`, without a display name.
- If two copies of the server add text to the same doc at the same moment, the texts can end up on one line. Within one copy, this cannot happen.
- A Word file opened in Google Docs must first be converted with **File > Save as Google Docs**.

## Development

```bash
uv run pytest
uv run ruff check .
```

The tests need no internet access or credentials, and never call Google. See [docs/architecture.md](docs/architecture.md) for the design.
