"""Browse the workspace tree, and the two ways of getting bytes out of it.

`/id/<n>` is the canonical, permanent form of a link to anything in the system
(SPEC line 170). It resolves through item identity, never through a path, so it
survives every restructure. It must never change shape.
"""

from __future__ import annotations

import mimetypes
from pathlib import Path

from flask import Blueprint, jsonify, redirect, render_template, request, send_file, url_for

from ...errors import NotFound
from ..app import current_service
from ..auth import read_required

bp = Blueprint("browse", __name__)

# Per-row actions. Later phases add the routes; the endpoint simply resolves and
# the button lights up, with no template edit. Keep the URLs in the docstrings
# of those modules matching the comments here.
ROW_ACTIONS = (
    {"label": "Rename", "endpoint": "items.rename"},      # /items/<id>/rename
    {"label": "Move", "endpoint": "items.move"},          # /items/<id>/move
    {"label": "History", "endpoint": "history.item"},     # /history/<id>
    {"label": "Links", "endpoint": "links.to"},           # /links/to/<id>
    {"label": "Delete", "endpoint": "items.delete", "danger": True},   # /items/<id>/delete
)


@bp.get("/")
def index():
    return redirect(url_for("browse.browse"))


@bp.get("/healthz")
def healthz():
    """Unauthenticated: the service manager needs it before anyone logs in."""
    return jsonify({"ok": True})


@bp.get("/browse/")
@bp.get("/browse/<int:item_id>")
@read_required
def browse(item_id: int | None = None):
    svc = current_service()
    node = svc.get_item(item_id) if item_id is not None else svc.root()
    if not node["is_dir"]:
        return redirect(url_for("browse.by_id", n=node["id"]))

    show_deleted = request.args.get("deleted") == "1"
    query = (request.args.get("q") or "").strip()
    if query:
        found = svc.find_items(query, include_deleted=show_deleted)
    else:
        found = svc.list_children(node["id"], include_deleted=show_deleted)

    return render_template(
        "browse.html",
        node=node,
        rows=[_row(svc, item) for item in found],
        crumbs=svc.ancestors(node["id"]),
        query=query,
        show_deleted=show_deleted,
        searching=bool(query),
        actions=ROW_ACTIONS,
        root_id=svc.root()["id"],
    )


@bp.get("/id/<int:n>")
@read_required
def by_id(n: int):
    """Canonical stable link: folders browse, files serve."""
    svc = current_service()
    item = svc.get_item(n)
    if item["is_dir"]:
        return redirect(url_for("browse.browse", item_id=item["id"]))
    return _send(svc, item)


@bp.get("/raw/<int:item_id>")
@read_required
def raw(item_id: int):
    svc = current_service()
    item = svc.get_item(item_id)
    if item["is_dir"]:
        raise NotFound(f"Item {item_id} is a folder.")
    return _send(svc, item)


@bp.get("/api/tree")
@read_required
def api_tree():
    svc = current_service()
    item_id = request.args.get("item_id", type=int)
    depth = request.args.get("depth", default=1, type=int)
    include_deleted = request.args.get("deleted") == "1"
    tree = svc.get_tree(item_id, max(0, min(depth, 8)), include_deleted=include_deleted)
    return jsonify(tree)


# ------------------------------------------------------------- helpers ------
def _send(svc, item: dict):
    """Serve workspace bytes. `abs_path` has already proved the path is safe."""
    if item["status"] != "active":
        raise NotFound(f"Item {item['id']} is deleted.")
    path = Path(svc.abs_path(item["id"]))
    if not path.is_file():
        raise NotFound(f"Item {item['id']} has no content on disk.")
    mimetype = mimetypes.guess_type(item["name"])[0] or "application/octet-stream"
    return send_file(
        path,
        mimetype=mimetype,
        as_attachment=request.args.get("download") == "1",
        download_name=item["name"],
        conditional=True,
    )


def _row(svc, item: dict) -> dict:
    """A browse row: the item plus the size, which items rows do not carry."""
    row = dict(item)
    row["size"] = None if item["is_dir"] else _size(svc, item)
    return row


def _size(svc, item: dict) -> int | None:
    if item["status"] != "active":
        return None
    try:
        path = Path(svc.abs_path(item["id"]))
        return path.stat().st_size if path.is_file() else None
    except Exception:
        return None
