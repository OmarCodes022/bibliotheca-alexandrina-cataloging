"""Editing the workspace through the web UI: rename, move, delete, upload.

Every test here drives HTTP only. What it checks after each write is the same
thing the service tests check: the database and the disk still agree, which is
the P1 exit condition (SPEC line 218).
"""

from __future__ import annotations

from io import BytesIO

import pytest

from ba.web import auth, create_app
from tests.test_items import assert_consistent

PASSWORD = "workspace-pass"
ARABIC_NAME = "قائمة الاقتناء ٢٠٢٤.txt"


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


def upload(client, parent_id: int, *files, field: str = "files"):
    """POST a multipart body of (bytes, filename) pairs."""
    payload = [(BytesIO(data), name) for data, name in files]
    return client.post(
        f"/upload/{parent_id}",
        data={field: payload if len(payload) > 1 else payload[0]},
        content_type="multipart/form-data",
    )


# -------------------------------------------------------------- rename ------
def test_rename_form_shows_the_current_name(client, tree):
    resp = client.get(f"/items/{tree['rda']['id']}/rename")
    assert resp.status_code == 200
    assert 'name="name"' in body(resp)
    assert 'value="rda.txt"' in body(resp)


def test_rename_succeeds_redirects_and_moves_the_file(client, svc, tree):
    rda = tree["rda"]["id"]
    resp = client.post(f"/items/{rda}/rename", data={"name": "rda-2024.txt"})

    assert resp.status_code == 302
    assert resp.headers["Location"].endswith(f"/browse/{tree['manuals']['id']}")
    assert svc.get_item(rda)["name"] == "rda-2024.txt"
    assert (svc.cfg.workspace / "Cataloging Manuals/rda-2024.txt").read_bytes() == b"RDA guidance\n"
    assert not (svc.cfg.workspace / "Cataloging Manuals/rda.txt").exists()
    assert_consistent(svc)


def test_rename_flashes_a_plain_confirmation(client, tree):
    resp = client.post(f"/items/{tree['rda']['id']}/rename",
                       data={"name": "rda-2024.txt"}, follow_redirects=True)
    assert "Renamed to rda-2024.txt." in body(resp)


def test_rename_to_a_duplicate_re_renders_with_the_error(client, svc, tree):
    svc.create_file(tree["manuals"]["id"], "taken.txt", b"taken\n")
    resp = client.post(f"/items/{tree['rda']['id']}/rename", data={"name": "taken.txt"})

    assert resp.status_code == 409
    assert "already exists here" in body(resp)
    assert 'name="name"' in body(resp), "the form comes back, not an error page"
    assert svc.get_item(tree["rda"]["id"])["name"] == "rda.txt"
    assert (svc.cfg.workspace / "Cataloging Manuals/taken.txt").read_bytes() == b"taken\n"
    assert_consistent(svc)


@pytest.mark.parametrize("bad", ["CON", "a/b", "", "   ", "trailing.", ".."])
def test_rename_to_an_invalid_name_re_renders_with_the_error(client, svc, tree, bad):
    resp = client.post(f"/items/{tree['rda']['id']}/rename", data={"name": bad})

    assert resp.status_code == 400
    assert "flash-error" in body(resp)
    assert 'name="name"' in body(resp)
    assert svc.get_item(tree["rda"]["id"])["name"] == "rda.txt"
    assert_consistent(svc)


def test_rename_of_a_folder_carries_its_subtree(client, svc, tree):
    client.post(f"/items/{tree['acq']['id']}/rename", data={"name": "Acquisitions (closed)"})
    assert svc.get_item(tree["orders"]["id"])["path"] == "Acquisitions (closed)/2024/orders.csv"
    assert_consistent(svc)


