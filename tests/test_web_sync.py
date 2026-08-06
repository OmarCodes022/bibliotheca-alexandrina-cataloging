"""The sync page, the manual pass, and one-at-a-time conflict resolution."""

from __future__ import annotations

import re

import pytest

from ba.web import auth, create_app

PASSWORD = "workspace-pass"

ORDERS = "Acquisitions/2024/orders.csv"
RDA = "Cataloging Manuals/rda.txt"

SHARE_TEXT = "id,title\n1,Book\n2,Journal from the share\n"
WS_TEXT = "id,title\n1,Book\n3,Map added in the workspace\n"
SHARE_BIN = b"\x00PK share payload\x00\xff"
WS_BIN = b"\x00PK workspace payload\x00\xff"


@pytest.fixture
def app(cfg):
    """A wired app with a known admin password and its own Service."""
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
    """The fixture share imported through the app's own service."""
    svc.import_share()
    return svc


@pytest.fixture
def client(app):
    c = app.test_client()
    c.post("/login", data={"password": PASSWORD})
    return c


def body(response) -> str:
    return response.get_data(as_text=True)


def _make_conflict(svc, share, relpath: str, share_side, ws_side) -> dict:
    """Edit the same file on both sides, sync, and return the conflict row."""
    item = svc.find_by_path(relpath)
    target = share / relpath
    if isinstance(share_side, bytes):
        target.write_bytes(share_side)
    else:
        target.write_text(share_side, encoding="utf-8")
    svc.replace_content(item["id"], ws_side if isinstance(ws_side, bytes)
                        else ws_side.encode("utf-8"))
    svc.sync()
    rows = svc.get_conflicts()
    assert len(rows) == 1, rows
    return rows[0]


@pytest.fixture
def conflict(imported, share):
    return _make_conflict(imported, share, ORDERS, SHARE_TEXT, WS_TEXT)


@pytest.fixture
def binary_conflict(imported, share):
    return _make_conflict(imported, share, RDA, SHARE_BIN, WS_BIN)


# --------------------------------------------------------------- status -----
def test_sync_page_before_any_run(client, imported):
    html = body(client.get("/sync/"))
    assert "No sync has run yet" in html
    assert "reachable" in html
    assert "Every 15 minutes" in html


def test_sync_page_shows_the_outcome_after_a_run(client, imported, share):
    (share / "readme.txt").write_text("changed on the share\n", encoding="utf-8")
    client.post("/sync/run")
    html = body(client.get("/sync/"))
    assert "No sync has run yet" not in html
    assert "1 pulled" in html


def test_the_page_reports_the_scheduler_thread(app, client, imported):
    """The page reports the thread and never controls it."""
    assert "Scheduler thread" in body(client.get("/sync/"))
    assert "stopped" in body(client.get("/sync/"))

    from ba.service.scheduler import SyncScheduler

    imported.cfg.sync_enabled = True
    sched = SyncScheduler(imported, interval_minutes=600)   # long: it never fires here
    app.extensions["ba_scheduler"] = sched
    sched.start()
    try:
        assert "running" in body(client.get("/sync/"))
    finally:
        sched.stop()


def test_pending_publish_shows_what_a_publish_would_carry(client, imported, svc):
    item = imported.find_by_path(ORDERS)
    imported.replace_content(item["id"], WS_TEXT.encode("utf-8"))
    html = body(client.get("/sync/"))
    assert "Pending changes a publish would carry" in html
    assert "orders.csv" in html


def test_pending_publish_explains_why_publish_is_blocked(client, conflict):
    """An open conflict blocks publish; the sync page says so rather than erroring."""
    html = body(client.get("/sync/"))
    assert "must be resolved before publishing" in html


def test_opening_the_sync_page_does_not_run_a_sync(client, imported, share):
    """A status page must not scan the share as a side effect of being read."""
    (share / "readme.txt").write_text("changed on the share\n", encoding="utf-8")
    client.get("/sync/")
    assert (imported.cfg.workspace / "readme.txt").read_text(encoding="utf-8") == \
        "department share\n"
    assert "No sync has run yet" in body(client.get("/sync/"))


# ------------------------------------------------------------------ run -----
def test_run_pulls_a_share_side_edit(client, imported, share):
    (share / "readme.txt").write_text("changed on the share\n", encoding="utf-8")
    resp = client.post("/sync/run", follow_redirects=True)
    assert resp.status_code == 200
    assert (imported.cfg.workspace / "readme.txt").read_text(encoding="utf-8") == \
        "changed on the share\n"
    html = body(resp)
    assert "1 pulled" in html
    assert "readme.txt" in html


# ------------------------------------------------------------- conflicts ----
def test_conflict_queue_is_empty_when_there_are_none(client, imported):
    assert "No open conflicts." in body(client.get("/sync/conflicts"))


def test_conflict_queue_lists_a_real_conflict(client, conflict):
    html = body(client.get("/sync/conflicts"))
    assert "both modified" in html
    assert "orders.csv" in html
    assert f"/sync/conflicts/{conflict['id']}" in html
    assert "No open conflicts." not in html


