"""Link surfaces: what links to an item, and the links inside one document.

`/links/to/<id>` is the browse row action (see `ROW_ACTIONS` in browse.py) and
answers the question a move is about to raise: who points here. `/links/edit/
<id>` is the in-document editor of SPEC line 172, listing the real hyperlinks
in a docx, xlsx or pdf so they can be retargeted at an item or an external url.

Retargeting a nav page link is refused by the service on purpose: a page's
links are owned by its body and reindexed on every save, so the fix is to edit
the body. That refusal is caught here and turned into a route to the editor.
"""

from __future__ import annotations

from flask import Blueprint, flash, redirect, render_template, request, url_for

from ...errors import BAError, Invalid
# Two service imports, both read-only and neither an operation: `SUPPORTED` is
# the list of formats the editor can open, and `move_warning` owns the exact
# sentence SPEC line 173 specifies. Restating that sentence in the web layer
# would let the two drift; `Service` has no method for it yet.
from ...service.docs import SUPPORTED
from ..app import current_service
from ..auth import login_required, read_required

bp = Blueprint("links", __name__, url_prefix="/links")


# ------------------------------------------------------------- inbound ------
@bp.get("/to/<int:item_id>")
@read_required
def to(item_id: int):
    """What links to this item. The endpoint name is fixed by browse.ROW_ACTIONS."""
    return render_template("links_to.html", **_to_context(current_service(), item_id))


def _to_context(svc, item_id: int, **extra) -> dict:
    return {
        "item": svc.get_item(item_id),
        "rows": svc.links_to(item_id),
        "warning": svc.move_warning(item_id),
        "page_slugs": _page_slugs(svc),
        **extra,
    }


def _page_slugs(svc) -> dict[int, str]:
    """Nav page id to slug, so a page source can link to its own editor."""
    return {page["id"]: page["slug"] for page in svc.list_nav_pages()}


# --------------------------------------------------- in-document editor -----
@bp.get("/edit/<int:item_id>")
@login_required
def edit(item_id: int):
    """The hyperlinks inside one document, rescanned from the file itself."""
    return render_template("links_edit.html", **_edit_context(current_service(), item_id))


def _edit_context(svc, item_id: int, **extra) -> dict:
    rows: list[dict] = []
    unsupported = None
    try:
        rows = svc.document_links(item_id)
    except Invalid as e:
        # Not an error page: "this format has no link support" is a normal
        # answer for most of the workspace, and the message names the formats.
        unsupported = str(e)
    return {
        "item": svc.get_item(item_id),
        "rows": rows,
        "unsupported": unsupported,
        "supported": SUPPORTED,
        **extra,
    }


# ------------------------------------------------------------- retarget -----
@bp.post("/<int:link_id>/retarget")
@login_required
def retarget(link_id: int):
    """Point one link at an item or an external url, then go back where we came
    from. `item_id` and `back` say which page that is; both come from the form
    that posted, because a link row alone does not know which view showed it.
    """
    svc = current_service()
    item_id = request.form.get("item_id", type=int)
    back = request.form.get("back") or "edit"
    target = request.form.get("target", type=int)
    external = (request.form.get("external_url") or "").strip()

    try:
        if target is None and not external:
            raise Invalid("Choose an item or type an external url.")
        row = svc.retarget_link(link_id, target, external_url=external or None)
    except BAError as e:
        if item_id is None:  # no context to re-render into: let the error page have it
            raise
        return _rerender(svc, back, item_id, str(e), _page_slug(svc, link_id, item_id))

    flash(f"Link now points at {row['target_label']}.", "ok")
    return redirect(_back_url(back, item_id if item_id is not None else row["source_item"]))


def _back_url(back: str, item_id: int) -> str:
    return url_for("links.to" if back == "to" else "links.edit", item_id=item_id)


def _rerender(svc, back: str, item_id: int, error: str, page_slug: str | None):
    """Re-render the form the post came from, with the message inline."""
    if back == "to":
        return render_template(
            "links_to.html", **_to_context(svc, item_id, error=error, error_page=page_slug)
        ), 400
    return render_template(
        "links_edit.html", **_edit_context(svc, item_id, error=error, error_page=page_slug)
    ), 400


def _page_slug(svc, link_id: int, item_id: int) -> str | None:
    """Slug of the nav page owning `link_id`, when a page is what owns it.

    Only that case has somewhere better to send the user, and it is the case
    the service refuses, so this is what turns the refusal into a next step.
    """
    row = next((r for r in svc.links_to(item_id) if r["id"] == link_id), None)
    if not row or row["source_page"] is None:
        return None
    return _page_slugs(svc).get(row["source_page"])
