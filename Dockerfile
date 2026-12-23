# check=skip=SecretsUsedInArgOrEnv
# Image for hosting platforms such as Railway. See docs/deployment-plan.md.
# The skip above: GOOGLE_TOKEN_PATH is a file path, not a secret. Secrets come from the platform.
FROM ghcr.io/astral-sh/uv:python3.12-bookworm-slim

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    PYTHONUNBUFFERED=1

WORKDIR /app

# Dependencies first, so code changes reuse the cached layer.
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --no-install-project

COPY src ./src
RUN uv sync --frozen --no-dev

# Run as a non-root user. /data holds the Google token, and can be a volume mount point.
RUN useradd --create-home --uid 10001 app \
 && mkdir -p /data \
 && chown app:app /data
USER app

# Railway sets PORT. GOOGLE_TOKEN_JSON and MCP_AUTH_TOKEN come from the platform's secrets.
ENV MCP_HTTP_HOST=0.0.0.0 \
    GOOGLE_TOKEN_PATH=/data/token.json

CMD ["/app/.venv/bin/workspace-actions-mcp", "--transport", "http"]
