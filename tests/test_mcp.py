"""The MCP surface.

Two things are being tested here. The ordinary one: every tool is a faithful
call into `Service`, and its writes really land in the workspace and the
database. The important one: the tool set is exactly the spec table, because
that set is the only thing standing between an AI session and the department's
live share.
"""

from __future__ import annotations

import asyncio
import json
import socket
import time

import httpx
import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError

from ba.mcp import build_mcp, serve_in_thread
from ba.service import links

SPEC_TOOLS = {
    # read
    "get_tree", "get_item", "find_items", "get_history", "get_conflicts", "diff_vs_share",
    # write (workspace)
    "create_folder", "move_item", "rename_item", "soft_delete", "restore",
    "set_nav_page", "retarget_link",
}


# ------------------------------------------------------------- fixtures -----
@pytest.fixture
def mcp(svc):
    return build_mcp(svc)


def build(svc):
    """A small tree: /docs/manuals/rda.txt, /docs/notes.md, /archive/."""
    root = svc.root()["id"]
    docs = svc.create_folder(root, "docs")["id"]
    manuals = svc.create_folder(docs, "manuals")["id"]
    archive = svc.create_folder(root, "archive")["id"]
    rda = svc.create_file(manuals, "rda.txt", b"RDA guidance\n")["id"]
    notes = svc.create_file(docs, "notes.md", b"# Notes\n")["id"]
    return dict(root=root, docs=docs, manuals=manuals, archive=archive, rda=rda, notes=notes)


def call(mcp, tool, **args):
    """Invoke a tool in-process through a real MCP client."""

    async def go():
        async with Client(mcp) as client:
            return (await client.call_tool(tool, args)).data

    return asyncio.run(go())


def tool_names(mcp) -> set[str]:
    async def go():
        async with Client(mcp) as client:
            return {t.name for t in await client.list_tools()}

    return asyncio.run(go())


# ------------------------------------------------------- the tool set -------
def test_the_tool_set_is_exactly_the_spec_table(mcp):
    """SPEC: "No publish tool. No conflict-resolution tool. No share-write of
    any kind. The AI can restructure the draft and produce the diff;
    overwriting the department's share and adjudicating conflicts are human
    actions, enforced by the tools not existing rather than by instruction."

    So this is the enforcement, not a smoke test: any new tool fails here.
    """
    names = tool_names(mcp)
    assert names == SPEC_TOOLS
    assert len(names) == 13

    # `diff_vs_share` is the one tool the spec table allows to name the share,
    # and it only reads. Nothing else may even sound like a share write.
    suspects = names - {"diff_vs_share"}
    for word in ("publish", "resolve", "rollback", "share", "sync"):
        offenders = {n for n in suspects if word in n}
        assert not offenders, f"tool name contains {word!r}: {offenders}"

    for gone in ("publish", "resolve_conflict", "rollback", "sync", "import_share",
                 "replace_content", "restore_version"):
        assert gone not in names


# ------------------------------------------------------------ read tools ----
def test_get_tree_defaults_to_the_root(mcp, svc):
    build(svc)
    tree = call(mcp, "get_tree", depth=2)
    assert tree["parent_id"] is None and tree["path"] == ""
    assert {c["name"] for c in tree["children"]} == {"docs", "archive"}
    docs = next(c for c in tree["children"] if c["name"] == "docs")
    assert {c["name"] for c in docs["children"]} == {"manuals", "notes.md"}


def test_get_tree_by_path(mcp, svc):
    ids = build(svc)
    tree = call(mcp, "get_tree", path="docs/manuals", depth=1)
    assert tree["id"] == ids["manuals"]
    assert [c["name"] for c in tree["children"]] == ["rda.txt"]
    # Leading and trailing slashes inside the workspace still resolve.
    assert call(mcp, "get_tree", path="docs/")["id"] == ids["docs"]


