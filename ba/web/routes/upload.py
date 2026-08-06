"""Adding things to a folder: file uploads and new folders.

`ba.paths.validate_name` is the only gate on a name. `secure_filename` is used
purely as a suggestion when a name is refused, never as a silent rewriter: this
is an Arabic and English catalogue, and secure_filename strips a fully Arabic
filename down to nothing. A refused name has to be refused visibly.
"""

from __future__ import annotations

from flask import Blueprint, flash, redirect, render_template, request, url_for
from werkzeug.utils import secure_filename

from ...errors import BAError
from ..app import current_service
from ..auth import login_required
from .items import AUTHOR

bp = Blueprint("upload", __name__)

# A catalogue scan can be large, but a request an order of magnitude past the
# biggest plausible one is a mistake or an attack. Refused by Werkzeug before
# the body is read.
MAX_UPLOAD_BYTES = 512 * 1024 * 1024


@bp.record_once
def _limit_request_body(state) -> None:
    """Set the cap here rather than in the app factory, and only if unset."""
    if not state.app.config.get("MAX_CONTENT_LENGTH"):
        state.app.config["MAX_CONTENT_LENGTH"] = MAX_UPLOAD_BYTES


@bp.route("/upload/<int:parent_id>", methods=["GET", "POST"])
@login_required
def upload(parent_id: int):
    svc = current_service()
    parent = svc.get_item(parent_id)
    if request.method == "GET":
        return _form(parent)

    files = [f for f in request.files.getlist("files") if f and f.filename]
    if not files:
        return _form(parent, error="Choose at least one file."), 400

    created, problems, status = [], [], 400
    for storage in files:
        try:
            created.append(svc.create_file(parent_id, storage.filename, storage.stream,
                                           author=AUTHOR))
        except BAError as e:
            problems.append(f"{storage.filename}: {e}")
            status = e.http_status

    if created:
        flash(_uploaded(created), "ok")
    if problems:
        return _form(parent, error=" ".join(problems),
                     suggestion=_suggestion(files, problems)), status
    return redirect(url_for("browse.browse", item_id=parent_id))


@bp.post("/folders/<int:parent_id>/new")
@login_required
def new_folder(parent_id: int):
    svc = current_service()
    parent = svc.get_item(parent_id)
    name = request.form.get("name", "")
    try:
        folder = svc.create_folder(parent_id, name)
    except BAError as e:
        return _form(parent, error=str(e), folder_name=name), e.http_status

    flash(f"Created folder {folder['name']}.", "ok")
    return redirect(url_for("browse.browse", item_id=folder["id"]))


# ------------------------------------------------------------ helpers -------
def _uploaded(created: list[dict]) -> str:
    if len(created) == 1:
        return f"Uploaded {created[0]['name']}."
    return f"Uploaded {len(created)} files."


def _suggestion(files, problems) -> str:
    """A safe name to retype, offered only when one can be salvaged."""
    if len(problems) != 1 or len(files) != 1:
        return ""
    candidate = secure_filename(files[0].filename or "")
    return candidate if candidate and candidate != files[0].filename else ""


def _form(parent: dict, **extra):
    return render_template(
        "_forms.html",
        form="upload",
        item=None,
        parent=parent,
        back=url_for("browse.browse", item_id=parent["id"]),
        **extra,
    )
