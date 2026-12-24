# Deployment plan: Workspace Actions MCP on Vercel

Goal: run the server on Vercel at a public HTTPS URL, such as
`https://mcp-server-reviews-grow.vercel.app/mcp`, so agents that can only reach a public URL can
use `send_email` and `append_to_google_doc`.

Railway was dropped because the free plan's limit was used up. All Railway and Docker files have
been removed.

**Contents:** [Summary](#1-summary) · [How it runs on Vercel](#2-how-it-runs-on-vercel) ·
[Code and files](#3-code-and-files) · [Google setup](#4-google-setup) ·
[Vercel setup](#5-vercel-setup) · [Rollout](#6-rollout) · [Verify](#7-verify) ·
[Operate](#8-operate) · [Rollback and incidents](#9-rollback-and-incidents) ·
[Limits](#10-limits) · [Checklist](#11-checklist)

---

## 1. Summary

| Item | Decision |
|---|---|
| Platform | Vercel, Hobby plan, Python runtime with Fluid compute |
| Source | Public GitHub repository `barath968/mcp-server_reviews_grow`, branch `main` |
| Entry point | `vercel_app:app`, named in `pyproject.toml` under `[tool.vercel]` |
| Install | Vercel installs from `pyproject.toml` and `uv.lock` with `uv`. No build command |
| Public access | `https://<project>.vercel.app/mcp`, HTTPS by Vercel |
| Client auth | Existing bearer token (`MCP_AUTH_TOKEN`) |
| Google auth | Sign in **locally** once, store `token.json` in the `GOOGLE_TOKEN_JSON` variable, written to the temp folder at startup |
| Host check | Production hostname taken from Vercel's `VERCEL_PROJECT_PRODUCTION_URL`; preview hostnames are refused |
| Health | `GET /healthz` returns 200 without a token |
| First release | `DRY_RUN=true`, allowlists set, then `DRY_RUN=false` |

The server moves from "loopback only, on my computer" to "reachable from the internet". The bearer
token becomes the only thing between the internet and your Gmail, so the allowlists in 5.3 are
**required**, not optional.

---

## 2. How it runs on Vercel

Vercel does not run a long-lived server process. Its Python runtime imports `vercel_app.py`,
takes the ASGI object `app`, and calls it for each request. Instances start on demand (a "cold
start"), can serve several requests, and are stopped when idle.

```mermaid
flowchart LR
    A["Agent"] -- "HTTPS + bearer token" --> V["Vercel edge"]
    V --> F["Python function<br/>vercel_app:app"]
    F --> B{"Token?"}
    B -- no --> E1["401"]
    B -- yes --> H{"Host allowed?"}
    H -- no --> E2["421"]
    H -- yes --> S["Fresh SDK app<br/>for this request"]
    S --> G["Gmail / Docs API"]
    F -. "cold start" .-> T[("/tmp/.../token.json<br/>from GOOGLE_TOKEN_JSON")]
```

Three things differ from running on your computer, and the code handles each:

| Difference | Problem | What the code does |
|---|---|---|
| No `uvicorn`, no `workspace-actions-mcp` command | Nothing calls `__main__.py` | `vercel_app.py` builds the app with `serverless.create_app()` at import |
| The runtime may not send ASGI lifespan events | The SDK's session manager only works after lifespan starts it; without it every request fails | `PerRequestApp` starts a fresh SDK app and session manager around each request. Safe because the server is stateless |
| Read-only file system except the temp folder; no browser | `token.json` cannot be created by `auth` and cannot live in `~/.config` | `GOOGLE_TOKEN_JSON` is written to `<temp>/workspace-actions-mcp/token.json` on each cold start |

`credentials.json` is **not** needed on Vercel: it is only used by the local `auth` command. The
token JSON already holds the client ID, client secret and refresh token.

---

## 3. Code and files

All of this is done; tests and ruff pass.

### 3.1 Code

| File | Change |
|---|---|
| [`serverless.py`](../src/workspace_actions_mcp/serverless.py) | New. `create_app()`: sets the temp token path and the allowed host from Vercel's variables (a value you set always wins), loads settings, **refuses to start without `GOOGLE_TOKEN_JSON`**, writes the token, builds the app in per-request mode, logs the startup line |
| [`http_app.py`](../src/workspace_actions_mcp/http_app.py) | `create_http_app(..., per_request=True)` wraps the SDK app in `PerRequestApp`. Adds `GET /healthz`, answered before the token and Host checks, revealing nothing |
| [`auth.py`](../src/workspace_actions_mcp/auth.py) | `seed_token_from_env()`: checks `GOOGLE_TOKEN_JSON` (valid JSON, refresh token, client ID and secret, both scopes) and writes it atomically. Keeps an existing file with the same refresh token. A bad value stops startup; errors never include the value |
| [`config.py`](../src/workspace_actions_mcp/config.py) | New setting `GOOGLE_TOKEN_JSON` (secret) |

Local use is unchanged: `uv run workspace-actions-mcp` (stdio) and `--transport http` still bind to
`127.0.0.1` only, as the architecture requires. The Railway-only `MCP_HTTP_HOST` and `PORT`
settings were removed.

### 3.2 Files

| File | Purpose |
|---|---|
| [`vercel_app.py`](../vercel_app.py) | Entry point. Adds `src/` to the import path, then `app = create_app()` |
| `pyproject.toml` | `[tool.vercel] entrypoint = "vercel_app:app"` |
| `.vercelignore` | Keeps `.env`, `credentials*.json`, `token*.json`, tests, docs and caches out of CLI uploads |
| `.gitignore` | Also ignores `.vercel/`, the folder the Vercel CLI creates |

There is no `vercel.json`: the defaults are what this server needs.

### 3.3 Tests

[`tests/test_serverless.py`](../tests/test_serverless.py) covers: requests work with **no lifespan
events**; five concurrent requests; a dry-run tool call; 401 without the token; 421 for unknown
and preview hostnames; an explicit `MCP_ALLOWED_HOSTS` overrides Vercel's hostname; the token is
written to the temp folder; startup fails without `GOOGLE_TOKEN_JSON` or `MCP_AUTH_TOKEN`; no
secret appears in logs.

```bash
uv run pytest
uv run ruff check .
```

To run the Vercel app on your computer the way Vercel calls it:

```bash
# Set MCP_AUTH_TOKEN, GOOGLE_TOKEN_JSON and DRY_RUN=true first.
uv run uvicorn vercel_app:app --port 8765 --lifespan off
```

---

## 4. Google setup

Do this once, on your own computer.

### 4.1 Take the OAuth consent screen out of "Testing"

In "Testing" status, Google expires refresh tokens after **7 days**, and the deployment would stop
working every week with `AUTH_REQUIRED`.

Google Cloud console → **OAuth consent screen** → **Publish app** → "In production". For your own
account you do not need Google's verification: you will see an "unverified app" warning at
sign-in, which you can accept. Both scopes (`gmail.send`, `documents`) are "sensitive", not
"restricted".

### 4.2 Make a token for Vercel

Use a **separate token for Vercel**, not the one your desktop agents use, so revoking one does
not break the other:

```powershell
$env:GOOGLE_TOKEN_PATH = "$HOME\.config\workspace-actions-mcp\token-vercel.json"
uv run workspace-actions-mcp auth
```

Tick both boxes. If it says "Already signed in" and the token was made while the app was in
Testing, delete that file and sign in again.

The content of this file goes into `GOOGLE_TOKEN_JSON` in 5.3. Delete the local file once it is
stored in Vercel.

---

## 5. Vercel setup

### 5.1 Import the project

1. https://vercel.com/new → **Import Git Repository** → `barath968/mcp-server_reviews_grow`.
   If the repository is not listed, click **Adjust GitHub App Permissions** and give Vercel access
   to it (GitHub → Settings → Applications → Vercel → Configure → Repository access).
2. **Framework Preset:** Other. **Root Directory:** `./`. Leave the build and output commands
   empty.
3. Add the variables from 5.3 **before** the first deploy, then click **Deploy**.

The repository is public. That is safe: the server's protection comes from values stored only in
Vercel (`MCP_AUTH_TOKEN`, `GOOGLE_TOKEN_JSON`, the allowlists), not from hiding the code. Keep it
safe:

- Never commit `.env`, `credentials*.json` or `token*.json`. The `.gitignore` blocks them; still
  check `git status` before each commit. If a secret is ever pushed, **revoke it at once**:
  deleting it in a later commit does not remove it from the history.
- Put no real addresses or document IDs in any committed file. They go only in Vercel's variables.

### 5.2 Project settings

| Setting | Where | Value |
|---|---|---|
| Fluid compute | Settings → Functions | On (the default for new projects). Gives up to 300 s per request on Hobby |
| Function region | Settings → Functions | Nearest to you, e.g. `bom1` (Mumbai) for India |
| Deployment Protection | Settings → Deployment Protection | **Standard Protection** (default): previews need a Vercel login, production stays reachable. Do not protect production, or agents get Vercel's login page |
| System environment variables | Settings → Environment Variables | "Automatically expose System Environment Variables" on (default), so `VERCEL_PROJECT_PRODUCTION_URL` is set |

### 5.3 Environment variables

Settings → **Environment Variables**. Set every variable for the **Production** environment only.
Previews then get no secrets and stop at startup with a clear error, so a preview URL can never
send email. Mark the two secrets **Sensitive**, so they cannot be read back in the dashboard.

| Variable | Value | Notes |
|---|---|---|
| `MCP_AUTH_TOKEN` | output of `python -c "import secrets; print(secrets.token_urlsafe(32))"` | **Sensitive.** A new value, not the one in your local `.env` |
| `GOOGLE_TOKEN_JSON` | the whole content of `token-vercel.json` from 4.2 | **Sensitive.** One line, exactly as in the file |
| `ALLOWED_RECIPIENTS` | e.g. `you@example.com,@yourcompany.com` | **Required for this deploy** |
| `ALLOWED_DOC_IDS` | the document IDs agents may append to | **Required for this deploy** |
| `MAX_RECIPIENTS` | `5` | Lower than the default is fine |
| `DRY_RUN` | `true` | Change to `false` in rollout step 4 |
| `LOG_LEVEL` | `INFO` | Never `DEBUG` in production |
| `MCP_ALLOWED_HOSTS` | leave unset | Set only to override, e.g. for a custom domain: the exact hostname, no `https://` |

Set automatically, no need to add: `GOOGLE_TOKEN_PATH` (the temp folder) and the allowed host
(from `VERCEL_PROJECT_PRODUCTION_URL`). Do **not** set `GOOGLE_CREDENTIALS_PATH`.

A change to a variable takes effect only after a **redeploy** (Deployments → ⋯ → Redeploy).

The startup log line shows how many entries each allowlist has, and the allowed host. A misspelled
variable name is ignored, so check that line after every change.

---

## 6. Rollout

1. **Code and files** (section 3): done. Tests and ruff pass.
2. **Local check** of the Vercel entry point with `--lifespan off` (3.3), with `DRY_RUN=true`.
   Done during development: health 200, no token 401, production host 200, preview host 421,
   allowed recipient `dry_run`, blocked recipient `RECIPIENT_NOT_ALLOWED`, no secrets in logs.
3. **Google setup** (section 4).
4. **Deploy to Vercel with `DRY_RUN=true`** (section 5), then run every check in section 7.
5. **Switch to live.** Set `DRY_RUN=false`, redeploy, send one email to yourself and append one
   line to a test document.
6. **Connect real agents** with URL `https://<project>.vercel.app/mcp` and header
   `Authorization: Bearer <MCP_AUTH_TOKEN>`. Keep tool approval on in every client that has it.

---

## 7. Verify

Replace `$HOST` (such as `mcp-server-reviews-grow.vercel.app`) and `$TOKEN`.

| Check | Command | Expected |
|---|---|---|
| Health | `curl -i https://$HOST/healthz` | `200`, `{"status": "ok"}` |
| No token | `curl -i -X POST https://$HOST/mcp` | `401` |
| Wrong token | `curl -i -X POST https://$HOST/mcp -H "Authorization: Bearer wrong"` | `401` |
| Tool list | `examples/custom_agent.py` in HTTP mode against `https://$HOST/mcp` | Both tools listed |
| Dry run | example agent: `send_email` to an allowed address | `"status": "dry_run"` |
| Recipient allowlist | `send_email` to an address not in `ALLOWED_RECIPIENTS` | `RECIPIENT_NOT_ALLOWED` |
| Doc allowlist | `append_to_google_doc` to a doc not in `ALLOWED_DOC_IDS` | `DOC_NOT_ALLOWED` |
| Preview | open a preview deployment's URL | Vercel login page, or a startup error: never a working server |
| Logs | Project → Logs | `Starting: transport=http dry_run=True allowed_recipients=N allowed_doc_ids=M`, `Allowed hosts: $HOST`, no "is empty" warnings, no token values |

If calls fail with **421**, the `Host` header is not the allowed host: check the "Allowed hosts"
log line, or set `MCP_ALLOWED_HOSTS`. If they fail with **`AUTH_REQUIRED`**, `GOOGLE_TOKEN_JSON`
was revoked or has expired (see 4.1). If the function crashes at startup, the log names the
variable at fault, such as `GOOGLE_TOKEN_JSON: does not grant both permissions`.

---

## 8. Operate

- **Logs.** The server logs to stderr; Vercel shows it under Project → Logs. Each tool call logs
  its outcome and counts, never the email body or document text. Hobby keeps logs only briefly.
- **Cost.** Hobby is free and for personal, non-commercial use. This server does very little work
  per request, well inside Hobby's limits.
- **Rotate `MCP_AUTH_TOKEN`** when anyone who had it no longer needs it, and at least every 90 days:
  update the variable, redeploy, then update each agent.
- **Rotate the Google token** when it may have leaked: revoke at
  [myaccount.google.com/connections](https://myaccount.google.com/connections), run 4.2 again,
  update `GOOGLE_TOKEN_JSON`, redeploy.
- **Upgrades.** `uv lock --upgrade`, run the tests, deploy with `DRY_RUN=true` first if the `mcp`
  major version changed. `PerRequestApp` relies on the SDK building a new session manager per app;
  `test_works_without_lifespan_events` fails if an upgrade changes that.

---

## 9. Rollback and incidents

| Situation | Action |
|---|---|
| Bad deploy | Deployments → previous production deployment → **Instant Rollback** |
| Agent misbehaving | Set `DRY_RUN=true` and redeploy (about a minute) |
| Suspected `MCP_AUTH_TOKEN` leak | Replace the variable and redeploy; the old token stops working |
| Suspected Google token leak | Revoke the app at myaccount.google.com/connections **first** (instant), then rotate |
| Stop everything | Settings → Deployment Protection → protect production, or delete the project |

Revoking Google access is the only action that takes effect instantly and does not depend on
Vercel; use it first when in doubt.

---

## 10. Limits

| Limit | Effect | Handling |
|---|---|---|
| 300 s per request (Hobby, Fluid compute) | A very slow Google call is cut off | Google calls time out after 30 s each; a cut-off write is reported as `DELIVERY_UNCERTAIN`, never retried |
| Cold starts | The first request after idle takes a few seconds longer | None needed; agents wait |
| Several instances | Two instances appending to the same doc at the same moment can join the texts on one line (README, "Known limits") | Accepted; rare at this traffic |
| Each cold start re-reads `GOOGLE_TOKEN_JSON` | One extra Google token refresh per cold start | Harmless: refresh tokens do not change on use |
| No ASGI lifespan guarantee | — | `PerRequestApp` (section 2) |

---

## 11. Checklist

**Code** (done)
- [x] `serverless.py`, `PerRequestApp`, `GET /healthz`, `GOOGLE_TOKEN_JSON` seeding
- [x] `vercel_app.py`, `[tool.vercel]`, `.vercelignore`
- [x] Railway and Docker files removed
- [x] Tests and ruff pass; local check without lifespan passes

**Google**
- [ ] Consent screen published to "In production"
- [ ] Separate `token-vercel.json` made with both scopes

**Vercel**
- [ ] Repository imported (Vercel's GitHub app has access to it)
- [ ] Fluid compute on, region chosen, Standard Deployment Protection
- [ ] Variables set for **Production** only; `MCP_AUTH_TOKEN` and `GOOGLE_TOKEN_JSON` marked Sensitive
- [ ] `ALLOWED_RECIPIENTS` and `ALLOWED_DOC_IDS` set
- [ ] `DRY_RUN=true` for the first deploy
- [ ] All checks in section 7 pass
- [ ] `DRY_RUN=false`, one live email and one live append succeed
- [ ] Local `token-vercel.json` deleted
