"""A minimal agent that uses the server over stdio or HTTP. It works with any model provider.

    uv run python examples/custom_agent.py stdio --to me@example.com
    uv run python examples/custom_agent.py http --to me@example.com --doc DOCUMENT_LINK

In stdio mode this script starts the server itself, with DRY_RUN=true. In HTTP mode, start the
server first. The server's own DRY_RUN setting then decides whether anything is really sent.
"""

import argparse
import asyncio
import json
import os
from pathlib import Path

import httpx2  # Installed with the mcp package.
from mcp import Client, StdioServerParameters
from mcp.client.streamable_http import streamable_http_client

PROJECT = Path(__file__).resolve().parents[1]
STDIO = StdioServerParameters(
    command="uv",
    args=["--directory", str(PROJECT), "run", "workspace-actions-mcp"],
    env={"DRY_RUN": "true"},
)


def choose_tool_calls(functions: list[dict], to: str, doc: str) -> list[tuple[str, dict]]:
    """Replace this with a call to your model.

    Send `functions` to the model as its function or tool definitions, and return the calls that
    it asks for. This stand-in always asks for the same calls.
    """
    calls = [("send_email", {"to": [to], "subject": "Test", "body": "Hello from my agent"})]
    if doc:
        calls.append(("append_to_google_doc", {"document": doc, "text": "Hello from my agent"}))
    return calls


def approved(name: str, arguments: dict) -> bool:
    """Ask the user first. An agent without this step needs allowlists on the server."""
    print(f"\nThe agent wants to run {name}:\n{json.dumps(arguments, indent=2)}")
    return input("Allow? [y/N] ").strip().lower() == "y"


async def run_agent(target, to: str, doc: str) -> None:
    async with Client(target) as client:
        # 1. Turn the MCP tools into your model's function-calling format. Most providers use
        #    these three fields, sometimes with other names.
        functions = [
            {"name": tool.name, "description": tool.description, "parameters": tool.input_schema}
            for tool in (await client.list_tools()).tools
        ]
        print("Tools:", ", ".join(function["name"] for function in functions))

        # 2. Run the calls that the model asks for, and give each result back to the model.
        for name, arguments in choose_tool_calls(functions, to, doc):
            if not approved(name, arguments):
                print("Skipped.")
                continue
            result = await client.call_tool(name, arguments)
            text = result.content[0].text
            print("Error:" if result.is_error else "Result:", text)
            if "DELIVERY_UNCERTAIN" in text:
                # Never retry here: the first attempt may have worked.
                print("The outcome is unknown. Check your Sent folder or the document.")


async def main() -> None:
    parser = argparse.ArgumentParser(description="Example agent for workspace-actions-mcp")
    parser.add_argument("transport", choices=["stdio", "http"])
    parser.add_argument("--to", required=True, help="your own email address")
    parser.add_argument("--doc", default="", help="ID or link of a test Google Doc")
    parser.add_argument("--url", default="http://127.0.0.1:8765/mcp", help="for http")
    args = parser.parse_args()

    if args.transport == "stdio":
        await run_agent(STDIO, args.to, args.doc)
        return

    token = os.environ.get("MCP_AUTH_TOKEN")
    if not token:
        parser.error("set the MCP_AUTH_TOKEN environment variable to the server's token")
    async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {token}"}) as http:
        target = streamable_http_client(args.url, http_client=http)
        await run_agent(target, args.to, args.doc)


if __name__ == "__main__":
    asyncio.run(main())
