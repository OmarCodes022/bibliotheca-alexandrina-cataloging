"""Login, logout, and the first-run password form.

There is one password and no accounts (SPEC line 193). The first run has no
password at all, so the login page becomes a set-password form and every write
route refuses until that is done.
"""

from __future__ import annotations

from flask import Blueprint, flash, redirect, render_template, request, url_for

from ...errors import Invalid
from ..auth import (
    clear_failures,
    client_ip,
    current_cfg,
    end_session,
    is_logged_in,
    password_set,
    rate_limited,
    record_failure,
    set_admin_password,
    start_session,
    verify_password,
)

bp = Blueprint("auth", __name__)


@bp.route("/login", methods=["GET", "POST"])
def login():
    cfg = current_cfg()
    if not password_set(cfg):
        return render_template("login.html", needs_setup=True)
    if request.method == "GET":
        if is_logged_in():
            return redirect(url_for("browse.browse"))
        return render_template("login.html", needs_setup=False)

    ip = client_ip()
    if rate_limited(ip):
        return render_template(
            "login.html",
            needs_setup=False,
            error="Too many failed attempts. Wait five minutes and try again.",
        ), 429

    if verify_password(request.form.get("password", ""), cfg.admin_password_hash):
        clear_failures(ip)
        start_session(cfg)
        return redirect(_safe_next() or url_for("browse.browse"))

    record_failure(ip)
    return render_template("login.html", needs_setup=False, error="Incorrect password."), 401


@bp.post("/login/setup")
def setup():
    """First run only. Once a password exists this is closed for good."""
    cfg = current_cfg()
    if password_set(cfg):
        return redirect(url_for("auth.login"))

    pw = request.form.get("password", "")
    if pw != request.form.get("confirm", ""):
        return render_template(
            "login.html", needs_setup=True, error="The two passwords do not match."
        ), 400
    try:
        set_admin_password(cfg, pw)
    except Invalid as e:
        return render_template("login.html", needs_setup=True, error=str(e)), 400

    start_session(cfg)
    flash("Admin password set. You are signed in.", "ok")
    return redirect(url_for("browse.browse"))


@bp.post("/logout")
def logout():
    end_session()
    flash("Signed out.", "ok")
    return redirect(url_for("auth.login"))


def _safe_next() -> str | None:
    """Only same-site relative targets, so login cannot be an open redirect."""
    target = request.form.get("next") or request.args.get("next") or ""
    if target.startswith("/") and not target.startswith("//"):
        return target
    return None
