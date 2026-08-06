"""Per-item edits: rename, move, delete, restore, replace content.

The URLs match the endpoints `browse.ROW_ACTIONS` already points at
(/items/<id>/rename, /items/<id>/move, /items/<id>/delete), so the row buttons
light up with no template edit.

Every mutation is a POST that ends in a redirect: a refresh must never repeat
an edit. A refused edit is not an error page but the same form again with the
message inline, because a duplicate or a bad name is a normal thing to type.
"""

from __future__ import annotations

from flask import Blueprint, flash, redirect, render_template, request, url_for

from ...errors import BAError
from ..app import current_service
from ..auth import login_required

bp = Blueprint("items", __name__, url_prefix="/items")

# One password and one editor (SPEC line 193), so every workspace version is
# authored by the administrator until multi-user accounts exist.
AUTHOR = "admin"


# ------------------------------------------------------------- rename -------
@bp.route("/<int:item_id>/rename", methods=["GET", "POST"])
@login_required
def rename(item_id: int):
    svc = current_service()
    item = svc.get_item(item_id)
    if request.method == "GET":
        return _form(svc, "rename", item, name=item["name"])

    name = request.form.get("name", "")
    try:
        renamed = svc.rename_item(item_id, name)
    except BAError as e:
        return _form(svc, "rename", item, name=name, error=str(e)), e.http_status

    flash(f"Renamed to {renamed['name']}.", "ok")
    return redirect(_back(renamed))


# --------------------------------------------------------------- move -------
@bp.route("/<int:item_id>/move", methods=["GET", "POST"])
@login_required
def move(item_id: int):
    svc = current_service()
    item = svc.get_item(item_id)
    if request.method == "GET":
        return _move_form(svc, item)

    target = request.form.get("parent_id", "")
    if not target.isdigit():
        return _move_form(svc, item, error="Choose a destination folder."), 400
    try:
        moved = svc.move_item(item_id, int(target))
    except BAError as e:
        return _move_form(svc, item, error=str(e)), e.http_status

    flash(f"Moved {moved['name']} to /{moved['path']}.", "ok")
    return redirect(_back(moved))


def _move_form(svc, item: dict, *, error: str | None = None):
    query = (request.args.get("q") or "").strip()
    return _form(svc, "move", item, query=query, error=error,
                 options=_destinations(svc, item, query))


def _destinations(svc, item: dict, query: str) -> list[dict]:
    """Folders this item may legally move into, root first.

    `move_item` refuses the item itself and anything beneath it, so offering
    those would only be a dead end. Deleted descendants are excluded too: they
    come back with the subtree and would then be inside their own new parent.
    """
    banned = {item["id"], *(d["id"] for d in svc.descendants(item["id"], include_deleted=True))}
    root = svc.root()
    options = [] if root["id"] in banned else [root]
    return options + [
        f for f in svc.find_items(query) if f["is_dir"] and f["id"] not in banned
    ]


# ----------------------------------------------------- delete / restore -----
@bp.route("/<int:item_id>/delete", methods=["GET", "POST"])
@login_required
def delete(item_id: int):
    """GET names what goes, POST does it. The delete is soft and reversible."""
    svc = current_service()
    item = svc.get_item(item_id)
    if request.method == "GET":
        return _delete_form(svc, item)

    try:
        svc.soft_delete(item_id, author=AUTHOR)
    except BAError as e:
        return _delete_form(svc, item, error=str(e)), e.http_status

    flash(f"Deleted {item['name']}. Tick 'Show deleted' to restore it.", "ok")
    return redirect(_back(item))


@bp.post("/<int:item_id>/restore")
@login_required
def restore(item_id: int):
    svc = current_service()
    item = svc.get_item(item_id)
    try:
        svc.restore_item(item_id, author=AUTHOR)
    except BAError as e:
        return _delete_form(svc, item, error=str(e)), e.http_status

    flash(f"Restored {item['name']} with its contents.", "ok")
    return redirect(_back(item))


def _delete_form(svc, item: dict, *, error: str | None = None):
    return _form(svc, "delete", item, error=error,
                 child_count=len(svc.descendants(item["id"])))


# ------------------------------------------------------------ replace -------
@bp.post("/<int:item_id>/replace")
@login_required
def replace(item_id: int):
    """New content for an existing file. The old bytes stay in history."""
    svc = current_service()
    item = svc.get_item(item_id)
    upload = request.files.get("file")
    if upload is None or not upload.filename:
        flash("Choose a file to upload first.", "error")
        return redirect(url_for("history.item", item_id=item_id))

    try:
        svc.replace_content(item_id, upload.stream, author=AUTHOR,
                            note=f"replaced with {upload.filename}")
    except BAError as e:
        flash(str(e), "error")
        return redirect(url_for("history.item", item_id=item_id))

    flash(f"Replaced {item['name']}. The previous version is still in its history.", "ok")
    return redirect(_back(item))


# ------------------------------------------------------------ helpers -------
def _back(item: dict) -> str:
    """The browse page of the folder holding `item`, for the redirect."""
    return url_for("browse.browse", item_id=item["parent_id"])


def _form(svc, kind: str, item: dict, *, error: str | None = None, **extra):
    """Render one of the shared form partials with its surrounding page."""
    holder = svc.get_item(item["parent_id"]) if item["parent_id"] else svc.root()
    return render_template(
        "_forms.html",
        form=kind,
        item=item,
        parent=holder,
        back=url_for("browse.browse", item_id=holder["id"]),
        error=error,
        **extra,
    )
