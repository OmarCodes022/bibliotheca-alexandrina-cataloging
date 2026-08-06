"""Per-item version history: the list, a restore, and a raw download.

The history table is SPEC line 178. A restore is itself a new version, never a
rewind, so nothing in here ever removes a row. A version whose blob was pruned
stays listed with its restore disabled: the record that the version existed is
worth keeping even once its bytes are not.
"""

from __future__ import annotations

import mimetypes
from io import BytesIO

from flask import Blueprint, flash, redirect, render_template, request, send_file, url_for

from ...errors import BAError, NotFound
from ..app import current_service
from ..auth import login_required, read_required
from .items import AUTHOR

bp = Blueprint("history", __name__, url_prefix="/history")


@bp.get("/<int:item_id>")
@read_required
def item(item_id: int):
    """The per-item history table. Endpoint name is fixed by browse.ROW_ACTIONS."""
    svc = current_service()
    node = svc.get_item(item_id)
    return render_template(
        "history.html",
        node=node,
        rows=[_row(r) for r in svc.get_history(item_id)],
        crumbs=svc.ancestors(item_id),
        back=url_for("browse.browse", item_id=node["parent_id"]),
    )


@bp.post("/version/<int:version_id>/restore")
@login_required
def restore(version_id: int):
    """Write a past version back as the current content, as a new version."""
    svc = current_service()
    item_id = request.form.get("item_id", type=int)
    try:
        node = svc.restore_version(version_id, author=AUTHOR)
    except BAError as e:
        flash(str(e), "error")
        return redirect(_history_url(item_id))

    flash(f"Restored version {version_id} of {node['name']}. "
          "The version it replaced is still in this history.", "ok")
    return redirect(url_for("browse.browse", item_id=node["parent_id"]))


@bp.get("/version/<int:version_id>/raw")
@read_required
def raw(version_id: int):
    """Download the bytes of any past version, current or superseded."""
    svc = current_service()
    try:
        data = svc.version_bytes(version_id)
    except OSError as e:  # the blob row survived a prune, the file did not
        raise NotFound(f"Version {version_id} is no longer retained.") from e

    name = _download_name(svc, version_id, request.args.get("item", type=int))
    return send_file(
        BytesIO(data),
        mimetype=mimetypes.guess_type(name)[0] or "application/octet-stream",
        as_attachment=True,
        download_name=name,
    )


# ------------------------------------------------------------ helpers -------
def _row(version: dict) -> dict:
    """Add the one thing the template cannot work out: is a restore possible.

    A tombstone has no content and a pruned blob no longer has its bytes, so
    both are shown as unavailable rather than as a button that will fail.
    """
    row = dict(version)
    row["available"] = bool(version["blob_hash"]) and not version["pruned"]
    row["tombstone"] = not version["blob_hash"]
    return row


def _history_url(item_id: int | None) -> str:
    return url_for("history.item", item_id=item_id) if item_id else url_for("browse.browse")


def _download_name(svc, version_id: int, item_id: int | None) -> str:
    """`v12-orders.csv`, falling back to the version id when the item is unknown.

    The id in the name is deliberate: several versions of one file otherwise
    land in the downloads folder overwriting each other.
    """
    if item_id and any(v["id"] == version_id for v in svc.get_history(item_id)):
        return f"v{version_id}-{svc.get_item(item_id)['name']}"
    return f"version-{version_id}"