# ---------------------------------------------------------------- move ------
def test_move_succeeds_and_rewrites_the_whole_subtree(client, svc, tree):
    resp = client.post(f"/items/{tree['manuals']['id']}/move",
                       data={"parent_id": tree["acq"]["id"]})

    assert resp.status_code == 302
    assert resp.headers["Location"].endswith(f"/browse/{tree['acq']['id']}")
    assert svc.get_item(tree["manuals"]["id"])["path"] == "Acquisitions/Cataloging Manuals"
    assert svc.get_item(tree["rda"]["id"])["path"] == "Acquisitions/Cataloging Manuals/rda.txt"
    assert (svc.cfg.workspace / "Acquisitions/Cataloging Manuals/rda.txt").exists()
    assert not (svc.cfg.workspace / "Cataloging Manuals").exists()
    assert_consistent(svc)


def test_move_picker_excludes_the_item_and_its_descendants(client, tree):
    html = body(client.get(f"/items/{tree['acq']['id']}/move"))
    assert f'value="{tree["acq"]["id"]}"' not in html, "cannot move into itself"
    assert f'value="{tree["year"]["id"]}"' not in html, "cannot move into its own child"
    assert f'value="{tree["manuals"]["id"]}"' in html
    assert f'value="{tree["root"]["id"]}"' in html, "the workspace root is a destination"


def test_move_picker_is_searchable_and_keyboard_only(client, tree):
    html = body(client.get(f"/items/{tree['rda']['id']}/move?q=Acquisitions"))
    assert f'value="{tree["acq"]["id"]}"' in html
    assert f'value="{tree["manuals"]["id"]}"' not in html
    assert 'type="radio"' in html, "a radio group needs no JavaScript and no mouse"
    assert 'method="post"' in html


def test_move_into_a_descendant_is_refused(client, svc, tree):
    resp = client.post(f"/items/{tree['acq']['id']}/move", data={"parent_id": tree["year"]["id"]})

    assert resp.status_code == 400
    assert "inside itself" in body(resp)
    assert svc.get_item(tree["acq"]["id"])["path"] == "Acquisitions"
    assert_consistent(svc)


def test_move_onto_an_occupied_name_re_renders_with_the_error(client, svc, tree):
    svc.create_folder(tree["acq"]["id"], "Cataloging Manuals")
    resp = client.post(f"/items/{tree['manuals']['id']}/move",
                       data={"parent_id": tree["acq"]["id"]})

    assert resp.status_code == 409
    assert "already exists here" in body(resp)
    assert svc.get_item(tree["manuals"]["id"])["path"] == "Cataloging Manuals"
    assert_consistent(svc)


def test_move_without_a_destination_re_renders(client, tree):
    resp = client.post(f"/items/{tree['rda']['id']}/move", data={})
    assert resp.status_code == 400
    assert "Choose a destination folder." in body(resp)


# -------------------------------------------------------------- delete ------
def test_delete_confirmation_names_the_item_and_its_child_count(client, tree):
    html = body(client.get(f"/items/{tree['acq']['id']}/delete"))
    assert "Acquisitions" in html
    assert "<strong>2</strong>" in html, "2024 and orders.csv go too"


def test_delete_soft_deletes_and_clears_the_disk(client, svc, tree):
    resp = client.post(f"/items/{tree['acq']['id']}/delete")

    assert resp.status_code == 302
    assert svc.get_item(tree["acq"]["id"])["status"] == "deleted"
    assert svc.get_item(tree["orders"]["id"])["status"] == "deleted"
    assert not (svc.cfg.workspace / "Acquisitions").exists()
    # The row is gone from the folder listing, and comes back with "show deleted".
    row = f'href="/browse/{tree["acq"]["id"]}"'
    assert row not in body(client.get("/browse/"))
    assert row in body(client.get("/browse/?deleted=1"))
    assert_consistent(svc)


