"""Browse, canonical /id/ links, raw serving, and the tree API."""

from __future__ import annotations

import pytest

from ba.web import create_app
from ba.web import auth

PASSWORD = "workspace-pass"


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
def tree(svc):
    """A small workspace built through the service, never through import."""
    root = svc.root()
    manuals = svc.create_folder(root["id"], "Cataloging Manuals")
    acq = svc.create_folder(root["id"], "Acquisitions")
    year = svc.create_folder(acq["id"], "2024")
    return {
        "root": root,
        "manuals": manuals,
        "acq": acq,
        "year": year,
        "rda": svc.create_file(manuals["id"], "rda.txt", b"RDA guidance\n"),
        "orders": svc.create_file(year["id"], "orders.csv", b"id,title\n1,Book\n"),
        "readme": svc.create_file(root["id"], "readme.txt", b"department share\n"),
    }


@pytest.fixture
def client(app):
    c = app.test_client()
    c.post("/login", data={"password": PASSWORD})
    return c


def body(response) -> str:
    return response.get_data(as_text=True)


# ------------------------------------------------------------- browse -------
def test_root_redirect(client):
    resp = client.get("/")
    assert resp.status_code == 302
    assert resp.headers["Location"].endswith("/browse/")


def test_browse_root_lists_children(client, tree):
    html = body(client.get("/browse/"))
    assert "Cataloging Manuals" in html
    assert "readme.txt" in html
    # a grandchild is not listed at the root
    assert "orders.csv" not in html


def test_browse_subfolder_and_breadcrumbs(client, tree):
    resp = client.get(f"/browse/{tree['year']['id']}")
    html = body(resp)
    assert resp.status_code == 200
    assert "orders.csv" in html
    assert f"/browse/{tree['root']['id']}" in html
    assert f"/browse/{tree['acq']['id']}" in html
    assert "Workspace" in html


def test_browse_unknown_item_is_404(client, tree):
    assert client.get("/browse/9999").status_code == 404


def test_query_filters_across_the_tree(client, tree):
    html = body(client.get("/browse/?q=orders"))
    assert "orders.csv" in html
    assert "rda.txt" not in html


def test_show_deleted_toggle(client, svc, tree):
    svc.soft_delete(tree["readme"]["id"])
    assert "readme.txt" not in body(client.get("/browse/"))
    assert "readme.txt" in body(client.get("/browse/?deleted=1"))


def test_browse_of_a_file_redirects_to_its_id_link(client, tree):
    resp = client.get(f"/browse/{tree['readme']['id']}")
    assert resp.status_code == 302
    assert resp.headers["Location"].endswith(f"/id/{tree['readme']['id']}")


# ------------------------------------------------------- canonical links ----
def test_id_link_redirects_for_a_folder(client, tree):
    resp = client.get(f"/id/{tree['acq']['id']}")
    assert resp.status_code == 302
    assert resp.headers["Location"].endswith(f"/browse/{tree['acq']['id']}")


def test_id_link_serves_a_file(client, tree):
    resp = client.get(f"/id/{tree['rda']['id']}")
    assert resp.status_code == 200
    assert resp.data == b"RDA guidance\n"


# ---------------------------------------------------------------- raw -------
def test_raw_serves_bytes_and_type(client, tree):
    resp = client.get(f"/raw/{tree['orders']['id']}")
    assert resp.status_code == 200
    assert resp.data == b"id,title\n1,Book\n"
    assert resp.mimetype == "text/csv"


def test_raw_download_is_an_attachment(client, tree):
    resp = client.get(f"/raw/{tree['rda']['id']}?download=1")
    assert "attachment" in resp.headers["Content-Disposition"]
    assert "rda.txt" in resp.headers["Content-Disposition"]


def test_raw_404s_for_folder_unknown_and_deleted(client, svc, tree):
    assert client.get(f"/raw/{tree['acq']['id']}").status_code == 404
    assert client.get("/raw/98765").status_code == 404
    svc.soft_delete(tree["rda"]["id"])
    assert client.get(f"/raw/{tree['rda']['id']}").status_code == 404


# ---------------------------------------------------------------- api -------
def test_api_tree_shape(client, tree):
    data = client.get("/api/tree").get_json()
    assert data["id"] == tree["root"]["id"]
    names = {c["name"] for c in data["children"]}
    assert {"Acquisitions", "Cataloging Manuals", "readme.txt"} <= names
    folder = next(c for c in data["children"] if c["name"] == "Acquisitions")
    assert folder["children"] is None  # depth 1: not expanded


def test_api_tree_depth_and_item_id(client, tree):
    data = client.get(f"/api/tree?item_id={tree['acq']['id']}&depth=2").get_json()
    assert data["name"] == "Acquisitions"
    year = data["children"][0]
    assert year["name"] == "2024"
    assert [c["name"] for c in year["children"]] == ["orders.csv"]


def test_api_error_is_json(client):
    resp = client.get("/api/tree?item_id=4242")
    assert resp.status_code == 404
    assert resp.get_json()["error"] == "not_found"


def test_healthz_needs_no_auth(app):
    resp = app.test_client().get("/healthz")
    assert resp.status_code == 200
    assert resp.get_json() == {"ok": True}


# --------------------------------------------------------------- auth -------
def test_anonymous_browse_redirects_to_login(app, tree):
    resp = app.test_client().get("/browse/")
    assert resp.status_code == 302
    assert "/login" in resp.headers["Location"]


def test_anonymous_api_gets_json_401(app, tree):
    resp = app.test_client().get("/api/tree")
    assert resp.status_code == 401
    assert resp.get_json()["error"] == "unauthorized"


# ------------------------------------------------------------ escaping ------
def test_markup_in_names_and_query_is_escaped(client, svc, tree):
    svc.create_folder(tree["root"]["id"], "R&D 'field' notes")
    html = body(client.get("/browse/"))
    assert "R&amp;D" in html
    assert "R&D 'field' notes" not in html

    html = body(client.get("/browse/?q=<script>alert(1)</script>"))
    assert "<script>alert(1)</script>" not in html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html
