"""Nav pages: the list, the markdown editor with its item picker, and the
rendered page (SPEC line 171).

A page addresses items by id, never by path, so the one job the editor has to
make easy is inserting an id. `/pages/api/pick` searches items and the editor
script drops a `[[<id>]]` token at the cursor; the same results print the id in
plain sight, so a browser with scripting off can still type the token by hand.

Routes: `/pages/` list, `/pages/new`, `/pages/<slug>`, `/pages/<slug>/edit`,
`/pages/<slug>/preview`, `/pages/<slug>/delete`, `/pages/api/pick`.
"""

from __future__ import annotations

from flask import Blueprint, flash, jsonify, redirect, render_template, request, url_for
from markupsafe import Markup

from ...errors import BAError, Conflict, NotFound
# `render_body` renders a body that was never saved, which is what a live
# preview is. `Service` has no method for it (see the note in the module
# docstring of ba/service/__init__.py): every other call here goes through the
# facade, and this one should too once the facade grows it.
from ..app import current_service
from ..auth import login_required, read_required

bp = Blueprint("navpages", __name__, url_prefix="/pages")

PICK_LIMIT = 20


# ----------------------------------------------------------------- list -----
@bp.get("/")
@read_required
def index():
    svc = current_service()
    return render_template(
        "navpages.html", pages=[_listed(svc, page) for page in svc.list_nav_pages()]
    )


def _listed(svc, page: dict) -> dict:
    """A list row: the page plus where publish would write its index.html."""
    row = dict(page)
    row["publish_label"] = _folder_label(svc, page["publish_to"])
    return row


def _folder_label(svc, item_id: int | None) -> str | None:
    if item_id is None:
        return None
    try:
        node = svc.get_item(item_id)
    except NotFound:  # pragma: no cover - the foreign key makes this unreachable
        return f"item {item_id}"
    return node["path"] or "share root"


# --------------------------------------------------------------- editor -----
@bp.route("/new", methods=["GET", "POST"])
@login_required
def new():
    """Create a page. Posts here rather than to `<slug>/edit`: the slug is part
    of what is being decided, so there is no url to post to yet."""
    svc = current_service()
    if request.method == "GET":
        return render_template("navpage_edit.html", **_editor(svc, None))

    form = _form()
    try:
        if _exists(svc, form["slug"]):
            raise Conflict(f"A nav page already uses the slug '{form['slug']}'.")
        page = svc.set_nav_page(form["slug"], form["title"], form["body"],
                                publish_to=form["publish_to"])
    except BAError as e:
        return render_template(
            "navpage_edit.html", **_editor(svc, None, form=form, error=str(e))
        ), getattr(e, "http_status", 400)

    flash(f"Created the page '{page['title']}'.", "ok")
    return redirect(url_for("navpages.view", slug=page["slug"]))


@bp.route("/<slug>/edit", methods=["GET", "POST"])
@login_required
def edit(slug: str):
    """Edit an existing page. The slug is fixed here on purpose: `set_page`
    upserts by slug, so accepting a changed one would quietly fork the page in
    two rather than rename it."""
    svc = current_service()
    page = svc.get_nav_page(slug)
    if request.method == "GET":
        return render_template("navpage_edit.html", **_editor(svc, page))

    form = _form() | {"slug": page["slug"]}
    try:
        svc.set_nav_page(page["slug"], form["title"], form["body"],
                         publish_to=form["publish_to"])
    except BAError as e:
        return render_template(
            "navpage_edit.html", **_editor(svc, page, form=form, error=str(e))
        ), getattr(e, "http_status", 400)

    flash("Saved.", "ok")
    return redirect(url_for("navpages.view", slug=page["slug"]))


def _form() -> dict:
    """The posted editor fields. `publish_to` is blank for a portal-only page."""
    return {
        "title": (request.form.get("title") or "").strip(),
        "slug": (request.form.get("slug") or "").strip(),
        "body": request.form.get("body") or "",
        "publish_to": request.form.get("publish_to", type=int),
    }


def _editor(svc, page: dict | None, *, form: dict | None = None,
            error: str | None = None) -> dict:
    """Editor context. `form` wins over `page` so a refused save keeps typing."""
    current = dict(page) if page else {"title": "", "slug": "", "body": "", "publish_to": None}
    if form:
        current |= form
    return {
        "page": page,
        "form": current,
        "folders": _folders(svc),
        "error": error,
        "is_new": page is None,
    }


def _folders(svc) -> list[dict]:
    """Every folder a page may publish into, root first."""
    root = svc.root()
    rows = [{"id": root["id"], "label": "share root"}]
    rows += [{"id": node["id"], "label": node["path"]}
             for node in svc.descendants(root["id"]) if node["is_dir"]]
    return rows


def _exists(svc, slug: str) -> bool:
    """`set_page` is an upsert, so creating has to refuse a taken slug itself."""
    try:
        svc.get_nav_page(slug)
    except NotFound:
        return False
    return True


# ---------------------------------------------------------------- render ----
@bp.get("/<slug>")
@read_required
def view(slug: str):
    svc = current_service()
    page = svc.get_nav_page(slug)
    # Deliberately trusted: the fragment is our own renderer's output, and it
    # escapes every value that came from outside - item names (which may have
    # arrived from the share), token labels, and the page title. What is left
    # unescaped is the administrator's own markdown, which is the same trust
    # level as any other authenticated write.
    fragment = Markup(svc.render_nav_page(slug, mode="portal"))
    return render_template("navpage_view.html", page=page, fragment=fragment)


@bp.route("/<slug>/preview", methods=["GET", "POST"])
@login_required
def preview(slug: str):
    """Render a body that has not been saved, so the editor can show it live.

    Returns the fragment alone: the caller is the editor script, which drops it
    into the preview pane. With no body posted it falls back to what is stored,
    which makes the url meaningful in a plain browser too.
    """
    svc = current_service()
    body = request.values.get("body")
    if body is None:
        body = svc.get_nav_page(slug)["body"]
    return Markup(svc.render_body(body, mode="portal"))


# ---------------------------------------------------------------- delete ----
@bp.post("/<slug>/delete")
@login_required
def delete(slug: str):
    svc = current_service()
    try:
        svc.delete_nav_page(slug)
        flash(f"Deleted the page '{slug}'.", "ok")
    except BAError as e:
        flash(str(e), "error")
    return redirect(url_for("navpages.index"))


# ------------------------------------------------------------ item picker ---
@bp.get("/api/pick")
@login_required
def pick():
    """Item search behind the editor picker: id, name and path, as JSON.

    Deleted items stay out unless asked for: a token pointing at one renders
    broken, so offering them by default would be handing over a dead link.
    """
    svc = current_service()
    query = (request.args.get("q") or "").strip()
    include_deleted = request.args.get("deleted") == "1"
    found = svc.find_items(query, limit=PICK_LIMIT, include_deleted=include_deleted) \
        if query else []
    return jsonify({"items": [
        {
            "id": node["id"],
            "name": node["name"],
            "path": node["path"],
            "is_dir": bool(node["is_dir"]),
            "token": f"[[{node['id']}]]",
        }
        for node in found
    ]})