def test_get_tree_bogus_path_errors_cleanly(mcp, svc):
    build(svc)
    with pytest.raises(ToolError) as err:
        call(mcp, "get_tree", path="docs/nowhere")
    assert "not_found" in str(err.value)
    assert "Traceback" not in str(err.value)


@pytest.mark.parametrize("bad", ["/etc/passwd", "C:/Windows", "\\\\server\\share", "//srv/x"])
def test_get_tree_refuses_absolute_paths(mcp, svc, bad):
    build(svc)
    with pytest.raises(ToolError) as err:
        call(mcp, "get_tree", path=bad)
    assert "invalid" in str(err.value)


@pytest.mark.parametrize("bad", ["..", "../..", "docs/../../etc"])
def test_get_tree_refuses_parent_traversal(mcp, svc, bad):
    build(svc)
    with pytest.raises(ToolError) as err:
        call(mcp, "get_tree", path=bad)
    assert "path_safety" in str(err.value)


def test_get_item(mcp, svc):
    ids = build(svc)
    item = call(mcp, "get_item", id=ids["rda"])
    assert item["name"] == "rda.txt"
    assert item["path"] == "docs/manuals/rda.txt"
    assert item["is_dir"] == 0 and item["status"] == "active"


def test_get_item_unknown_is_a_clean_error(mcp, svc):
    with pytest.raises(ToolError) as err:
        call(mcp, "get_item", id=9999)
    assert str(err.value).startswith("not_found:")


def test_find_items(mcp, svc):
    build(svc)
    hits = call(mcp, "find_items", query="rda")
    assert [h["name"] for h in hits] == ["rda.txt"]
    assert call(mcp, "find_items", query="zzz") == []


def test_get_history(mcp, svc):
    ids = build(svc)
    svc.replace_content(ids["rda"], b"RDA guidance, 2nd ed\n")
    history = call(mcp, "get_history", id=ids["rda"])
    assert len(history) == 2
    assert [h["origin"] for h in history] == ["workspace_edit", "workspace_edit"]
    assert history[0]["id"] > history[1]["id"], "newest first"


def test_get_conflicts_is_empty_on_a_clean_workspace(mcp, svc):
    build(svc)
    assert call(mcp, "get_conflicts") == []


def test_diff_vs_share_is_read_only(svc):
    pytest.importorskip("ba.service.publish", reason="publish module not built yet")
    build(svc)
    diff = call(build_mcp(svc), "diff_vs_share")
    assert isinstance(diff, dict)


def test_tools_whose_module_is_missing_error_cleanly(mcp, svc):
    """A half-built service must not leak an ImportError traceback."""
    try:
        import ba.service.publish  # noqa: F401
    except ImportError:
        with pytest.raises(ToolError) as err:
            call(mcp, "diff_vs_share")
        assert str(err.value).startswith("unavailable:")


# ----------------------------------------------------------- write tools ----
def test_create_folder_mutates_workspace_and_db(mcp, svc):
    ids = build(svc)
    made = call(mcp, "create_folder", parent_id=ids["docs"], name="reports")
    assert svc.get_item(made["id"])["path"] == "docs/reports"
    assert (svc.cfg.workspace / "docs/reports").is_dir()
    assert [c["name"] for c in svc.list_children(ids["docs"])] == ["manuals", "reports", "notes.md"]


def test_move_item_mutates_workspace_and_db(mcp, svc):
    ids = build(svc)
    call(mcp, "move_item", id=ids["manuals"], new_parent_id=ids["archive"])
    assert svc.get_item(ids["manuals"])["path"] == "archive/manuals"
    assert svc.get_item(ids["rda"])["path"] == "archive/manuals/rda.txt"
    assert (svc.cfg.workspace / "archive/manuals/rda.txt").read_bytes() == b"RDA guidance\n"
    assert not (svc.cfg.workspace / "docs/manuals").exists()


def test_rename_item_mutates_workspace_and_db(mcp, svc):
    ids = build(svc)
    call(mcp, "rename_item", id=ids["rda"], new_name="rda-2024.txt")
    assert svc.get_item(ids["rda"])["name"] == "rda-2024.txt"
    assert (svc.cfg.workspace / "docs/manuals/rda-2024.txt").exists()
    assert not (svc.cfg.workspace / "docs/manuals/rda.txt").exists()


