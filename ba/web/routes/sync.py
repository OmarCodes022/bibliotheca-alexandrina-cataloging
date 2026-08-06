"""Sync status, the manual pass, and per-conflict resolution.

SPEC line 148: "Conflicts are never auto-resolved." That is a shape rule for
this module rather than a note in a template. There is no route here that can
close more than one conflict, so no button, link or form can be added later
that does: every resolution names one conflict id and one side.

This is the one blueprint that reaches into `ba.service.sync` directly, for
`get_conflict` and `conflict_side_bytes`. The `Service` facade has no
per-conflict accessor, and opening a second path to the database from a route
would be a worse trade than one documented import.
"""

from __future__ import annotations

import difflib
from io import BytesIO

from flask import (Blueprint, current_app, flash, redirect, render_template,
                   request, send_file, url_for)

from ...errors import BAError, NotFound
from ...service.sync import RESOLUTIONS, conflict_side_bytes, get_conflict
from ..app import current_service
from ..auth import login_required, read_required

bp = Blueprint("sync", __name__, url_prefix="/sync")

SIDES = {"share": "Share version", "workspace": "Workspace version"}
COUNTED = ("pulled", "added", "moved", "deleted", "conflicts")
MAX_DIFF_LINES = 400      # a diff nobody can read is not worth the page weight
MAX_ENTRIES = 12


# ---------------------------------------------------------------- pages -----
@bp.get("/")
@read_required
def index():
    """Status, last run, what a publish would carry, and the conflict queue."""
    svc = current_service()
    return render_template(
        "sync.html",
        view="status",
        status=svc.sync_status(),
        scheduler=_scheduler_state(),
        pending=_pending_publish(),
        conflicts=svc.get_conflicts(),
    )


@bp.get("/conflicts")
@read_required
def conflicts():
    svc = current_service()
    return render_template("sync.html", view="queue", conflicts=svc.get_conflicts())


@bp.get("/conflicts/<int:conflict_id>")
@read_required
def conflict(conflict_id: int):
    """Both versions, side by side, with the consequence of each button."""
    svc = current_service()
    row = get_conflict(svc.ctx, conflict_id)
    share = _side_view(svc, row, "share")
    workspace = _side_view(svc, row, "workspace")
    both_text = share["is_text"] and workspace["is_text"]
    return render_template(
        "conflict.html",
        conflict=row,
        share=share,
        workspace=workspace,
        diff=_line_diff(share["text"], workspace["text"]) if both_text else None,
        consequences=_consequences(row),
        resolutions=RESOLUTIONS,
    )


@bp.get("/conflicts/<int:conflict_id>/side/<side>")
@read_required
def side(conflict_id: int, side: str):
    """Download one version. Office files are pick-a-side, so both must leave."""
    if side not in SIDES:
        raise NotFound(f"No side {side!r}: expected share or workspace.")
    svc = current_service()
    row = get_conflict(svc.ctx, conflict_id)
    data = conflict_side_bytes(svc.ctx, conflict_id, side)
    return send_file(
        BytesIO(data),
        mimetype="application/octet-stream",
        as_attachment=True,
        download_name=f"{side}-{row['item_name']}",
    )


# ------------------------------------------------------------- mutations -----
@bp.post("/run")
@login_required
def run():
    """One reconciliation pass now. Sync never writes to the share."""
    try:
        out = current_service().sync()
    except BAError as exc:
        flash(f"Sync did not run: {exc}", "error")
        return redirect(url_for("sync.index"))
    flash(_summary_line(out), "ok")
    return redirect(url_for("sync.index"))


@bp.post("/conflicts/<int:conflict_id>/resolve")
@login_required
def resolve(conflict_id: int):
    """Close exactly one conflict, by the id in the URL. Never more."""
    svc = current_service()
    get_conflict(svc.ctx, conflict_id)      # 404 rather than a redirect loop
    resolution = (request.form.get("resolution") or "").strip()
    try:
        svc.resolve_conflict(conflict_id, resolution)
    except BAError as exc:
        flash(str(exc), "error")
        return redirect(url_for("sync.conflict", conflict_id=conflict_id))
    flash(f"Conflict {conflict_id} resolved: {_verb(resolution)}. "
          "The other version stays in this item's history.", "ok")
    return redirect(url_for("sync.conflicts"))


# ------------------------------------------------------------- helpers -------
def _verb(resolution: str) -> str:
    return "kept the share version" if resolution == "kept_share" else "kept the workspace version"


def _summary_line(out: dict) -> str:
    counts = ", ".join(f"{len(out.get(k) or [])} {k}" for k in COUNTED)
    named = [f"{k} {', '.join(out[k][:MAX_ENTRIES])}" for k in COUNTED if out.get(k)]
    line = f"Sync finished: {counts}."
    return f"{line} {'; '.join(named)}." if named else line


def _scheduler_state() -> dict:
    """What the background thread is doing, if there is one.

    The page reports and never controls: the thread belongs to the process that
    serves the app, so a request must not be able to start or stop it. When the
    scheduler module does not exist yet, sync is simply manual.
    """
    state = {"available": False, "running": False, "last_error": None}
    try:
        from ...service import scheduler  # noqa: F401
    except ImportError:
        return state
    state["available"] = True
    sched = current_app.extensions.get("ba_scheduler")
    if sched is None:
        return state
    state["running"] = bool(_read(sched, "running", False))
    state["last_error"] = _read(sched, "last_error")
    return state


