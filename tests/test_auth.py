"""The single admin password: first run, sign in, throttle, public read."""

from __future__ import annotations

import pytest

from ba.web import auth, create_app
from ba.web.auth import SESSION_KEY, hash_password, login_required, verify_password

PASSWORD = "workspace-pass"


def _build(cfg):
    """An app with two probe write routes, registered before any request."""
    auth.reset_rate_limits()
    app = create_app(cfg)
    app.config["TESTING"] = True

    @app.post("/api/_write_probe")
    @login_required
    def _api_probe():
        return {"ok": True}

    @app.post("/_write_probe")
    @login_required
    def _html_probe():
        return "written"

    return app


@pytest.fixture
def fresh_app(cfg):
    """First run: no password has been set yet."""
    app = _build(cfg)
    yield app
    app.extensions["ba_service"].close()


@pytest.fixture
def app(cfg):
    auth.set_admin_password(cfg, PASSWORD)
    app = _build(cfg)
    yield app
    app.extensions["ba_service"].close()


def body(response) -> str:
    return response.get_data(as_text=True)


# ------------------------------------------------------------- hashing ------
def test_hash_verify_round_trip():
    stored = hash_password(PASSWORD)
    assert stored.startswith("scrypt$")
    assert verify_password(PASSWORD, stored)
    assert not verify_password("wrong-password", stored)


def test_hashes_are_salted():
    assert hash_password(PASSWORD) != hash_password(PASSWORD)


def test_verify_rejects_junk():
    assert not verify_password(PASSWORD, "")
    assert not verify_password(PASSWORD, "plaintext")
    assert not verify_password(PASSWORD, "scrypt$zz$zz")


def test_set_admin_password_persists(cfg):
    auth.set_admin_password(cfg, PASSWORD)
    assert verify_password(PASSWORD, cfg.admin_password_hash)
    from ba.config import Config

    assert Config.load(cfg.root).admin_password_hash == cfg.admin_password_hash


def test_set_admin_password_rejects_short(cfg):
    from ba.errors import Invalid

    with pytest.raises(Invalid):
        auth.set_admin_password(cfg, "short")


# ------------------------------------------------------------ first run -----
def test_login_page_offers_setup_when_no_password(fresh_app):
    html = body(fresh_app.test_client().get("/login"))
    assert "Set the admin password" in html
    assert "/login/setup" in html


def test_setup_sets_password_and_signs_in(fresh_app, cfg):
    client = fresh_app.test_client()
    resp = client.post("/login/setup", data={"password": PASSWORD, "confirm": PASSWORD})
    assert resp.status_code == 302
    assert resp.headers["Location"].endswith("/browse/")
    assert verify_password(PASSWORD, cfg.admin_password_hash)
    with client.session_transaction() as session:
        assert SESSION_KEY in session
    assert client.post("/api/_write_probe").get_json() == {"ok": True}


def test_setup_rejects_mismatch_and_short(fresh_app, cfg):
    client = fresh_app.test_client()
    assert client.post("/login/setup", data={"password": PASSWORD, "confirm": "x"}).status_code == 400
    assert client.post("/login/setup", data={"password": "abc", "confirm": "abc"}).status_code == 400
    assert cfg.admin_password_hash == ""


def test_setup_is_closed_once_a_password_exists(app):
    client = app.test_client()
    resp = client.post("/login/setup", data={"password": "another-pass", "confirm": "another-pass"})
    assert resp.status_code == 302
    assert client.post("/api/_write_probe").status_code == 401


def test_writes_refuse_before_a_password_is_set(fresh_app):
    client = fresh_app.test_client()
    resp = client.post("/api/_write_probe")
    assert resp.status_code == 403
    assert resp.get_json()["error"] == "no_password"
    html_resp = client.post("/_write_probe")
    assert html_resp.status_code == 403
    assert "Set an admin password" in body(html_resp)


# ------------------------------------------------------------- sign in ------
def test_wrong_password_is_rejected(app):
    client = app.test_client()
    resp = client.post("/login", data={"password": "not-the-password"})
    assert resp.status_code == 401
    assert "Incorrect password" in body(resp)
    with client.session_transaction() as session:
        assert SESSION_KEY not in session


def test_correct_password_signs_in_and_logout_clears(app):
    client = app.test_client()
    resp = client.post("/login", data={"password": PASSWORD})
    assert resp.status_code == 302
    with client.session_transaction() as session:
        assert SESSION_KEY in session
    assert client.get("/browse/").status_code == 200

    client.post("/logout")
    with client.session_transaction() as session:
        assert SESSION_KEY not in session
    assert client.get("/browse/").status_code == 302


def test_login_honours_a_relative_next_only(app):
    client = app.test_client()
    resp = client.post("/login", data={"password": PASSWORD, "next": "/browse/?q=x"})
    assert resp.headers["Location"] == "/browse/?q=x"

    client.post("/logout")
    resp = client.post("/login", data={"password": PASSWORD, "next": "//evil.example/"})
    assert resp.headers["Location"].endswith("/browse/")


def test_anonymous_write_is_401_json_and_302_html(app):
    client = app.test_client()
    assert client.post("/api/_write_probe").status_code == 401
    resp = client.post("/_write_probe")
    assert resp.status_code == 302
    assert "/login" in resp.headers["Location"]


# ---------------------------------------------------------- rate limit ------
def test_repeated_failures_are_throttled(app):
    client = app.test_client()
    for _ in range(auth.MAX_FAILURES):
        assert client.post("/login", data={"password": "nope"}).status_code == 401

    resp = client.post("/login", data={"password": "nope"})
    assert resp.status_code == 429
    assert "Too many failed attempts" in body(resp)
    # the throttle holds even for the right password
    assert client.post("/login", data={"password": PASSWORD}).status_code == 429

    auth.reset_rate_limits()
    assert client.post("/login", data={"password": PASSWORD}).status_code == 302


def test_a_successful_sign_in_clears_the_counter(app):
    client = app.test_client()
    for _ in range(auth.MAX_FAILURES - 1):
        client.post("/login", data={"password": "nope"})
    assert client.post("/login", data={"password": PASSWORD}).status_code == 302

    client.post("/logout")
    for _ in range(auth.MAX_FAILURES - 1):
        assert client.post("/login", data={"password": "nope"}).status_code == 401


# --------------------------------------------------------- public read ------
def test_public_read_opens_browse_but_not_writes(cfg):
    cfg.public_read = True
    auth.set_admin_password(cfg, PASSWORD)
    app = _build(cfg)
    try:
        client = app.test_client()
        assert client.get("/browse/").status_code == 200
        assert client.get("/api/tree").status_code == 200
        assert client.post("/api/_write_probe").status_code == 401
    finally:
        app.extensions["ba_service"].close()


def test_public_read_off_blocks_browse(app):
    assert app.test_client().get("/browse/").status_code == 302


def test_changing_the_password_invalidates_sessions(app, cfg):
    client = app.test_client()
    client.post("/login", data={"password": PASSWORD})
    assert client.get("/browse/").status_code == 200

    auth.set_admin_password(cfg, "a-new-password")
    assert client.get("/browse/").status_code == 302