def test_soft_delete_and_restore_round_trip(mcp, svc):
    ids = build(svc)
    call(mcp, "soft_delete", id=ids["docs"])
    assert svc.get_item(ids["docs"])["status"] == "deleted"
    assert svc.get_item(ids["rda"])["status"] == "deleted"
    assert not (svc.cfg.workspace / "docs").exists()

    call(mcp, "restore", id=ids["docs"])
    assert svc.get_item(ids["docs"])["status"] == "active"
    assert svc.get_item(ids["rda"])["status"] == "active"
    assert (svc.cfg.workspace / "docs/manuals/rda.txt").read_bytes() == b"RDA guidance\n"


def test_set_nav_page_writes_a_page(svc):
    pytest.importorskip("ba.service.navpages", reason="navpages module not built yet")
    ids = build(svc)
    page = call(build_mcp(svc), "set_nav_page", slug="handbook",
                title="Handbook", body=f"See [[{ids['rda']}]].")
    assert page["slug"] == "handbook"
    stored = svc.get_nav_page("handbook")
    assert stored["title"] == "Handbook"
    assert f"[[{ids['rda']}]]" in stored["body"]
    assert [link["target_item"] for link in svc.links_to(ids["rda"])] == [ids["rda"]]


def test_retarget_link_repoints_a_link(svc):
    pytest.importorskip("ba.service.links", reason="links module not built yet")
    ids = build(svc)
    link = links.record_link(svc.ctx, source_item=ids["notes"], anchor_text="see also")
    call(build_mcp(svc), "retarget_link", link_id=link["id"], target_item_id=ids["rda"])
    row = svc.ctx.conn.execute("SELECT * FROM links WHERE id = ?", (link["id"],)).fetchone()
    assert row["target_item"] == ids["rda"]
    assert [t["id"] for t in svc.links_to(ids["rda"])] == [link["id"]]


# ---------------------------------------------------------- clean errors ----
def test_move_into_own_subtree_is_a_clean_tool_error(mcp, svc):
    ids = build(svc)
    with pytest.raises(ToolError) as err:
        call(mcp, "move_item", id=ids["docs"], new_parent_id=ids["manuals"])
    message = str(err.value)
    assert message.startswith("invalid:")
    assert "inside itself" in message
    assert "Traceback" not in message and "ba/service" not in message
    assert svc.get_item(ids["docs"])["path"] == "docs", "the refused move changed nothing"


def test_duplicate_name_is_a_clean_tool_error(mcp, svc):
    ids = build(svc)
    with pytest.raises(ToolError) as err:
        call(mcp, "create_folder", parent_id=ids["docs"], name="manuals")
    assert str(err.value).startswith("conflict:")
    assert "already exists" in str(err.value)


# ------------------------------------------------------------------ auth ----
def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


TOKEN = "correct-horse-battery-staple"


@pytest.fixture
def server(svc):
    """A real HTTP MCP server on a daemon thread."""
    svc.cfg.mcp_token = TOKEN
    thread = serve_in_thread(svc, port=free_port())
    deadline = time.time() + 10
    while not thread.server.started and time.time() < deadline:
        time.sleep(0.02)
    assert thread.server.started, "MCP server did not start"
    yield thread
    thread.server.should_exit = True
    thread.join(timeout=10)


def initialize_body() -> dict:
    return {
        "jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "test", "version": "1"},
        },
    }


MCP_HEADERS = {"Accept": "application/json, text/event-stream",
               "Content-Type": "application/json"}


def post(url, token=None, body=None):
    headers = dict(MCP_HEADERS)
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return httpx.post(url, json=body or initialize_body(), headers=headers, timeout=10)


def test_no_token_is_401(server):
    assert post(server.url).status_code == 401


