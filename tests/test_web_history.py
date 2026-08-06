"""The per-item history page, restore, and historical downloads.

History is append-only, so the page is judged on two things: it never loses a
row, and it never offers a restore that cannot work.
"""

from __future__ import annotations

import pytest

from ba.web import auth, create_app
from tests.test_items import assert_consistent

PASSWORD = "workspace-pass"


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
def folder(svc):
    return svc.create_folder(svc.root()["id"], "Cataloging Manuals")


@pytest.fixture
def doc(svc, folder):
    """A file with three content versions, oldest first."""
    item = svc.create_file(folder["id"], "policy.txt", b"draft one\n", author="admin")["id"]
    svc.replace_content(item, b"draft two\n", author="admin")
    svc.replace_content(item, b"final\n", author="admin")
    return item


@pytest.fixture
def pruned_doc(svc, folder):
    """A file whose oldest content has been pruned away, the row surviving."""
    item = svc.create_file(folder["id"], "retired.txt", b"draft one\n", author="admin")["id"]
    svc.replace_content(item, b"draft two\n", author="admin")
    svc.ctx.conn.execute(
        "UPDATE versions SET created_at = '2000-01-01T00:00:00Z' WHERE item_id = ?", (item,)
    )
    assert svc.ctx.blobs.prune(30) == 1
    return item


@pytest.fixture
def client(app):
    c = app.test_client()
    c.post("/login", data={"password": PASSWORD})
    return c


def body(response) -> str:
    return response.get_data(as_text=True)


# ------------------------------------------------------------ the page ------
def test_history_lists_every_version_newest_first(client, svc, doc):
    html = body(client.get(f"/history/{doc}"))
    history = svc.get_history(doc)

    assert len(history) == 3
    positions = [html.index(f"/history/version/{v['id']}/raw") for v in history]
    assert positions == sorted(positions), "newest version first"


def test_history_shows_origin_author_and_size(client, svc, doc):
    svc.restore_version(svc.get_history(doc)[-1]["id"], author="admin")
    html = body(client.get(f"/history/{doc}"))

    assert "workspace_edit" in html
    assert "restore" in html
    assert "admin" in html
    assert "10 B" in html, "the size of 'draft one\\n'"


def test_a_folder_has_no_history_and_no_replace_form(client, folder):
    html = body(client.get(f"/history/{folder['id']}"))
    assert "Folders have no version history." in html
    assert "Replace the contents" not in html


def test_history_of_an_unknown_item_is_404(client):
    assert client.get("/history/9999").status_code == 404


def test_a_tombstone_is_listed_but_not_restorable(client, svc, doc):
    svc.soft_delete(doc)
    html = body(client.get(f"/history/{doc}"))
    tombstone = svc.get_history(doc)[0]

    assert tombstone["blob_hash"] is None
    assert f"/history/version/{tombstone['id']}/restore" not in html
    assert 'type="button" disabled>Restore' in html


# ------------------------------------------------------------- restore ------
def test_restore_appends_a_version_rather_than_rewinding(client, svc, doc, folder):
    before = svc.get_history(doc)
    oldest = before[-1]

    resp = client.post(f"/history/version/{oldest['id']}/restore", data={"item_id": doc})

    assert resp.status_code == 302
    assert resp.headers["Location"].endswith(f"/browse/{folder['id']}")
    after = svc.get_history(doc)
    assert len(after) == len(before) + 1, "a restore is a new version"
    assert after[0]["origin"] == "restore"
    assert {v["id"] for v in before} <= {v["id"] for v in after}, "nothing was dropped"
    assert svc.abs_path(doc).read_bytes() == b"draft one\n"
    assert_consistent(svc)


def test_restore_flashes_what_happened(client, svc, doc):
    oldest = svc.get_history(doc)[-1]
    resp = client.post(f"/history/version/{oldest['id']}/restore",
                       data={"item_id": doc}, follow_redirects=True)
    assert f"Restored version {oldest['id']} of policy.txt." in body(resp)


def test_restoring_a_tombstone_is_refused_with_a_message(client, svc, doc):
    svc.soft_delete(doc)
    tombstone = svc.get_history(doc)[0]

    resp = client.post(f"/history/version/{tombstone['id']}/restore",
                       data={"item_id": doc}, follow_redirects=True)

    assert "deletion marker" in body(resp)
    assert svc.get_item(doc)["status"] == "deleted"
    assert_consistent(svc)


# --------------------------------------------------------------- pruned -----
def test_a_pruned_version_is_shown_as_unavailable_with_restore_disabled(client, svc, pruned_doc):
    history = svc.get_history(pruned_doc)
    oldest, newest = history[-1], history[0]
    assert oldest["pruned"] == 1 and newest["pruned"] == 0

    html = body(client.get(f"/history/{pruned_doc}"))

    assert "not retained" in html
    assert 'type="button" disabled>Restore' in html
    assert f"/history/version/{oldest['id']}/restore" not in html
    assert f"/history/version/{newest['id']}/restore" in html, "the live version still restores"


def test_restoring_a_pruned_version_is_refused_not_attempted(client, svc, pruned_doc):
    oldest = svc.get_history(pruned_doc)[-1]

    resp = client.post(f"/history/version/{oldest['id']}/restore",
                       data={"item_id": pruned_doc}, follow_redirects=True)

    assert "no longer retained" in body(resp)
    assert svc.abs_path(pruned_doc).read_bytes() == b"draft two\n"
    assert_consistent(svc)


def test_downloading_a_pruned_version_is_404(client, svc, pruned_doc):
    oldest = svc.get_history(pruned_doc)[-1]
    resp = client.get(f"/history/version/{oldest['id']}/raw?item={pruned_doc}")
    assert resp.status_code == 404


# ------------------------------------------------------------------ raw -----
def test_raw_returns_the_exact_historical_bytes(client, svc, doc):
    history = svc.get_history(doc)
    assert client.get(f"/history/version/{history[-1]['id']}/raw").data == b"draft one\n"
    assert client.get(f"/history/version/{history[1]['id']}/raw").data == b"draft two\n"
    assert svc.abs_path(doc).read_bytes() == b"final\n", "downloading changes nothing"


def test_raw_is_an_attachment_named_for_its_version(client, svc, doc):
    oldest = svc.get_history(doc)[-1]
    resp = client.get(f"/history/version/{oldest['id']}/raw?item={doc}")

    assert resp.status_code == 200
    disposition = resp.headers["Content-Disposition"]
    assert "attachment" in disposition
    assert f"v{oldest['id']}-policy.txt" in disposition


def test_raw_of_an_unknown_version_is_404(client):
    assert client.get("/history/version/4242/raw").status_code == 404


# ---------------------------------------------------------------- auth ------
def test_the_history_page_needs_a_reader(app, doc):
    resp = app.test_client().get(f"/history/{doc}")
    assert resp.status_code == 302
    assert "/login" in resp.headers["Location"]


def test_version_restore_requires_login(app, svc, doc):
    version = svc.get_history(doc)[0]["id"]
    resp = app.test_client().post(f"/history/version/{version}/restore", data={"item_id": doc})

    assert resp.status_code in (302, 403)
    assert len(svc.get_history(doc)) == 3, "nothing was written"


def test_version_restore_is_post_only(client, svc, doc):
    version = svc.get_history(doc)[0]["id"]
    assert client.get(f"/history/version/{version}/restore").status_code == 405