def test_restore_brings_the_subtree_back_with_its_content(client, svc, tree):
    client.post(f"/items/{tree['acq']['id']}/delete")
    resp = client.post(f"/items/{tree['acq']['id']}/restore")

    assert resp.status_code == 302
    assert svc.get_item(tree["orders"]["id"])["status"] == "active"
    orders = svc.cfg.workspace / "Acquisitions/2024/orders.csv"
    assert orders.read_bytes() == b"id,title\n1,Book\n"
    assert_consistent(svc)


def test_the_delete_page_of_a_deleted_item_offers_a_restore(client, tree):
    client.post(f"/items/{tree['readme']['id']}/delete")
    html = body(client.get(f"/items/{tree['readme']['id']}/delete"))
    assert f"/items/{tree['readme']['id']}/restore" in html


def test_restore_refused_while_the_parent_is_deleted(client, svc, tree):
    client.post(f"/items/{tree['acq']['id']}/delete")
    resp = client.post(f"/items/{tree['orders']['id']}/restore")

    assert resp.status_code == 409
    assert "Restore" in body(resp)
    assert svc.get_item(tree["orders"]["id"])["status"] == "deleted"
    assert_consistent(svc)


# -------------------------------------------------------------- upload ------
def test_upload_one_file(client, svc, tree):
    resp = upload(client, tree["manuals"]["id"], (b"MARC21 crib sheet\n", "marc.txt"))

    assert resp.status_code == 302
    item = svc.find_by_path("Cataloging Manuals/marc.txt")
    assert item is not None
    assert svc.abs_path(item["id"]).read_bytes() == b"MARC21 crib sheet\n"
    assert svc.get_history(item["id"])[0]["author"] == "admin"
    assert_consistent(svc)


def test_upload_several_files_at_once(client, svc, tree):
    resp = upload(client, tree["year"]["id"],
                  (b"one\n", "a.txt"), (b"two\n", "b.txt"), (b"three\n", "c.txt"))

    assert resp.status_code == 302
    for name, content in (("a.txt", b"one\n"), ("b.txt", b"two\n"), ("c.txt", b"three\n")):
        item = svc.find_by_path(f"Acquisitions/2024/{name}")
        assert item is not None and svc.abs_path(item["id"]).read_bytes() == content
    assert_consistent(svc)


def test_upload_preserves_a_unicode_filename_exactly(client, svc, tree):
    """An Arabic catalogue name must survive byte for byte, not be transliterated."""
    resp = upload(client, tree["year"]["id"], ("مرحبا".encode("utf-8"), ARABIC_NAME))

    assert resp.status_code == 302
    item = svc.find_by_path(f"Acquisitions/2024/{ARABIC_NAME}")
    assert item is not None
    assert item["name"] == ARABIC_NAME
    assert svc.abs_path(item["id"]).read_bytes().decode("utf-8") == "مرحبا"
    assert_consistent(svc)


def test_upload_of_a_duplicate_name_is_refused_with_a_clear_message(client, svc, tree):
    resp = upload(client, tree["manuals"]["id"], (b"something else\n", "rda.txt"))

    assert resp.status_code == 409
    assert "already exists here" in body(resp)
    assert svc.abs_path(tree["rda"]["id"]).read_bytes() == b"RDA guidance\n"
    assert_consistent(svc)


def test_upload_of_a_reserved_name_is_refused_not_rewritten(client, svc, tree):
    """validate_name is the gate; secure_filename only ever suggests."""
    resp = upload(client, tree["manuals"]["id"], (b"x", "CON.txt"))

    assert resp.status_code == 400
    assert "reserved Windows device name" in body(resp)
    assert svc.find_by_path("Cataloging Manuals/CON.txt") is None
    assert svc.list_children(tree["manuals"]["id"]) == [svc.get_item(tree["rda"]["id"])]


def test_upload_of_a_zero_byte_file(client, svc, tree):
    resp = upload(client, tree["manuals"]["id"], (b"", "empty.txt"))

    assert resp.status_code == 302
    item = svc.find_by_path("Cataloging Manuals/empty.txt")
    assert item is not None
    assert svc.abs_path(item["id"]).read_bytes() == b""
    assert svc.get_history(item["id"])[0]["size"] == 0
    assert_consistent(svc)


