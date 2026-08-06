"""FastMCP server over the service layer.

Streamable HTTP in the same process as the web app, gated by the bearer token
from config. It wraps `Service` and owns no logic of its own.
"""

from __future__ import annotations

from .auth import BearerTokenMiddleware
from .server import MCP_PATH, build_app, build_mcp, serve_in_thread

__all__ = ["BearerTokenMiddleware", "MCP_PATH", "build_app", "build_mcp", "serve_in_thread"]
