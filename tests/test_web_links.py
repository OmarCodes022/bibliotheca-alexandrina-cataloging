"""The link UI: what links here, the in-document editor, and retargeting.

Documents are real docx and xlsx files built in the test, because the claim
being made is about bytes on disk: a retarget through the browser has to leave
`ba-item:<n>` inside the file, not just a row in the table.
"""

from __future__ import annotations

import pytest

from ba.service.docs.docx_links import DocxAdapter
from ba.service.docs.xlsx_links import XlsxAdapter
from ba.service.links import id_url
from ba.web import auth, create_app
from tests.test_doc_links import make_docx, make_xlsx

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
    """/docs with a docx and an xlsx pointing at /docs/manuals/rda.txt."""
    root = svc.root()["id"]
    docs = svc.create_folder(root, "docs")["id"]
    manuals = svc.create_folder(docs, "manuals")["id"]
    archive = svc.create_folder(root, "archive")["id"]
    rda = svc.create_file(manuals, "rda.txt", b"RDA guidance\n")["id"]
    doc = svc.create_file(docs, "manual.docx", make_docx([
        ("The register", id_url(rda)),
        ("BA website", "https://www.bibalex.org/"),
    ]))["id"]
    sheet = svc.create_file(docs, "orders.xlsx", make_xlsx([("Register", id_url(rda))]))["id"]
    notes = svc.create_file(docs, "notes.txt", b"plain\n")["id"]
    return dict(root=root, docs=docs, manuals=manuals, archive=archive,
                rda=rda, doc=doc, sheet=sheet, notes=notes)


@pytest.fixture
def client(app):
    c = app.test_client()
    c.post("/login", data={"password": PASSWORD})
    return c


def body(response) -> str:
    return response.get_data(as_text=True)


def ws_bytes(svc, item_id) -> bytes:
    return svc.abs_path(item_id).read_bytes()


def first_link(svc, item_id) -> dict:
    return svc.document_links(item_id)[0]


# ------------------------------------------------------ the row action ------
def test_browse_row_action_points_at_this_blueprint(client, tree):
    """browse.ROW_ACTIONS names `links.to`; the url must be the one it expects."""
    assert f"/links/to/{tree['docs']}" in body(client.get("/browse/"))


# ------------------------------------------------------------- inbound ------
def test_links_to_lists_a_page_and_a_document(client, svc, tree):
    svc.document_links(tree["doc"])
    svc.set_nav_page("acq", "Acquisitions", f"[[{tree['rda']}|The register]]")

    html = body(client.get(f"/links/to/{tree['rda']}"))
    assert "docs/manual.docx" in html
    assert "Acquisitions" in html
    assert "nav page" in html and "document" in html
    assert "The register" in html
    assert f"/links/edit/{tree['doc']}" in html, "a document source links to its editor"
    assert "/pages/acq" in html, "a page source links to the page"


def test_links_to_shows_the_move_warning(client, svc, tree):
    """Both documents are already indexed, because uploading a file indexes it."""
    html = body(client.get(f"/links/to/{tree['rda']}"))
    assert "2 documents link to this item; publish will rewrite them." in html


def test_links_to_is_empty_when_nothing_points_here(client, tree):
    html = body(client.get(f"/links/to/{tree['notes']}"))
    assert "Nothing links to this item." in html
    assert "link to this item; publish" not in html


def test_links_to_unknown_item_is_404(client, tree):
    assert client.get("/links/to/999999").status_code == 404


# ------------------------------------------------- in-document editor -------
def test_editor_lists_the_real_hyperlinks_of_a_docx(client, tree):
    html = body(client.get(f"/links/edit/{tree['doc']}"))
    assert "The register" in html and "BA website" in html
    assert "docs/manuals/rda.txt" in html, "an id target resolves to the item"
    assert "https://www.bibalex.org/" in html
    assert "rId" in html, "the location hint says where in the file it is"


def test_editor_lists_the_hyperlinks_of_an_xlsx(client, tree):
    html = body(client.get(f"/links/edit/{tree['sheet']}"))
    assert "Register" in html
    assert "Sheet1!B2" in html


def test_editor_indexes_what_it_lists(client, svc, tree):
    """The graph agrees with the file, and re-opening the editor does not double it."""
    before = sorted(r["source_item"] for r in svc.links_to(tree["rda"]))
    assert tree["doc"] in before, "uploading the document already indexed it"
    client.get(f"/links/edit/{tree['doc']}")
    after = sorted(r["source_item"] for r in svc.links_to(tree["rda"]))
    assert after == before, "re-scanning replaces the rows rather than duplicating them"


def test_unsupported_file_type_explains_itself(client, tree):
    resp = client.get(f"/links/edit/{tree['notes']}")
    assert resp.status_code == 200, "an unsupported type is an answer, not an error"
    html = body(resp)
    assert "No link editing for this file" in html
    assert ".docx" in html and ".xlsx" in html and ".pdf" in html


