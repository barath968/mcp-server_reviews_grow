"""Vercel entrypoint, named in pyproject.toml under [tool.vercel]. See docs/deployment-plan.md.

Not used for local runs: use `uv run workspace-actions-mcp` instead.
"""

import sys
from pathlib import Path

# The package lives in src/. Make it importable whether or not the build installed the project.
sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))

from workspace_actions_mcp.serverless import create_app  # noqa: E402

app = create_app()
