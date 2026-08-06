"""Settings: share path, schedule, rights probe, snapshots, admin password.

Read-only facts come from the service; the four POSTs are the only places the
web layer changes configuration. Nothing here touches the share except the
rights probe, which is the one operation whose whole purpose is to find out
whether we may write descriptors back (SPEC line 121).
"""

from __future__ import annotations

from flask import Blueprint, flash, redirect, render_template, request, url_for

from ...errors import BAError
from ..app import current_service
from ..auth import (current_cfg, login_required, read_required,
                    set_admin_password, start_session, verify_password)

bp = Blueprint("settings", __name__, url_prefix="/settings")

MIN_INTERVAL, MAX_INTERVAL = 1, 1440   # a minute to a day


@bp.get("/")
@read_required
def index():
    svc = current_service()
    return render_template(
        "settings.html",
        cfg=svc.cfg,
        backend=getattr(svc.ctx.fs, "name", "unknown"),
        probe=svc.probe_status(),
        imported=svc.is_imported(),
        counts=_counts(svc),
        snapshots=_snapshots(svc),
    )


@bp.post("/probe")
@login_required
def probe():
    """Re-run the rights probe. Recorded, never fatal, same as at import."""
    try:
        result = current_service().rights_probe()
    except BAError as exc:
        flash(f"The rights probe could not run: {exc}", "error")
        return redirect(url_for("settings.index"))
    if result.get("ok"):
        flash(f"Rights probe passed: {result.get('detail') or 'descriptor write succeeded'}.", "ok")
    else:
        flash(f"Rights probe failed: {result.get('detail') or 'no detail'}. "
              "Publish will skip permission reapplication until this is resolved with IT.",
              "error")
    return redirect(url_for("settings.index"))


@bp.post("/schedule")
@login_required
def schedule():
    """Change the sync interval. The scheduler reads it on its next tick."""
    minutes = _interval(request.form.get("interval"))
    if minutes is None:
        flash(f"The interval must be a whole number of minutes, "
              f"{MIN_INTERVAL} to {MAX_INTERVAL}.", "error")
        return redirect(url_for("settings.index"))

    cfg = current_cfg()
    cfg.sync_interval_minutes = minutes
    cfg.sync_enabled = request.form.get("enabled") == "1"
    cfg.save()
    state = "on" if cfg.sync_enabled else "off"
    flash(f"Schedule saved: sync {state}, every {minutes} minutes. "
          "A running scheduler picks this up at its next tick.", "ok")
    return redirect(url_for("settings.index"))


@bp.post("/password")
@login_required
def password():
    """Change the single admin password, proving the current one first.

    Being signed in is not proof enough: a browser left open must not be a way
    to lock the administrator out. The new password invalidates every session,
    so this one is re-established for the person who just proved they knew it.
    """
    cfg = current_cfg()
    if not verify_password(request.form.get("current", ""), cfg.admin_password_hash):
        flash("That is not the current password.", "error")
        return redirect(url_for("settings.index"))
    new = request.form.get("password", "")
    if new != request.form.get("confirm", ""):
        flash("The two new passwords do not match.", "error")
        return redirect(url_for("settings.index"))
    try:
        set_admin_password(cfg, new)
    except BAError as exc:
        flash(str(exc), "error")
        return redirect(url_for("settings.index"))

    start_session(cfg)
    flash("Admin password changed. Every other signed-in browser is now signed out.", "ok")
    return redirect(url_for("settings.index"))


# ------------------------------------------------------------- helpers -------
def _interval(raw) -> int | None:
    try:
        minutes = int(str(raw).strip())
    except (TypeError, ValueError):
        return None
    return minutes if MIN_INTERVAL <= minutes <= MAX_INTERVAL else None


def _counts(svc) -> dict:
    """Items by kind. Cheap at the stated scale, and the only number that tells
    an administrator whether the import really landed."""
    try:
        rows = svc.descendants(svc.root()["id"], include_deleted=True)
    except BAError:  # pragma: no cover - only if the root itself is missing
        return {"files": 0, "folders": 0, "deleted": 0}
    return {
        "files": sum(1 for r in rows if not r["is_dir"]),
        "folders": sum(1 for r in rows if r["is_dir"]),
        "deleted": sum(1 for r in rows if r["status"] != "active"),
    }


def _snapshots(svc) -> dict:
    """`ba.service.publish` is a later build phase and may not exist yet."""
    try:
        return {"rows": svc.list_snapshots(), "note": None}
    except ImportError:
        return {"rows": [], "note": "Snapshots arrive with the publish pipeline."}
    except BAError as exc:
        return {"rows": [], "note": str(exc)}
    except Exception as exc:  # pragma: no cover - a later phase misbehaving
        return {"rows": [], "note": f"The snapshot list is unavailable: {exc}"}