def test_wrong_token_is_401(server):
    assert post(server.url, token="wrong").status_code == 401
    assert post(server.url, token="").status_code == 401


def test_correct_token_is_200(server):
    assert post(server.url, token=TOKEN).status_code == 200


def test_the_gate_covers_every_path_and_method(server):
    """No second door: another path, GET, or an OPTIONS preflight is still 401."""
    base = server.url.rsplit("/", 1)[0]
    assert httpx.options(server.url, timeout=10).status_code == 401
    assert httpx.get(server.url, headers=MCP_HEADERS, timeout=10).status_code == 401
    for path in ("/", "/health", "/mcp/", "/sse", "/mcp/../mcp"):
        assert httpx.get(f"{base}{path}", timeout=10).status_code == 401, path


def remote_call(url, token, name, args):
    async def go():
        async with Client(url, auth=token) as client:
            return (await client.call_tool(name, args)).data

    return asyncio.run(go())


def test_a_wrong_token_cannot_reach_a_tool(server, svc):
    ids = build(svc)
    with pytest.raises(httpx.HTTPStatusError) as err:
        remote_call(server.url, "wrong", "get_item", {"id": ids["rda"]})
    assert err.value.response.status_code == 401


def test_the_right_token_reaches_a_tool(server, svc):
    ids = build(svc)
    item = remote_call(server.url, TOKEN, "get_item", {"id": ids["rda"]})
    assert item["name"] == "rda.txt"


# --------------------------------------------------------------- P5 exit ----
def restructure_through_mcp(mcp, svc, ids):
    """Create a folder, move two items into it, rename one. Tools only."""
    folder = call(mcp, "create_folder", parent_id=ids["root"], name="mcp-restructure")["id"]
    call(mcp, "move_item", id=ids["rda"], new_parent_id=folder)
    call(mcp, "move_item", id=ids["notes"], new_parent_id=folder)
    call(mcp, "rename_item", id=ids["notes"], new_name="mcp-notes.md")
    return folder


def test_p5_exit_an_ai_session_restructures_a_folder(mcp, svc):
    """SPEC P5 exit test: the restructure is exactly what the tools did."""
    ids = build(svc)
    folder = restructure_through_mcp(mcp, svc, ids)

    assert svc.get_item(folder)["path"] == "mcp-restructure"
    assert svc.get_item(ids["rda"])["path"] == "mcp-restructure/rda.txt"
    assert svc.get_item(ids["notes"])["path"] == "mcp-restructure/mcp-notes.md"
    assert (svc.cfg.workspace / "mcp-restructure/rda.txt").read_bytes() == b"RDA guidance\n"

    tree = svc.get_tree(depth=3)
    top = {c["name"] for c in tree["children"]}
    assert top == {"docs", "archive", "mcp-restructure"}
    moved = next(c for c in tree["children"] if c["name"] == "mcp-restructure")
    assert {c["name"] for c in moved["children"]} == {"rda.txt", "mcp-notes.md"}
    # Everything the session did not touch is where it was.
    assert svc.get_item(ids["manuals"])["path"] == "docs/manuals"
    assert svc.get_item(ids["archive"])["path"] == "archive"


def test_p5_exit_the_diff_shows_exactly_those_changes(imported, item_of):
    """The same restructure, then the publish diff, on the imported share."""
    pytest.importorskip("ba.service.publish", reason="publish module not built yet")
    svc = imported
    mcp = build_mcp(svc)
    ids = {
        "root": svc.root()["id"],
        "rda": item_of("Cataloging Manuals/rda.txt")["id"],
        "notes": item_of("Acquisitions/notes.md")["id"],
    }
    restructure_through_mcp(mcp, svc, ids)

    text = json.dumps(call(mcp, "diff_vs_share"))
    for touched in ("mcp-restructure", "mcp-notes.md", "rda.txt"):
        assert touched in text, f"the diff omits {touched}"
    for untouched in ("salaries.txt", "readme.txt", "orders.csv"):
        assert untouched not in text, f"the diff invents a change to {untouched}"
