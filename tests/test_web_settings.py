"""The settings page: share, schedule, rights probe, snapshots, password."""

from __future__ import annotations

import pytest

from ba.config import Config
from ba.platform import posix
from ba.web import auth, create_app
from ba.web.auth import verify_password

PASSWORD = "workspace-pass"
NEW_PASSWORD = "another-workspace-pass"


@pytest.fixture
def app(cfg):
    auth.reset_rate_limits()
    auth.set_admin_password(cfg, PASSWORD)
    application = create_app(cfg)
    application.config["TESTING"] = True
    yield application
    application.extensions["ba_service"].close()


@pytest.fixture
def svc(app):
    return app.extensions["ba_service"]


@pytest.fixture
def imported(svc):
    svc.import_share()
    return svc


@pytest.fixture
def client(app):
    c = app.test_client()
    c.post("/login", data={"password": PASSWORD})
    return c


def body(response) -> str:
    return response.get_data(as_text=True)


# ---------------------------------------------------------------- page ------
def test_settings_shows_share_backend_interval_and_probe(client, imported, share):
    html = body(client.get("/settings/"))
    assert str(share) in html
    assert "posix" in html
    assert 'value="15"' in html
    assert "passed" in html
    assert "descriptor write succeeded" in html


def test_settings_shows_the_item_counts_after_import(client, imported):
    html = body(client.get("/settings/"))
    assert "5 files" in html      # the fixture share holds five files
    assert "4 folders" in html    # and four folders


def test_settings_lists_the_snapshots(client, imported):
    html = body(client.get("/settings/"))
    assert "Snapshots" in html
    assert "Nothing has been published yet." in html


# --------------------------------------------------------------- probe ------
def test_probe_rerun_updates_the_displayed_result(client, imported):
    assert "passed" in body(client.get("/settings/"))

    posix.PROBE_SHOULD_FAIL = True
    assert "Rights probe failed" in body(client.post("/settings/probe", follow_redirects=True))
    assert "failed" in body(client.get("/settings/"))

    posix.PROBE_SHOULD_FAIL = False
    assert "Rights probe passed" in body(client.post("/settings/probe", follow_redirects=True))
    assert "passed" in body(client.get("/settings/"))


def test_a_failed_probe_raises_the_permanent_banner_everywhere(client, imported):
    """SPEC line 121: a failed rights probe surfaces a permanent banner.

    Permanent means every page, not just the one that ran the probe, so the
    unrelated browse page is where this is checked.
    """
    assert "Rights probe failed." not in body(client.get("/browse/"))

    posix.PROBE_SHOULD_FAIL = True
    client.post("/settings/probe")

    assert "Rights probe failed." in body(client.get("/settings/"))
    browse = body(client.get("/browse/"))
    assert "Rights probe failed." in browse
    assert "simulated: WRITE_DAC denied on share" in browse
    assert "skip permission reapplication" in browse


# ------------------------------------------------------------ schedule ------
def test_changing_the_schedule_persists_and_shows_on_reload(client, cfg):
    resp = client.post("/settings/schedule", data={"interval": "30", "enabled": "1"},
                       follow_redirects=True)
    assert "Schedule saved" in body(resp)

    reloaded = Config.load(cfg.root)
    assert reloaded.sync_interval_minutes == 30
    assert reloaded.sync_enabled is True
    assert 'value="30"' in body(client.get("/settings/"))


def test_leaving_the_box_unchecked_disables_the_schedule(client, cfg):
    client.post("/settings/schedule", data={"interval": "45"})
    reloaded = Config.load(cfg.root)
    assert reloaded.sync_interval_minutes == 45
    assert reloaded.sync_enabled is False


def test_a_nonsense_interval_is_rejected(client, cfg):
    resp = client.post("/settings/schedule", data={"interval": "0"}, follow_redirects=True)
    assert "whole number of minutes" in body(resp)
    resp = client.post("/settings/schedule", data={"interval": "later"}, follow_redirects=True)
    assert "whole number of minutes" in body(resp)
    assert cfg.sync_interval_minutes == 15


# ------------------------------------------------------------ password ------
def test_password_change_needs_the_current_password(client, cfg):
    resp = client.post(
        "/settings/password",
        data={"current": "not-the-password", "password": NEW_PASSWORD, "confirm": NEW_PASSWORD},
        follow_redirects=True,
    )
    assert "not the current password" in body(resp)
    assert verify_password(PASSWORD, cfg.admin_password_hash)


def test_password_change_rejects_mismatch_and_short(client, cfg):
    resp = client.post(
        "/settings/password",
        data={"current": PASSWORD, "password": NEW_PASSWORD, "confirm": "something-else"},
        follow_redirects=True,
    )
    assert "do not match" in body(resp)

    resp = client.post(
        "/settings/password",
        data={"current": PASSWORD, "password": "short", "confirm": "short"},
        follow_redirects=True,
    )
    assert "at least 8 characters" in body(resp)
    assert verify_password(PASSWORD, cfg.admin_password_hash)


def test_changing_the_password_swaps_which_one_signs_in(app, client, cfg):
    resp = client.post(
        "/settings/password",
        data={"current": PASSWORD, "password": NEW_PASSWORD, "confirm": NEW_PASSWORD},
        follow_redirects=True,
    )
    assert resp.status_code == 200
    assert "password changed" in body(resp).lower()
    assert verify_password(NEW_PASSWORD, cfg.admin_password_hash)

    fresh = app.test_client()
    assert fresh.post("/login", data={"password": PASSWORD}).status_code == 401
    assert fresh.post("/login", data={"password": NEW_PASSWORD}).status_code == 302


# ---------------------------------------------------------------- auth ------
@pytest.mark.parametrize("path", ["/settings/probe", "/settings/schedule", "/settings/password"])
def test_mutating_routes_require_login(app, path):
    resp = app.test_client().post(path, data={})
    assert resp.status_code == 302
    assert "/login" in resp.headers["Location"]
