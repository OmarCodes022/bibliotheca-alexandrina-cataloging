"""Flask application factory.

One `Service` is built here and shared by every request. The process owns it,
so nothing in the web layer ever closes it. Routes reach it only through
`current_service()`, which keeps the "single service layer" rule enforceable by
inspection: no route imports a service module directly.
"""

from __future__ import annotations

from importlib import import_module

from flask import Flask, current_app, jsonify, render_template, request
from werkzeug.exceptions import HTTPException

from ..config import Config
from ..errors import BAError
from . import filters

# Registered unconditionally. Everything else is a later build phase and may
# simply not exist yet, so a missing module is skipped rather than fatal.
CORE_BLUEPRINTS = ("browse", "auth_routes")
OPTIONAL_BLUEPRINTS = ("items", "upload", "history", "sync", "publish", "navpages",
                       "settings", "links")


def current_service():
    """The one Service instance, for use inside a request."""
    return current_app.extensions["ba_service"]


def create_app(cfg: Config) -> Flask:
    app = Flask(__name__)
    app.secret_key = cfg.secret_key
    app.config["BA_CONFIG"] = cfg

    from ..service import Service

    app.extensions["ba_service"] = Service.open(cfg)

    filters.register(app)
    _register_blueprints(app)
    _register_errors(app)
    _register_context(app)
    return app


def _register_blueprints(app: Flask) -> None:
    for name in CORE_BLUEPRINTS:
        _add(app, name, required=True)
    for name in OPTIONAL_BLUEPRINTS:
        _add(app, name, required=False)


def _add(app: Flask, name: str, *, required: bool) -> None:
    try:
        module = import_module(f".routes.{name}", __package__)
    except ImportError:
        if required:
            raise
        return
    bp = getattr(module, "bp", None)
    if bp is not None:
        app.register_blueprint(bp)


# ------------------------------------------------------------- errors -------
def _wants_json() -> bool:
    return request.path.startswith("/api/")


def _register_errors(app: Flask) -> None:
    @app.errorhandler(BAError)
    def _ba_error(e: BAError):
        status = getattr(e, "http_status", 400)
        if _wants_json():
            return jsonify({"error": e.code, "message": str(e)}), status
        return render_template("error.html", status=status, code=e.code, message=str(e)), status

    @app.errorhandler(404)
    def _not_found(e):
        return _http_error(e, 404, "not_found", "That page does not exist.")

    @app.errorhandler(403)
    def _forbidden(e):
        return _http_error(e, 403, "forbidden", "You are not allowed to do that.")

    @app.errorhandler(500)
    def _server_error(e):  # pragma: no cover - exercised only by real crashes
        return _http_error(e, 500, "server_error", "Something went wrong on the server.")


def _http_error(e, status: int, code: str, fallback: str):
    message = e.description if isinstance(e, HTTPException) and e.description else fallback
    if _wants_json():
        return jsonify({"error": code, "message": message}), status
    return render_template("error.html", status=status, code=code, message=message), status


# ------------------------------------------------------------ context -------
def _register_context(app: Flask) -> None:
    @app.context_processor
    def _inject():
        from .auth import is_logged_in, password_set

        return {
            "logged_in": is_logged_in(),
            "password_set": password_set(),
            "public_read": bool(current_service().cfg.public_read),
            "probe": _probe_status(),
        }


def _probe_status() -> dict | None:
    """The rights-probe banner. Owned by another module that may not exist yet.

    Only a definite failure warrants the banner: `ok is None` means the probe
    has never run, which is the normal state before the first import.
    """
    try:
        status = current_service().probe_status()
    except Exception:
        return None
    return status if isinstance(status, dict) and status.get("ok") is False else None