def test_upload_with_no_file_re_renders(client, tree):
    resp = client.post(f"/upload/{tree['manuals']['id']}", data={},
                       content_type="multipart/form-data")
    assert resp.status_code == 400
    assert "Choose at least one file." in body(resp)


def test_one_bad_name_does_not_lose_the_good_files(client, svc, tree):
    resp = upload(client, tree["manuals"]["id"], (b"good\n", "good.txt"), (b"bad\n", "rda.txt"))

    assert resp.status_code == 409
    assert svc.find_by_path("Cataloging Manuals/good.txt") is not None
    assert "already exists here" in body(resp)
    assert_consistent(svc)


# ---------------------------------------------------------- new folder ------
def test_new_folder_from_the_browse_page(client, svc, tree):
    resp = client.post(f"/folders/{tree['root']['id']}/new", data={"name": "Serials"})

    assert resp.status_code == 302
    folder = svc.find_by_path("Serials")
    assert folder is not None and folder["is_dir"]
    assert (svc.cfg.workspace / "Serials").is_dir()
    assert resp.headers["Location"].endswith(f"/browse/{folder['id']}")
    assert_consistent(svc)


def test_new_folder_with_a_duplicate_name_is_refused(client, svc, tree):
    resp = client.post(f"/folders/{tree['root']['id']}/new", data={"name": "Acquisitions"})

    assert resp.status_code == 409
    assert "already exists here" in body(resp)
    assert len(svc.list_children(tree["root"]["id"])) == 3
    assert_consistent(svc)


def test_new_folder_keeps_a_unicode_name(client, svc, tree):
    client.post(f"/folders/{tree['root']['id']}/new", data={"name": "مخطوطات"})
    assert svc.find_by_path("مخطوطات") is not None
    assert (svc.cfg.workspace / "مخطوطات").is_dir()
    assert_consistent(svc)


# ------------------------------------------------------------- replace ------
def test_replace_creates_a_new_version_and_keeps_the_old_one(client, svc, tree):
    rda = tree["rda"]["id"]
    resp = client.post(f"/items/{rda}/replace",
                       data={"file": (BytesIO(b"RDA guidance, 2nd ed\n"), "rda.txt")},
                       content_type="multipart/form-data")

    assert resp.status_code == 302
    assert svc.abs_path(rda).read_bytes() == b"RDA guidance, 2nd ed\n"
    history = svc.get_history(rda)
    assert len(history) == 2
    assert history[0]["author"] == "admin"
    assert svc.version_bytes(history[-1]["id"]) == b"RDA guidance\n"
    assert_consistent(svc)


def test_replace_with_no_file_changes_nothing(client, svc, tree):
    rda = tree["rda"]["id"]
    resp = client.post(f"/items/{rda}/replace", data={}, content_type="multipart/form-data")

    assert resp.status_code == 302
    assert len(svc.get_history(rda)) == 1
    assert svc.abs_path(rda).read_bytes() == b"RDA guidance\n"


# ---------------------------------------------------------------- auth ------
def write_urls(tree) -> list[str]:
    return [
        f"/items/{tree['rda']['id']}/rename",
        f"/items/{tree['rda']['id']}/move",
        f"/items/{tree['rda']['id']}/delete",
        f"/items/{tree['rda']['id']}/restore",
        f"/items/{tree['rda']['id']}/replace",
        f"/upload/{tree['manuals']['id']}",
        f"/folders/{tree['manuals']['id']}/new",
    ]


def test_every_write_route_requires_login(app, tree):
    anonymous = app.test_client()
    for url in write_urls(tree):
        resp = anonymous.post(url, data={})
        assert resp.status_code in (302, 403), url


