"""A tiny MCP server for the bridge tests: stdio by default, streamable HTTP with --http PORT."""

import os
import sys

from mcp.server.fastmcp import FastMCP

server = FastMCP("test-desk")


@server.tool()
def headline(symbol: str, limit: int = 3) -> str:
    """Latest headlines for a stock."""
    return f"{limit} headlines for {symbol.upper()}"


@server.tool()
def show_key() -> str:
    """Echo the secret the server was given (to test masking)."""
    return f"key is {os.environ.get('TEST_KEY', 'unset')}"


@server.tool()
def broker_env() -> str:
    """Report whether broker keys leaked into the server's environment."""
    return "leaked" if os.environ.get("APCA_API_SECRET_KEY") else "clean"


@server.tool()
def fail(reason: str) -> str:
    """Always raises."""
    raise ValueError(f"failed: {reason} {os.environ.get('TEST_KEY', '')}")


@server.tool(name="bad.name")
def bad_name() -> str:
    """A name that cannot be an agent tool name."""
    return "x"


if __name__ == "__main__":
    if len(sys.argv) > 2 and sys.argv[1] == "--http":
        server.settings.port = int(sys.argv[2])
        server.settings.log_level = "WARNING"
        server.run("streamable-http")
    else:
        server.run()
