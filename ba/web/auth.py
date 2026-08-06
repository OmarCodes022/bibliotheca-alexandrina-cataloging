"""Single admin password, session cookie, and a login throttle.

Deliberately independent of the MCP bearer token: the browser surface and the
AI surface must be revocable separately, and a session cookie must never grant
tool access. The password fingerprint is stored in the session so changing the
password logs every browser out without any server-side session store.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import time
from functools import wraps

from flask import current_app, jsonify, redirect, render_template, request, session, url_for

from ..config import Config
from ..errors import Invalid

SESSION_KEY = "ba_admin"
MIN_LENGTH = 8

# scrypt cost. 16 MiB of memory per attempt: slow enough to make a LAN brute
# force pointless, fast enough that a login never feels laggy.
_N, _R, _P, _DKLEN = 2**14, 8, 1, 32

MAX_FAILURES = 10
WINDOW_SECONDS = 300
_ATTEMPTS: dict[str, tuple[float, int]] = {}


# ------------------------------------------------------------- hashing ------
def _derive(pw: str, salt: bytes) -> bytes:
    return hashlib.scrypt(pw.encode("utf-8"), salt=salt, n=_N, r=_R, p=_P, dklen=_DKLEN)


def hash_password(pw: str) -> str:
    """Return "scrypt$<salt_hex>$<hash_hex>". Salted, so equal passwords differ."""
    salt = secrets.token_bytes(16)
    return f"scrypt${salt.hex()}${_derive(pw, salt).hex()}"


def verify_password(pw: str, stored: str) -> bool:
    parts = (stored or "").split("$")
    if len(parts) != 3 or parts[0] != "scrypt":
        return False
    try:
        salt, expected = bytes.fromhex(parts[1]), bytes.fromhex(parts[2])
    except ValueError:
        return False
    return hmac.compare_digest(_derive(pw, salt), expected)


def set_admin_password(cfg: Config, pw: str) -> None:
    if len(pw or "") < MIN_LENGTH:
        raise Invalid(f"The password must be at least {MIN_LENGTH} characters.")
    cfg.admin_password_hash = hash_password(pw)
    cfg.save()


# ------------------------------------------------------------- session ------
def current_cfg() -> Config:
    """Read config off the one Service the app owns, avoiding an import cycle."""
    return current_app.extensions["ba_service"].cfg


def password_set(cfg: Config | None = None) -> bool:
    return bool((cfg or current_cfg()).admin_password_hash)


def _fingerprint(stored: str) -> str:
    return hashlib.sha256(stored.encode("utf-8")).hexdigest()[:32]


def start_session(cfg: Config) -> None:
    session[SESSION_KEY] = _fingerprint(cfg.admin_password_hash)
    session.permanent = True


def end_session() -> None:
    session.pop(SESSION_KEY, None)


def is_logged_in() -> bool:
    cfg = current_cfg()
    token = session.get(SESSION_KEY)
    if not token or not password_set(cfg):
        return False
    return hmac.compare_digest(str(token), _fingerprint(cfg.admin_password_hash))


def read_allowed() -> bool:
    return is_logged_in() or bool(current_cfg().public_read)


# ------------------------------------------------------- rate limiting ------
def rate_limited(ip: str) -> bool:
    start, count = _ATTEMPTS.get(ip, (0.0, 0))
    return count >= MAX_FAILURES and (time.time() - start) < WINDOW_SECONDS


def record_failure(ip: str) -> None:
    start, count = _ATTEMPTS.get(ip, (0.0, 0))
    if (time.time() - start) >= WINDOW_SECONDS:
        start, count = time.time(), 0
    _ATTEMPTS[ip] = (start, count + 1)


def clear_failures(ip: str) -> None:
    _ATTEMPTS.pop(ip, None)


def reset_rate_limits() -> None:
    _ATTEMPTS.clear()


def client_ip() -> str:
    return request.remote_addr or "unknown"


# ---------------------------------------------------------- decorators ------
def _wants_json() -> bool:
    return request.path.startswith("/api/")


def _refuse(code: str, message: str, status: int):
    if _wants_json():
        return jsonify({"error": code, "message": message}), status
    return render_template("error.html", status=status, code=code, message=message), status


def _deny_anonymous():
    if _wants_json():
        return jsonify({"error": "unauthorized", "message": "Sign in to continue."}), 401
    return redirect(url_for("auth.login", next=request.full_path.rstrip("?")))


def login_required(fn):
    """Gate a write surface. Refuses outright until a password exists."""

    @wraps(fn)
    def wrapper(*args, **kwargs):
        if not password_set():
            return _refuse("no_password", "Set an admin password before making changes.", 403)
        if not is_logged_in():
            return _deny_anonymous()
        return fn(*args, **kwargs)

    return wrapper


def read_required(fn):
    """Gate a read surface. Open to everyone only when public_read is on."""

    @wraps(fn)
    def wrapper(*args, **kwargs):
        if not read_allowed():
            return _deny_anonymous()
        return fn(*args, **kwargs)

    return wrapper
