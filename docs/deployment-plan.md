# Deployment plan: Workspace Actions MCP on Railway

Goal: run the server in HTTP mode on Railway at a public HTTPS URL, such as
`https://workspace-actions-mcp.up.railway.app/mcp`, so agents that can only reach a public URL can
use `send_email` and `append_to_google_doc`.

**Contents:** [Summary](#1-summary) · [Blockers](#2-what-blocks-a-deploy-today) ·
[Code changes](#3-code-changes) · [Files to add](#4-files-to-add) ·
[Google setup](#5-google-setup) · [Railway setup](#6-railway-setup) ·
[Rollout](#7-rollout) · [Verify](#8-verify) · [Operate](#9-operate) ·
[Rollback and incidents](#10-rollback-and-incidents) · [Checklist](#11-checklist)

---

## 1. Summary

| Item | Decision |
|---|---|
| Build | `Dockerfile` based on the official `uv` image, `uv sync --frozen --no-dev` |
| Process | `workspace-actions-mcp --transport http`, one replica |
| Listen address | `0.0.0.0`, port from Railway's `PORT` variable |
| Public access | Railway domain, TLS terminated by Railway's edge |
| Client auth | Existing bearer token (`MCP_AUTH_TOKEN`) |
| Google auth | Sign in **locally** once, store `token.json` as a sealed Railway variable, written to disk at startup |
| Persistence | None required. A volume is optional (see 6.4) |
| Health check | New unauthenticated `GET /healthz` that returns 200 |
| First release | `DRY_RUN=true`, allowlists set, then switch to `DRY_RUN=false` |

The server is moving from "loopback only, on my computer" to "reachable from the internet". The
bearer token becomes the only thing standing between the internet and your Gmail, so the allowlists
in section 6.3 are **required**, not optional.

---

## 2. What blocks a deploy today

| # | Blocker | Where | Fix |
|---|---|---|---|
| 1 | uvicorn binds to `127.0.0.1`, hard-coded. Railway's proxy cannot reach it. | [`__main__.py:17`](../src/workspace_actions_mcp/__main__.py#L17) | 3.1 |
| 2 | Port comes from `MCP_HTTP_PORT`; Railway injects `PORT`. | [`config.py:394`](../src/workspace_actions_mcp/config.py#L394) | 3.1 (or set the domain's target port to 8765) |
| 3 | Google sign-in opens a browser and writes `token.json`. Neither exists on Railway, and the container disk is wiped on each deploy. | [`auth.py`](../src/workspace_actions_mcp/auth.py) | 3.2 |
| 4 | Every request without the bearer token gets 401, so Railway's health check always fails. | [`http_app.py`](../src/workspace_actions_mcp/http_app.py) | 3.3 |
| 5 | The SDK rejects unknown `Host` headers with 421. The Railway hostname must be allowed. | `MCP_ALLOWED_HOSTS` | 6.3 (config only) |
| 6 | `credentials.json`, `token.json` and `.env` sit in the project root and would be uploaded by `railway up` or `docker build` without ignore files. | project root | 4.2 |
| 7 | ~~The project is not a git repository.~~ Done: pushed to the public repository `barath968/mcp-server_reviews_grow`. | — | 6.1 |

---

## 3. Code changes

Keep every change backwards compatible: with no new variables set, local stdio and local HTTP mode
must behave exactly as today.

### 3.1 Configurable bind host and Railway's `PORT`

The architecture doc says the host is "deliberately not configurable". That rule protects a
desktop install; a container behind Railway's proxy needs `0.0.0.0`. Keep loopback as the default
and make the exception explicit.

[`config.py`](../src/workspace_actions_mcp/config.py):

```python
mcp_http_host: str = "127.0.0.1"
# Railway (and most PaaS) inject PORT. It wins over MCP_HTTP_PORT when set.
port: int | None = Field(default=None, ge=1, le=65535)

def http_port(self) -> int:
    return self.port or self.mcp_http_port
```

[`__main__.py`](../src/workspace_actions_mcp/__main__.py): replace `HTTP_HOST` with
`settings.mcp_http_host`, and `settings.mcp_http_port` with `settings.http_port()`. Log a warning at
startup when the host is not loopback:

```python
if settings.mcp_http_host not in ("127.0.0.1", "::1", "localhost"):
    logger.warning("Listening on %s: the bearer token is the only access control.", ...)
```

Also update:

- [`tests/test_http.py:139`](../tests/test_http.py#L139): keep the default assertion, add one for
  `MCP_HTTP_HOST=0.0.0.0` and one for `PORT` overriding `MCP_HTTP_PORT`.
- [`docs/architecture.md`](architecture.md) section 6.2 and the README settings table.

### 3.2 Load the Google token from an environment variable

Add a setting `GOOGLE_TOKEN_JSON` (`SecretStr | None`). At startup, before the server is created:

1. If `GOOGLE_TOKEN_JSON` is set, parse it, check it holds a `refresh_token` and both scopes in
   `SCOPES`, and write it with the existing `_save_token()` (atomic, mode 0600). Keep an existing
   file with the same refresh token (it may hold a newer access token); replace one with a
   different refresh token, so rotating the variable takes effect even on a volume.
2. If it is set but is not valid JSON, or is missing a scope, raise `ConfigError`. This keeps the
   "fail closed" principle: a broken secret stops startup instead of failing on the first call.
3. Never log its value. `SecretStr` and `hide_input_in_errors=True` already cover the settings
   error path.

Why this works without a volume: `token.json` (from `Credentials.to_json()`) contains the
`client_id`, `client_secret` and `refresh_token`. Google refresh tokens do not rotate on use, so
each new container re-seeds from the variable and refreshes the access token on the first call.
`credentials.json` is **not** needed on the server: it is only used by the `auth` command.

Tests: seeding writes the file; an existing file with the same refresh token is kept, one with a
different refresh token is replaced; bad JSON and a missing scope
each give a `ConfigError`; the value never appears in logs or error text.

### 3.3 Health endpoint

In `BearerTokenMiddleware.__call__`, before the token check:

```python
if scope["path"] == "/healthz" and scope["method"] == "GET":
    await _send_json(send, 200, b'{"status": "ok"}')
    return
```

It must return nothing about configuration, the Google account or dry-run state. It runs before
the SDK's Host check, so Railway's health checker (which sends `Host: healthcheck.railway.app`)
does not need to be in `MCP_ALLOWED_HOSTS`.

Tests: `/healthz` returns 200 with no token; `/mcp` still returns 401 with no token; `POST /healthz`
returns 401.

### 3.4 Run the checks

```bash
uv run pytest
uv run ruff check .
```

---

## 4. Files to add

### 4.1 `Dockerfile`

```dockerfile
FROM ghcr.io/astral-sh/uv:python3.12-bookworm-slim

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    PYTHONUNBUFFERED=1

WORKDIR /app

# Dependencies first, so code changes reuse the cached layer.
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --no-install-project

COPY src ./src
RUN uv sync --frozen --no-dev

RUN useradd --create-home --uid 10001 app \
 && mkdir -p /data \
 && chown app:app /data
USER app

ENV MCP_HTTP_HOST=0.0.0.0 \
    GOOGLE_TOKEN_PATH=/data/token.json

CMD ["/app/.venv/bin/workspace-actions-mcp", "--transport", "http"]
```

Notes:

- `README.md` is copied because `pyproject.toml` names it as the package readme, and hatchling
  fails without it.
- Python 3.12 is inside the supported range (`>=3.10`). Pin whatever version you test with locally.
- Run as a non-root user. `/data` is where the token is written; it doubles as a volume mount
  point if you add one later.

### 4.2 `.dockerignore` and `.railwayignore`

Same content in both. `railway up` honours `.gitignore` and `.railwayignore`; Docker only honours
`.dockerignore`. Having all three is deliberate.

```gitignore
# Secrets: must never reach the image or Railway's build context
.env
.env.*
credentials*.json
client_secret*.json
token*.json

# Not needed to run
.venv/
**/__pycache__/
*.py[cod]
.pytest_cache/
.ruff_cache/
tests/
examples/
docs/
.git/
```

After the first build, confirm in the build log that no `credentials.json` or `token.json` was sent
(or run `docker build` locally and `docker run --rm IMAGE ls -la /app`).

### 4.3 `railway.json`

Config as code, so the settings are reviewed with the code:

```json
{
  "$schema": "https://railway.com/railway.schema.json",
  "build": {
    "builder": "DOCKERFILE",
    "dockerfilePath": "Dockerfile"
  },
  "deploy": {
    "numReplicas": 1,
    "healthcheckPath": "/healthz",
    "healthcheckTimeout": 60,
    "restartPolicyType": "ON_FAILURE",
    "restartPolicyMaxRetries": 5
  }
}
```

**One replica.** Two copies appending to the same doc at the same moment can merge the texts onto
one line (README, "Known limits"). The service is low traffic; one replica is enough.

---

## 5. Google setup

Do this once, on your own computer.

### 5.1 Take the OAuth consent screen out of "Testing"

In "Testing" status, Google expires refresh tokens after **7 days**. On a server nobody re-runs
`auth` by hand, so the deploy would silently break every week.

In Google Cloud console → **OAuth consent screen** → **Publish app** → "In production". For your
own account you do not need Google's verification: you will see an "unverified app" warning at
sign-in, which you can accept for your own account. Both scopes (`gmail.send`, `documents`) are
"sensitive", not "restricted", so this works.

### 5.2 Produce a fresh token

```bash
uv run workspace-actions-mcp auth
```

Tick both boxes. If it says "Already signed in" and the token was created while the app was in
Testing, delete the token file and sign in again, so the new refresh token is not on the 7-day
clock.

Use a **dedicated token for Railway**, not the one your desktop agents use. Then revoking one does
not break the other. Point `GOOGLE_TOKEN_PATH` at a different file for this step, for example:

```bash
# PowerShell
$env:GOOGLE_TOKEN_PATH = "$HOME\.config\workspace-actions-mcp\token-railway.json"
uv run workspace-actions-mcp auth
```

The value of this file is what goes into `GOOGLE_TOKEN_JSON` in 6.3. Delete the local copy once it
is stored in Railway.

---

## 6. Railway setup

### 6.1 Source

Choose one:

- **GitHub (recommended).** Create the Railway service from the repository
  `barath968/mcp-server_reviews_grow` (branch `main`). Every push to `main` deploys.

  The repository is **public**. That is safe because the server's protection comes from values
  kept only in Railway's variables (`MCP_AUTH_TOKEN`, `GOOGLE_TOKEN_JSON` and the allowlists), not
  from the code being hidden. To keep it that way:

  - Never commit `.env`, `credentials*.json` or `token*.json`. The `.gitignore` blocks them; still
    run `git status` before each commit. If a secret is ever pushed, **revoke it at once**:
    deleting it in a later commit does not remove it from the history.
  - Put no real values in `railway.json` or `.env.example`. Recipient addresses and document IDs
    go only in Railway's variables.
  - Leave Railway's **PR environments** off (the default), so a pull request from someone else
    cannot start a deployment.
- **CLI.** `npm i -g @railway/cli`, `railway login`, `railway init`, `railway up`. Deploys the local
  folder as it is; relies on the ignore files in 4.2.

### 6.2 Networking

Service → **Settings** → **Networking** → **Generate Domain**. Note the hostname, for example
`workspace-actions-mcp.up.railway.app`. If you use a custom domain instead, use that hostname
everywhere below.

### 6.3 Variables

Service → **Variables**. Mark the two secrets as **sealed** so they cannot be read back in the
dashboard.

| Variable | Value | Notes |
|---|---|---|
| `MCP_AUTH_TOKEN` | output of `python -c "import secrets; print(secrets.token_urlsafe(32))"` | **Sealed.** New value, not the one in your local `.env` |
| `GOOGLE_TOKEN_JSON` | contents of `token-railway.json` from 5.2 | **Sealed.** Paste the whole JSON on one line |
| `MCP_ALLOWED_HOSTS` | `workspace-actions-mcp.up.railway.app` | Exact hostname, no `https://`, no path. Or `${{RAILWAY_PUBLIC_DOMAIN}}` |
| `ALLOWED_RECIPIENTS` | e.g. `you@example.com,@yourcompany.com` | **Required for this deploy** |
| `ALLOWED_DOC_IDS` | the document IDs agents may append to | **Required for this deploy** |
| `MAX_RECIPIENTS` | `5` | Lower than the default is fine |
| `DRY_RUN` | `true` | Change to `false` in rollout step 4 |
| `LOG_LEVEL` | `INFO` | Never `DEBUG` in production |

Set by the Dockerfile, no need to add: `MCP_HTTP_HOST=0.0.0.0`, `GOOGLE_TOKEN_PATH=/data/token.json`.
Set by Railway: `PORT`.

Do **not** set `GOOGLE_CREDENTIALS_PATH`, and do not upload `credentials.json`.

The startup log line shows how many entries each allowlist has. A misspelled variable name is
ignored, so read that line after every variable change.

### 6.4 Volume (optional)

Not needed for correctness (see 3.2). Add one only if you want refreshed access tokens to survive
restarts, which saves one Google call per restart. Mount it at `/data`. A volume also limits the
service to one replica, which matches 4.3.

---

## 7. Rollout

1. **Merge the code changes** (section 3) and the new files (section 4). Tests and ruff pass.
2. **Local container check:**

   ```bash
   docker build -t wa-mcp .
   docker run --rm -p 8765:8765 -e PORT=8765 -e DRY_RUN=true \
     -e MCP_AUTH_TOKEN=... -e GOOGLE_TOKEN_JSON="$(cat token-railway.json)" \
     -e ALLOWED_RECIPIENTS=you@example.com -e ALLOWED_DOC_IDS=... wa-mcp
   ```

   Then run [`examples/custom_agent.py`](../examples/custom_agent.py) in HTTP mode against
   `http://127.0.0.1:8765/mcp`. Both tools return `"status": "dry_run"`.
3. **Deploy to Railway with `DRY_RUN=true`.** Run every check in section 8.
4. **Switch to live.** Set `DRY_RUN=false`. Railway redeploys. Send one email to yourself and append
   one line to a test document.
5. **Connect real agents** with URL `https://<hostname>/mcp` and header
   `Authorization: Bearer <MCP_AUTH_TOKEN>`. Keep tool approval on in every client that has it.

---

## 8. Verify

Replace `$HOST` and `$TOKEN`.

| Check | Command | Expected |
|---|---|---|
| Health | `curl -i https://$HOST/healthz` | `200`, `{"status": "ok"}` |
| No token | `curl -i -X POST https://$HOST/mcp` | `401` |
| Wrong token | `curl -i -X POST https://$HOST/mcp -H "Authorization: Bearer wrong"` | `401` |
| Plain HTTP | `curl -i http://$HOST/mcp` | Redirect to HTTPS or refused, never served |
| Tool list | example agent in HTTP mode | Both tools listed |
| Dry run | example agent: `send_email` to an allowed address | `"status": "dry_run"` |
| Allowlist | `send_email` to an address not in `ALLOWED_RECIPIENTS` | `RECIPIENT_NOT_ALLOWED` |
| Doc allowlist | `append_to_google_doc` to a doc not in `ALLOWED_DOC_IDS` | `DOC_NOT_ALLOWED` |
| Startup log | Railway → Deployments → logs | `transport=http dry_run=True allowed_recipients=N allowed_doc_ids=M`, no "is empty" warnings, no token values |

If the tool list fails with **421**, `MCP_ALLOWED_HOSTS` does not match the `Host` header exactly.
If calls fail with **`AUTH_REQUIRED`**, `GOOGLE_TOKEN_JSON` is missing, malformed, or the token was
revoked or expired (see 5.1).

---

## 9. Operate

- **Logs.** The server logs to stderr; Railway collects it. Each tool call logs its outcome, never
  the email body or document text.
- **Cost.** One small always-on service. No database, no volume needed.
- **Rotate `MCP_AUTH_TOKEN`** when anyone who had it no longer needs it, and at least every 90 days.
  Generate a new one, update the variable, then update each agent.
- **Rotate the Google token** when it may have leaked: revoke at
  [myaccount.google.com/connections](https://myaccount.google.com/connections), run 5.2 again,
  update `GOOGLE_TOKEN_JSON`.
- **Upgrades.** `uv lock --upgrade`, run the tests, deploy with `DRY_RUN=true` first if the `mcp`
  major version changed.
- **Watch for** `AUTH_REQUIRED` (token problem), `RATE_LIMITED` (Gmail quota), repeated `401`s
  from unknown IPs (someone probing the URL; rotate the token if any succeed).

---

## 10. Rollback and incidents

| Situation | Action |
|---|---|
| Bad deploy | Railway → Deployments → previous deployment → **Redeploy** |
| Agent misbehaving, sending wrong things | Set `DRY_RUN=true` (takes effect on redeploy, about a minute) |
| Suspected `MCP_AUTH_TOKEN` leak | Replace the variable immediately; old token stops working on redeploy |
| Suspected Google token leak | Revoke the app at myaccount.google.com/connections **first** (instant), then rotate |
| Stop everything | Remove the service's public domain, or scale to 0 replicas |

Revoking Google access is the only action that takes effect instantly and does not depend on
Railway; use it first when in doubt.

---

## 11. Checklist

**Code**
- [ ] 3.1 `MCP_HTTP_HOST` and `PORT` support, default still loopback
- [ ] 3.2 `GOOGLE_TOKEN_JSON` seeding, fails closed on bad input
- [ ] 3.3 `GET /healthz` without auth
- [ ] Tests and ruff pass; README and architecture doc updated
- [ ] 4.1 `Dockerfile`, 4.2 `.dockerignore` and `.railwayignore`, 4.3 `railway.json`

**Google**
- [ ] Consent screen published to "In production"
- [ ] Dedicated `token-railway.json` created with both scopes

**Railway**
- [ ] Source connected (public GitHub repo, PR environments off)
- [ ] Domain generated; `MCP_ALLOWED_HOSTS` matches it
- [ ] Sealed `MCP_AUTH_TOKEN` and `GOOGLE_TOKEN_JSON`
- [ ] `ALLOWED_RECIPIENTS` and `ALLOWED_DOC_IDS` set
- [ ] `DRY_RUN=true` for first deploy
- [ ] Build context contains no secrets
- [ ] All checks in section 8 pass
- [ ] `DRY_RUN=false`, one live email and one live append succeed
- [ ] Local `token-railway.json` deleted
