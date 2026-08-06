"""Publish: the four-section review, the confirm step, and what happened.

SPEC line 152 says a publish is "strictly human-initiated", and this blueprint
is where that is made true rather than promised. Three shape rules follow from
it and none of them may be relaxed later:

* Every write route takes the `confirm_token` the review screen printed, so a
  URL alone can never publish. `run_publish` refuses a token that no longer
  describes the workspace, which makes "what was reviewed is what is applied"
  enforceable rather than aspirational.
* When the diff is blocked the confirm form is not rendered at all. A disabled
  button is still a form in the page and still a POST for anything that ignores
  the attribute; an absent one is not.
* There is no rollback route. SPEC line 166 makes restoring a snapshot a
  break-glass operation, so the snapshots page prints the command to type and
  offers nothing to click.

The review screen syncs first (SPEC step 1). Publishing against stale knowledge
of the share is how a colleague's edit gets silently overwritten, and this page
is the start of that flow, so the pass belongs here even though it costs a scan.
"""

from __future__ import annotations

from flask import Blueprint, render_template, request

from ...errors import BAError, NotFound
from ..app import current_service
from ..auth import login_required, read_required
from .items import AUTHOR

bp = Blueprint("publish", __name__, url_prefix="/publish")

# Printed on the snapshots page for the administrator to type. Deliberately a
# string in a template and not a route (SPEC line 166).
ROLLBACK_COMMAND = "ba rollback --publish-id {id} --confirm"

EMPTY_COUNTS = {"creates": 0, "moves": 0, "renames": 0, "deletes": 0,
                "structure": 0, "content": 0, "permissions": 0, "links": 0,
                "nav_pages": 0, "total": 0}

NO_TOKEN = ("Nothing was published: this request carried no confirm token. "
            "A publish is only ever authorized by confirming a diff that was "
            "shown on the review screen.")


# ----------------------------------------------------------------- pages -----
@bp.get("/")
@read_required
def index():
    """The review screen, over a freshly synced diff (SPEC step 1)."""
    return render_template("publish.html", diff=_diff_or_reason(current_service()))


@bp.get("/snapshots")
@read_required
def snapshots():
    """Every snapshot, and the command that restores one. No button."""
    rows = [dict(r, command=ROLLBACK_COMMAND.format(id=r["id"]))
            for r in current_service().list_snapshots()]
    return render_template("snapshots.html", rows=rows)


@bp.get("/<int:publish_id>")
@read_required
def record(publish_id: int):
    """What a past publish approved and what it did.

    Read back through `list_snapshots`, which already parses both json columns
    off the `publishes` row. A route that queried the table itself would be a
    second path to the database from the web layer for no new information.
    """
    row = _snapshot(publish_id)
    result = row["result"] or {}
    return render_template("publish_result.html", result=result, record=row,
                           diff=row["summary"], refused=None,
                           dry_run=bool(result.get("dry_run")))


# ------------------------------------------------------------- mutations -----
@bp.post("/run")
@login_required
def run():
    """Apply the reviewed diff to the share. The only write surface here."""
    return _publish(dry_run=False)


@bp.post("/dry-run")
@login_required
def dry_run():
    """Every check and the full plan, with nothing written to the share."""
    return _publish(dry_run=True)


def _publish(*, dry_run: bool):
    """One body for both buttons: they differ by a flag, never by a shortcut."""
    token = (request.form.get("confirm_token") or "").strip()
    if not token:
        return _refused(NO_TOKEN, dry_run), 400
    try:
        result = current_service().publish(
            confirm_token=token, author=AUTHOR, dry_run=dry_run
        )
    except BAError as exc:
        return _refused(str(exc), dry_run), exc.http_status
    return render_template("publish_result.html", result=result, record=None,
                           diff=result.get("diff"), refused=None, dry_run=dry_run)


def _refused(message: str, dry_run: bool):
    """A refusal is the result of the attempt, so it renders on the same page."""
    return render_template("publish_result.html", result=None, record=None,
                           diff=None, refused=message, dry_run=dry_run)


# --------------------------------------------------------------- helpers -----
def _diff_or_reason(svc) -> dict:
    """The diff, or a diff-shaped stand-in carrying the reason it is missing.

    An unreachable share is the ordinary way this fails, and the review screen
    is exactly where that has to be readable: a 500 tells the administrator
    nothing about what to do next, and the page still has to refuse to offer a
    confirm button.
    """
    try:
        return svc.diff_vs_share(resync=True)
    except BAError as exc:
        return _blocked(svc, str(exc))


def _blocked(svc, reason: str) -> dict:
    return {
        "structure": [], "content": [], "permissions": [], "links": [],
        "meta": {"blocked": True, "reasons": [reason], "notes": [],
                 "open_conflicts": 0, "confirm_token": None, "delete_count": 0,
                 "counts": dict(EMPTY_COUNTS), "probe": _probe(svc),
                 "share_path": str(svc.cfg.share_path or ""), "generated_at": None},
    }


def _probe(svc) -> dict:
    try:
        return svc.probe_status()
    except BAError:  # pragma: no cover - defensive
        return {"ok": None, "detail": "", "checked_at": ""}


def _snapshot(publish_id: int) -> dict:
    for row in current_service().list_snapshots():
        if row["id"] == publish_id:
            return row
    raise NotFound(f"No publish {publish_id}.")
