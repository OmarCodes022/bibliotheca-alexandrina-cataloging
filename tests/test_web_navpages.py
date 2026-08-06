"""The nav page UI: list, editor, picker, preview, rendered page.

The service layer already proves tokens resolve and escaping holds; what is
tested here is the surface around it. Two things matter most: a page authored
in the browser reaches `set_nav_page` intact, and nothing the renderer emits
gets un-escaped on its way through a template.
"""

from __future__ import annotations

import pytest

from ba.web import auth, create_app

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
def tree(svc):
    root = svc.root()
    docs = svc.create_folder(root["id"], "docs")
    manuals = svc.create_folder(docs["id"], "manuals")
    return {
        "root": root,
        "docs": docs,
        "manuals": manuals,
        "rda": svc.create_file(manuals["id"], "rda.txt", b"RDA guidance\n"),
    }


@pytest.fixture
def client(app):
    c = app.test_client()
    c.post("/login", data={"password": PASSWORD})
    return c


def body(response) -> str:
    return response.get_data(as_text=True)


def make(client, slug="acq", title="Acquisitions", text="# Hello\n", publish_to=""):
    return client.post("/pages/new", data={
        "slug": slug, "title": title, "body": text, "publish_to": publish_to,
    })


# ----------------------------------------------------------------- list -----
def test_list_shows_pages_and_where_they_publish(client, svc, tree):
    svc.set_nav_page("acq", "Acquisitions", "x")
    svc.set_nav_page("man", "Manuals", "x", publish_to=tree["manuals"]["id"])
    html = body(client.get("/pages/"))
    assert "Acquisitions" in html and "acq" in html
    assert "portal only" in html
    assert "docs/manuals" in html


def test_list_is_empty_at_first(client):
    assert "No nav pages yet." in body(client.get("/pages/"))


# --------------------------------------------------------------- create -----
def test_create_through_the_form(client, svc):
    resp = make(client, text="# Hello\n")
    assert resp.status_code == 302
    assert resp.headers["Location"].endswith("/pages/acq")
    assert svc.get_nav_page("acq")["title"] == "Acquisitions"
    assert svc.get_nav_page("acq")["body"] == "# Hello\n"


def test_duplicate_slug_is_an_inline_error(client, svc):
    make(client)
    resp = make(client, title="Second try", text="other")
    assert resp.status_code == 409
    html = body(resp)
    assert "already uses the slug" in html
    assert 'name="title" value="Second try"' in html, "the typing must survive the refusal"
    assert svc.get_nav_page("acq")["title"] == "Acquisitions", "no silent overwrite"


def test_invalid_slug_is_an_inline_error(client, svc):
    resp = make(client, slug="Not A Slug")
    assert resp.status_code == 400
    assert "Slug must be lowercase" in body(resp)
    assert svc.list_nav_pages() == []


def test_missing_title_is_an_inline_error(client, svc):
    resp = make(client, title="   ")
    assert resp.status_code == 400
    assert "needs a title" in body(resp)


# ----------------------------------------------------------------- edit -----
def test_editor_prefills_and_saves(client, svc, tree):
    svc.set_nav_page("acq", "Acquisitions", "old body")
    html = body(client.get("/pages/acq/edit"))
    assert "old body" in html
    assert 'value="Acquisitions"' in html
    assert "readonly" in html, "the slug is fixed once the page exists"

    resp = client.post("/pages/acq/edit", data={
        "title": "Acquisitions 2024", "body": "new body", "publish_to": "",
    })
    assert resp.status_code == 302
    page = svc.get_nav_page("acq")
    assert page["title"] == "Acquisitions 2024" and page["body"] == "new body"


def test_editing_a_missing_page_is_404(client):
    assert client.get("/pages/nope/edit").status_code == 404


def test_edit_refusal_re_renders_the_form(client, svc):
    svc.set_nav_page("acq", "Acquisitions", "body")
    resp = client.post("/pages/acq/edit", data={"title": "", "body": "kept"})
    assert resp.status_code == 400
    assert "kept" in body(resp)
    assert svc.get_nav_page("acq")["title"] == "Acquisitions"


def test_publish_to_round_trips_through_the_form(client, svc, tree):
    folder = tree["manuals"]["id"]
    make(client, publish_to=str(folder))
    assert svc.get_nav_page("acq")["publish_to"] == folder

    html = body(client.get("/pages/acq/edit"))
    assert f'value="{folder}" selected' in html

    client.post("/pages/acq/edit", data={"title": "Acquisitions", "body": "b", "publish_to": ""})
    assert svc.get_nav_page("acq")["publish_to"] is None


# --------------------------------------------------------------- delete -----
def test_delete_through_the_form(client, svc):
    make(client)
    resp = client.post("/pages/acq/delete")
    assert resp.status_code == 302
    assert svc.list_nav_pages() == []


def test_deleting_a_missing_page_flashes_rather_than_500s(client):
    resp = client.post("/pages/nope/delete", follow_redirects=True)
    assert resp.status_code == 200
    assert "No nav page" in body(resp)