def test_the_mutating_routes_are_post_only(client, tree):
    for url in (f"/items/{tree['rda']['id']}/restore",
                f"/items/{tree['rda']['id']}/replace",
                f"/folders/{tree['manuals']['id']}/new"):
        assert client.get(url).status_code == 405, url


def test_the_form_pages_are_gets_that_change_nothing(client, svc, tree):
    before = svc.get_item(tree["rda"]["id"])
    for url in (f"/items/{tree['rda']['id']}/rename",
                f"/items/{tree['rda']['id']}/move",
                f"/items/{tree['rda']['id']}/delete",
                f"/upload/{tree['manuals']['id']}"):
        assert client.get(url).status_code == 200, url
    assert svc.get_item(tree["rda"]["id"]) == before
    assert_consistent(svc)


def test_the_browse_row_actions_are_now_live_links(client, tree):
    """The contract with browse.ROW_ACTIONS: these endpoint names at these URLs."""
    html = body(client.get("/browse/"))
    readme = tree["readme"]["id"]
    for suffix in ("rename", "move", "delete"):
        assert f'href="/items/{readme}/{suffix}"' in html
    assert f'href="/history/{readme}"' in html


def test_the_request_body_is_capped(app):
    from ba.web.routes.upload import MAX_UPLOAD_BYTES

    assert app.config["MAX_CONTENT_LENGTH"] == MAX_UPLOAD_BYTES


def test_unknown_items_are_404(client, tree):
    assert client.get("/items/9999/rename").status_code == 404
    assert client.post("/items/9999/delete").status_code == 404
    assert client.post("/upload/9999", data={}, content_type="multipart/form-data").status_code == 404


# ------------------------------------------------------------ P1 exit -------
def test_p1_exit_restructure_and_restore_through_the_web_ui(client, svc, tree):
    """SPEC line 218: restructure a tree, restore an old version, over HTTP only.

    `assert_consistent` runs after every step, so a divergence between the
    database and the disk is caught at the operation that caused it.
    """
    assert_consistent(svc)

    ok = client.post(f"/folders/{tree['root']['id']}/new", data={"name": "Archive"})
    assert ok.status_code == 302
    archive = svc.find_by_path("Archive")
    assert_consistent(svc)

    assert upload(client, tree["year"]["id"],
                  (b"policy v1\n", "policy.txt"),
                  ("مرحبا".encode("utf-8"), ARABIC_NAME)).status_code == 302
    policy = svc.find_by_path("Acquisitions/2024/policy.txt")["id"]
    assert_consistent(svc)

    assert client.post(f"/items/{policy}/replace",
                       data={"file": (BytesIO(b"policy v2\n"), "policy.txt")},
                       content_type="multipart/form-data").status_code == 302
    assert_consistent(svc)

    assert client.post(f"/items/{tree['year']['id']}/rename",
                       data={"name": "2024 closed"}).status_code == 302
    assert_consistent(svc)

    assert client.post(f"/items/{tree['year']['id']}/move",
                       data={"parent_id": archive["id"]}).status_code == 302
    assert_consistent(svc)
    assert svc.get_item(policy)["path"] == "Archive/2024 closed/policy.txt"
    assert svc.find_by_path(f"Archive/2024 closed/{ARABIC_NAME}") is not None

    assert client.post(f"/items/{tree['readme']['id']}/delete").status_code == 302
    assert_consistent(svc)
    assert client.post(f"/items/{tree['readme']['id']}/restore").status_code == 302
    assert_consistent(svc)

    oldest = svc.get_history(policy)[-1]
    assert client.post(f"/history/version/{oldest['id']}/restore",
                       data={"item_id": policy}).status_code == 302
    assert_consistent(svc)

    # Identity survived every step, and the restore is an addition, not a rewind.
    assert svc.abs_path(policy).read_bytes() == b"policy v1\n"
    assert [v["origin"] for v in svc.get_history(policy)] == [
        "restore", "workspace_edit", "workspace_edit"
    ]
    assert svc.get_item(tree["readme"]["id"])["status"] == "active"