def _read(obj, name: str, default=None):
    """Read a scheduler field whether it is exposed as a property or a method."""
    value = getattr(obj, name, default)
    return value() if callable(value) else value


def _pending_publish() -> dict:
    """What a publish would carry right now.

    `ba.service.publish` is a later build phase, so it may be absent, and it
    refuses outright while conflicts are open. Neither is an error on a status
    page: both become a sentence instead of a stack trace.
    """
    try:
        diff = _diff()
    except ImportError:
        return {"sections": None, "note": "The publish diff is not built yet."}
    except BAError as exc:
        return {"sections": None, "note": str(exc)}
    except Exception as exc:  # pragma: no cover - a later phase misbehaving
        return {"sections": None, "note": f"The publish diff is unavailable: {exc}"}
    meta = diff.get("meta") if isinstance(diff, dict) else None
    reasons = (meta or {}).get("reasons") or []
    return {"sections": _sections(diff), "note": " ".join(reasons) or None}


def _diff():
    """The diff without its pre-sync pass.

    Opening a status page must not set off a share-wide scan and a round of
    workspace writes as a side effect of being looked at.
    """
    svc = current_service()
    try:
        return svc.diff_vs_share(resync=False)
    except TypeError:  # pragma: no cover - a publish signature without the flag
        return svc.diff_vs_share()


def _sections(diff) -> list[dict]:
    """Reduce whatever publish returns to name/count rows this page can render."""
    if not isinstance(diff, dict):
        return []
    out = []
    for name, value in diff.items():
        if isinstance(value, list) and value:
            out.append({"name": name.replace("_", " "), "count": len(value),
                        "entries": [_entry_label(e) for e in value[:MAX_ENTRIES]]})
    return out


def _entry_label(entry) -> str:
    if not isinstance(entry, dict):
        return str(entry)
    for key in ("path", "relpath", "to", "name", "label"):
        if entry.get(key):
            return str(entry[key])
    return str(entry)


def _side_view(svc, row: dict, name: str) -> dict:
    """One version of the file, decoded only if it really is text."""
    view = {"side": name, "label": SIDES[name], "hash": row[f"{name}_hash"],
            "size": None, "text": None, "is_text": False, "note": None}
    if not view["hash"]:
        view["note"] = ("The share no longer has this file." if name == "share"
                        else "The workspace copy was deleted.")
        return view
    try:
        data = conflict_side_bytes(svc.ctx, row["id"], name)
    except (BAError, OSError) as exc:  # pragma: no cover - pruned or unreadable blob
        view["note"] = f"Content unavailable: {exc}"
        return view
    view["size"] = len(data)
    view["text"] = _as_text(data)
    view["is_text"] = view["text"] is not None
    if not view["is_text"]:
        view["note"] = "Binary content. Shown as size and hash; download it to compare."
    return view


def _as_text(data: bytes) -> str | None:
    """Text is what decodes as UTF-8 and holds no NUL byte.

    Pretending to diff a docx would be worse than saying it is binary, so the
    test is deliberately strict.
    """
    if b"\x00" in data:
        return None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _line_diff(left: str, right: str) -> dict:
    """Aligned rows, so the two versions read across as well as down."""
    a, b = left.splitlines(), right.splitlines()
    rows: list[dict] = []
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, a, b).get_opcodes():
        for k in range(max(i2 - i1, j2 - j1)):
            rows.append({
                "tag": "same" if tag == "equal" else "changed",
                "left": a[i1 + k] if i1 + k < i2 else None,
                "right": b[j1 + k] if j1 + k < j2 else None,
            })
    return {"rows": rows[:MAX_DIFF_LINES], "truncated": len(rows) > MAX_DIFF_LINES,
            "total": len(rows), "changed": sum(1 for r in rows if r["tag"] == "changed")}


# Plain words for what each button does. The administrator is about to discard
# either a colleague's edit or their own, so the sentence has to be concrete
# before the click rather than in a summary after it.
_CONSEQUENCES = {
    "both_modified": {
        "kept_share": "The workspace copy is overwritten with the share's version. "
                      "The next publish leaves this file on the share as it is now.",
        "kept_workspace": "The workspace keeps its own version. The next publish "
                          "overwrites the share's copy with it.",
    },
    "delete_vs_modify": {
        "kept_share": "The share dropped this file, and the workspace copy is "
                      "deleted to match. The next publish does not put it back.",
        "kept_workspace": "The workspace copy stays as you edited it. The next "
                          "publish re-creates the file on the share.",
    },
    "modify_vs_delete": {
        "kept_share": "The file comes back into the workspace with the share's "
                      "content, undoing the workspace delete. The next publish "
                      "leaves it on the share.",
        "kept_workspace": "The workspace copy stays deleted. The next publish "
                          "removes this file from the share.",
    },
}
HISTORY_NOTE = ("Either way the losing version stays in this item's history and "
                "can be restored from there. Nothing is destroyed by this choice.")


def _consequences(row: dict) -> dict:
    return dict(_CONSEQUENCES.get(row["kind"], _CONSEQUENCES["both_modified"]),
                history=HISTORY_NOTE)