# --------------------------------------------------------------- render -----
def test_rendered_page_links_by_id(client, svc, tree):
    rda = tree["rda"]["id"]
    svc.set_nav_page("acq", "Acquisitions", f"Start at [[{rda}]].")
    html = body(client.get("/pages/acq"))
    assert f'<a href="/id/{rda}">rda.txt</a>' in html
    assert "<h1>Acquisitions</h1>" in html


def test_id_link_from_a_page_actually_resolves(client, svc, tree):
    rda = tree["rda"]["id"]
    svc.set_nav_page("acq", "Acquisitions", f"[[{rda}]]")
    assert client.get(f"/id/{rda}").data == b"RDA guidance\n"


def test_a_token_for_a_deleted_or_unknown_item_renders_broken(client, svc, tree):
    rda = tree["rda"]["id"]
    svc.set_nav_page("acq", "Acquisitions", f"[[{rda}]] and [[999999]]")
    svc.soft_delete(rda)
    resp = client.get("/pages/acq")
    assert resp.status_code == 200, "a dead token must not take the page down"
    html = body(resp)
    assert f"[missing item {rda}]" in html and "[missing item 999999]" in html
    assert f'href="/id/{rda}"' not in html


def test_a_hostile_item_name_renders_escaped(client, svc, tree):
    """`validate_name` blocks '<' at our door; a share-side name is not ours."""
    svc.ctx.conn.execute(
        "UPDATE items SET name = ? WHERE id = ?",
        ("<script>alert(1)</script>.txt", tree["rda"]["id"]),
    )
    svc.set_nav_page("acq", "Acquisitions", f"[[{tree['rda']['id']}]]")
    html = body(client.get("/pages/acq"))
    assert "<script>alert(1)</script>" not in html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;.txt" in html


def test_viewing_a_missing_page_is_404(client):
    assert client.get("/pages/nope").status_code == 404


# -------------------------------------------------------------- picker ------
def test_picker_returns_matching_items(client, tree):
    data = client.get("/pages/api/pick?q=rda").get_json()
    assert [i["id"] for i in data["items"]] == [tree["rda"]["id"]]
    row = data["items"][0]
    assert row["name"] == "rda.txt"
    assert row["path"] == "docs/manuals/rda.txt"
    assert row["token"] == f"[[{tree['rda']['id']}]]"


def test_picker_hides_deleted_items_unless_asked(client, svc, tree):
    svc.soft_delete(tree["rda"]["id"])
    assert client.get("/pages/api/pick?q=rda").get_json()["items"] == []
    assert client.get("/pages/api/pick?q=rda&deleted=1").get_json()["items"]


def test_picker_ignores_an_empty_query(client, tree):
    assert client.get("/pages/api/pick?q=").get_json()["items"] == []


def test_editor_explains_typing_a_token_by_hand(client):
    html = body(client.get("/pages/new"))
    assert "[[17]]" in html
    assert "needs JavaScript" in html
    assert "/pages/api/pick" in html


# ------------------------------------------------------------- preview ------
def test_preview_renders_without_saving(client, svc, tree):
    svc.set_nav_page("acq", "Acquisitions", "stored body")
    resp = client.post("/pages/acq/preview", data={"body": f"draft [[{tree['rda']['id']}]]"})
    assert resp.status_code == 200
    assert f'href="/id/{tree["rda"]["id"]}"' in body(resp)
    assert svc.get_nav_page("acq")["body"] == "stored body"


def test_preview_falls_back_to_the_stored_body(client, svc):
    svc.set_nav_page("acq", "Acquisitions", "# Stored\n")
    assert "<h1>Stored</h1>" in body(client.get("/pages/acq/preview"))


def test_preview_works_for_a_page_that_does_not_exist_yet(client, tree):
    resp = client.post("/pages/new/preview", data={"body": "# Draft\n"})
    assert resp.status_code == 200
    assert "<h1>Draft</h1>" in body(resp)


# ----------------------------------------------------------------- auth -----
@pytest.mark.parametrize("path", ["/pages/new", "/pages/acq/edit", "/pages/acq/delete",
                                  "/pages/acq/preview"])
def test_writes_require_login(app, svc, path):
    svc.set_nav_page("acq", "Acquisitions", "x")
    resp = app.test_client().post(path, data={"title": "T", "slug": "s", "body": "b"})
    assert resp.status_code == 302
    assert "/login" in resp.headers["Location"]
    assert svc.get_nav_page("acq")["body"] == "x"


@pytest.mark.parametrize("path", ["/pages/new", "/pages/acq/edit", "/pages/api/pick?q=rda"])
def test_editor_surfaces_require_login(app, svc, path):
    svc.set_nav_page("acq", "Acquisitions", "x")
    resp = app.test_client().get(path)
    assert resp.status_code == 302
    assert "/login" in resp.headers["Location"]


def test_reading_a_page_follows_the_read_gate(app, svc):
    svc.set_nav_page("acq", "Acquisitions", "x")
    assert app.test_client().get("/pages/acq").status_code == 302
    app.extensions["ba_service"].cfg.public_read = True
    assert app.test_client().get("/pages/acq").status_code == 200