def test_resolution_screen_shows_both_texts_and_the_consequences(client, conflict):
    html = body(client.get(f"/sync/conflicts/{conflict['id']}"))
    assert "Journal from the share" in html
    assert "Map added in the workspace" in html
    assert "Line by line" in html
    assert "Keep the share version" in html
    assert "Keep the workspace version" in html
    # the consequence of each button, spelled out before the click
    assert "The next publish leaves this file on the share as it is now." in html
    assert "overwrites the share" in html
    assert "Nothing is destroyed by this choice." in html


def test_binary_conflict_shows_sizes_and_downloads_instead_of_a_diff(client, binary_conflict):
    cid = binary_conflict["id"]
    html = body(client.get(f"/sync/conflicts/{cid}"))
    assert "Binary content" in html
    assert "Line by line" not in html
    assert f"{len(SHARE_BIN)} B" in html
    assert f"{len(WS_BIN)} B" in html
    assert f"/sync/conflicts/{cid}/side/share" in html
    assert f"/sync/conflicts/{cid}/side/workspace" in html


def test_downloading_each_side_returns_the_right_bytes(client, binary_conflict):
    cid = binary_conflict["id"]
    share_resp = client.get(f"/sync/conflicts/{cid}/side/share")
    ws_resp = client.get(f"/sync/conflicts/{cid}/side/workspace")
    assert share_resp.data == SHARE_BIN
    assert ws_resp.data == WS_BIN
    assert "attachment" in share_resp.headers["Content-Disposition"]


def test_unknown_side_and_unknown_conflict_are_404(client, conflict):
    assert client.get(f"/sync/conflicts/{conflict['id']}/side/mine").status_code == 404
    assert client.get("/sync/conflicts/9999").status_code == 404


# -------------------------------------------------------------- resolve -----
def test_resolving_kept_share_overwrites_the_workspace(client, imported, conflict):
    resp = client.post(f"/sync/conflicts/{conflict['id']}/resolve",
                       data={"resolution": "kept_share"}, follow_redirects=True)
    assert resp.status_code == 200
    assert (imported.cfg.workspace / ORDERS).read_text(encoding="utf-8") == SHARE_TEXT
    assert imported.get_conflicts() == []
    assert "kept the share version" in body(resp)


def test_resolving_kept_workspace_keeps_the_workspace_copy(client, imported, conflict):
    resp = client.post(f"/sync/conflicts/{conflict['id']}/resolve",
                       data={"resolution": "kept_workspace"}, follow_redirects=True)
    assert resp.status_code == 200
    assert (imported.cfg.workspace / ORDERS).read_text(encoding="utf-8") == WS_TEXT
    assert imported.get_conflicts() == []
    assert "kept the workspace version" in body(resp)


def test_resolving_an_already_resolved_conflict_shows_an_error(client, imported, conflict):
    url = f"/sync/conflicts/{conflict['id']}/resolve"
    client.post(url, data={"resolution": "kept_share"})
    resp = client.post(url, data={"resolution": "kept_workspace"}, follow_redirects=True)
    assert resp.status_code == 200
    assert "already resolved" in body(resp).lower()


def test_an_invalid_resolution_is_rejected(client, imported, conflict):
    resp = client.post(f"/sync/conflicts/{conflict['id']}/resolve",
                       data={"resolution": "kept_whatever"}, follow_redirects=True)
    assert resp.status_code == 200
    assert "Resolution must be one of" in body(resp)
    assert len(imported.get_conflicts()) == 1


def test_nothing_in_the_ui_resolves_more_than_one_conflict(app, client, conflict):
    """SPEC line 148: "Conflicts are never auto-resolved. The UI lists them with
    both versions viewable/downloadable; the administrator picks a side per item."

    A resolve-all button would be that mistake with extra steps, so its absence
    is asserted rather than assumed: every resolve target in the rendered pages
    and in the url map has to name one conflict id.
    """
    pages = [
        body(client.get("/sync/")),
        body(client.get("/sync/conflicts")),
        body(client.get(f"/sync/conflicts/{conflict['id']}")),
    ]
    targets = [t for html in pages
               for t in re.findall(r'(?:action|href|formaction)="([^"]*)"', html)]
    resolvers = [t for t in targets if "resolve" in t]
    assert resolvers, "the test would be vacuous if no resolve control existed"
    for target in resolvers:
        assert re.fullmatch(r"/sync/conflicts/\d+/resolve", target), target

    rules = [r for r in app.url_map.iter_rules() if r.endpoint.startswith("sync.")]
    for rule in rules:
        if "resolve" in rule.rule:
            assert "<int:conflict_id>" in rule.rule, rule.rule
    assert not [r for r in rules
                if any(word in r.endpoint.lower() for word in ("all", "bulk", "auto"))]


# ----------------------------------------------------------------- auth -----
@pytest.mark.parametrize("path,data", [
    ("/sync/run", {}),
    ("/sync/conflicts/1/resolve", {"resolution": "kept_share"}),
])
def test_mutating_routes_require_login(app, imported, path, data):
    resp = app.test_client().post(path, data=data)
    assert resp.status_code == 302
    assert "/login" in resp.headers["Location"]