def test_a_folder_has_no_links_to_edit(client, tree):
    resp = client.get(f"/links/edit/{tree['docs']}")
    assert resp.status_code == 200
    assert "Folders do not contain links." in body(resp)


# ------------------------------------------------------------ retarget ------
def test_retarget_to_an_item_updates_the_table_and_the_bytes(client, svc, tree):
    other = svc.create_file(tree["archive"], "orders.csv", b"id\n")["id"]
    link_id = first_link(svc, tree["doc"])["id"]

    resp = client.post(f"/links/{link_id}/retarget",
                       data={"target": str(other), "item_id": tree["doc"], "back": "edit"})
    assert resp.status_code == 302
    assert resp.headers["Location"].endswith(f"/links/edit/{tree['doc']}")

    assert [r["source_item"] for r in svc.links_to(other)] == [tree["doc"]]
    assert [r["source_item"] for r in svc.links_to(tree["rda"])] == [tree["sheet"]]
    urls = [link.url for link in DocxAdapter().read_links(ws_bytes(svc, tree["doc"]))]
    assert urls == [id_url(other), "https://www.bibalex.org/"]


def test_retarget_to_an_external_url(client, svc, tree):
    link_id = first_link(svc, tree["sheet"])["id"]
    resp = client.post(f"/links/{link_id}/retarget",
                       data={"external_url": "https://www.bibalex.org/",
                             "item_id": tree["sheet"], "back": "edit"})
    assert resp.status_code == 302
    assert [link.url for link in XlsxAdapter().read_links(ws_bytes(svc, tree["sheet"]))] == [
        "https://www.bibalex.org/"
    ]
    assert [r["source_item"] for r in svc.links_to(tree["rda"])] == [tree["doc"]], \
        "the sheet no longer points at rda, the docx still does"


def test_retarget_with_neither_target_is_an_inline_error(client, svc, tree):
    link_id = first_link(svc, tree["doc"])["id"]
    resp = client.post(f"/links/{link_id}/retarget",
                       data={"item_id": tree["doc"], "back": "edit"})
    assert resp.status_code == 400
    assert "Choose an item or type an external url." in body(resp)
    assert [link.url for link in DocxAdapter().read_links(ws_bytes(svc, tree["doc"]))][0] == \
        id_url(tree["rda"]), "a refused retarget leaves the document alone"


def test_retarget_to_an_unknown_item_is_an_inline_error(client, svc, tree):
    link_id = first_link(svc, tree["doc"])["id"]
    resp = client.post(f"/links/{link_id}/retarget",
                       data={"target": "999999", "item_id": tree["doc"], "back": "edit"})
    assert resp.status_code == 400
    assert "The register" in body(resp), "the editor comes back with the message on it"


def test_retarget_of_a_nav_page_link_is_refused_with_guidance(client, svc, tree):
    """SPEC: a page's links are owned by its body, so the service says no."""
    svc.set_nav_page("acq", "Acquisitions", f"[[{tree['rda']}]]")
    page_link = next(r for r in svc.links_to(tree["rda"]) if r["source_page"] is not None)
    link_id = page_link["id"]

    resp = client.post(f"/links/{link_id}/retarget",
                       data={"target": str(tree["docs"]), "item_id": tree["rda"], "back": "to"})
    assert resp.status_code == 400
    html = body(resp)
    assert "edited in the page body" in html
    assert "/pages/acq/edit" in html, "the guidance has to say where to go instead"
    assert svc.get_link(link_id)["target_item"] == tree["rda"], "nothing changed"


# ---------------------------------------------------------------- auth ------
def test_retarget_requires_login(app, svc, tree):
    link_id = first_link(svc, tree["doc"])["id"]
    resp = app.test_client().post(f"/links/{link_id}/retarget",
                                  data={"target": str(tree["docs"]), "item_id": tree["doc"]})
    assert resp.status_code == 302
    assert "/login" in resp.headers["Location"]
    assert [link.url for link in DocxAdapter().read_links(ws_bytes(svc, tree["doc"]))][0] == \
        id_url(tree["rda"])


def test_the_document_editor_requires_login(app, tree):
    resp = app.test_client().get(f"/links/edit/{tree['doc']}")
    assert resp.status_code == 302
    assert "/login" in resp.headers["Location"]


def test_inbound_links_follow_the_read_gate(app, svc, tree):
    assert app.test_client().get(f"/links/to/{tree['rda']}").status_code == 302
    svc.cfg.public_read = True
    resp = app.test_client().get(f"/links/to/{tree['rda']}")
    assert resp.status_code == 200
    assert "Retarget" not in body(resp), "a reader gets no write controls"
