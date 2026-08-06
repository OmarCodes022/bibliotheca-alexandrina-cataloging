"""The MCP tool surface: thirteen thin calls into `Service`.

SPEC: "No publish tool. No conflict-resolution tool. No share-write of any
kind." The AI restructures the draft and produces the diff; overwriting the
department's share and adjudicating conflicts are human actions, enforced by
the tools not existing rather than by instruction. Adding a tool here that
writes to the share, resolves a conflict or publishes breaks that guarantee.
"""

from __future__ import annotations

import functools
import re
import threading

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError

from ..errors import BAError, Invalid, NotFound
from .auth import BearerTokenMiddleware

MCP_PATH = "/mcp"

INSTRUCTIONS = """Read and restructure the BA cataloging workspace: a staging
copy of the department's network share. Items are identified by integer id;
paths are mutable, so prefer ids everywhere except the get_tree convenience
argument. Every write lands in the workspace only. Publishing to the share and
resolving sync conflicts are human actions and have no tool here."""

_ABSOLUTE = re.compile(r"^([a-zA-Z]:|[/\\])")


def build_mcp(service) -> FastMCP:
    """A FastMCP server whose every tool calls `service` and nothing else."""
    mcp = FastMCP(name="ba-workspace", instructions=INSTRUCTIONS)
    _register_reads(mcp, service)
    _register_writes(mcp, service)
    return mcp


def build_app(service):
    """The streamable HTTP app for `service`, behind the bearer token gate."""
    http = build_mcp(service).http_app(path=MCP_PATH, transport="http")
    return BearerTokenMiddleware(http, service.cfg.mcp_token)


def serve_in_thread(service, host: str = "127.0.0.1", port: int = 8765) -> threading.Thread:
    """Start the MCP server on a daemon thread beside the web app.

    The returned thread carries `.server` (the uvicorn server, whose
    `should_exit` flag stops it) and `.url` (the endpoint clients connect to).
    """
    import uvicorn

    config = uvicorn.Config(build_app(service), host=host, port=port, log_level="warning")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, name="ba-mcp", daemon=True)
    thread.server = server
    thread.url = f"http://{host}:{port}{MCP_PATH}"
    thread.start()
    return thread


# ------------------------------------------------------------- plumbing -----
def clean_errors(fn):
    """Turn service exceptions into tool errors the model can act on."""

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except BAError as exc:
            raise ToolError(f"{exc.code}: {exc}") from None
        except ImportError as exc:
            raise ToolError(f"unavailable: {exc}") from None

    return wrapper


def resolve_path(service, path: str | None) -> int:
    """Item id for a workspace-relative path. Absent or '.' means the root.

    Absolute paths are refused outright and `..` is refused by `find_by_path`,
    so no argument here can name anything outside the workspace.
    """
    rel = (path or "").strip()
    if not rel or rel == ".":
        return service.root()["id"]
    if _ABSOLUTE.match(rel):
        raise Invalid(f"Path must be relative to the workspace root: {path!r}")
    node = service.find_by_path(rel)
    if node is None:
        raise NotFound(f"No item at path {rel!r}.")
    return node["id"]


# ---------------------------------------------------------------- reads -----
def _register_reads(mcp: FastMCP, service) -> None:
    @mcp.tool
    @clean_errors
    def get_tree(path: str | None = None, depth: int = 1) -> dict:
        """Browse the workspace tree at a folder path (omit for the root)."""
        return service.get_tree(resolve_path(service, path), depth)

    @mcp.tool
    @clean_errors
    def get_item(id: int) -> dict:
        """Look up one item by id: name, path, kind, status."""
        return service.get_item(id)

    @mcp.tool
    @clean_errors
    def find_items(query: str) -> list[dict]:
        """Search items whose name or path contains the query text."""
        return service.find_items(query)

    @mcp.tool
    @clean_errors
    def get_history(id: int) -> list[dict]:
        """Version history for an item, newest first."""
        return service.get_history(id)

    @mcp.tool
    @clean_errors
    def get_conflicts() -> list[dict]:
        """Open sync conflicts. Only a human can resolve these."""
        return service.get_conflicts()

    @mcp.tool
    @clean_errors
    def diff_vs_share() -> dict:
        """What the pending publish would change on the share. Read-only."""
        return service.diff_vs_share()


# --------------------------------------------------------------- writes -----
def _register_writes(mcp: FastMCP, service) -> None:
    @mcp.tool
    @clean_errors
    def create_folder(parent_id: int, name: str) -> dict:
        """Create a folder in the workspace under an existing folder."""
        return service.create_folder(parent_id, name)

    @mcp.tool
    @clean_errors
    def move_item(id: int, new_parent_id: int) -> dict:
        """Move an item under another folder, keeping its id and history."""
        return service.move_item(id, new_parent_id)

    @mcp.tool
    @clean_errors
    def rename_item(id: int, new_name: str) -> dict:
        """Rename an item in place, keeping its id and history."""
        return service.rename_item(id, new_name)

    @mcp.tool
    @clean_errors
    def soft_delete(id: int) -> dict:
        """Mark an item deleted in the workspace. Reversible with restore."""
        return service.soft_delete(id)

    @mcp.tool
    @clean_errors
    def restore(id: int) -> dict:
        """Undo a soft delete, bringing the item and its content back."""
        return service.restore_item(id)

    @mcp.tool
    @clean_errors
    def set_nav_page(slug: str, title: str, body: str) -> dict:
        """Create or update a portal nav page. Body is markdown with [[id]] links."""
        return service.set_nav_page(slug, title, body)

    @mcp.tool
    @clean_errors
    def retarget_link(link_id: int, target_item_id: int) -> dict:
        """Point an existing document link at a different item."""
        return service.retarget_link(link_id, target_item_id)
