"""The link graph and publish-time rewriting.

Everything here is one claim restated: a link is a promise about an item, not
about a path. Moves and renames must cost nothing, and the only place a path
appears is in the bytes publish hands to the share.
"""

from __future__ import annotations

import sqlite3

import pytest

from ba.errors import Invalid, NotFound
from ba.service import links
from ba.service.docs import adapter_for
from ba.service.docs.docx_links import DocxAdapter
from ba.service.docs.xlsx_links import XlsxAdapter
from tests.test_doc_links import make_docx, make_pdf, make_xlsx


@pytest.fixture
def tree(svc):
    """/docs/manuals + /archive, with a target file to link at."""
    root = svc.root()["id"]
    docs = svc.create_folder(root, "docs")["id"]
    manuals = svc.create_folder(docs, "manuals")["id"]
    archive = svc.create_folder(root, "archive")["id"]
    rda = svc.create_file(manuals, "rda.txt", b"RDA guidance\n")["id"]
    return dict(root=root, docs=docs, manuals=manuals, archive=archive, rda=rda)


def add_docx(svc, parent, name, link_specs):
    return svc.create_file(parent, name, make_docx(link_specs))["id"]


def ws_bytes(svc, item_id):
    return svc.abs_path(item_id).read_bytes()


def path_of(svc):
    """What publish will pass: item id to share-relative path."""
    return lambda item_id: svc.get_item(item_id)["path"]


# ------------------------------------------------------------- id urls ------
def test_id_url_round_trip():
    assert links.id_url(17) == "ba-item:17"
    assert links.parse_id_url("ba-item:17") == 17
    assert links.parse_id_url(" BA-ITEM:17 ") == 17


def test_parse_id_url_rejects_everything_else():
    for url in ("https://example.org/", "ba-item:", "ba-item:abc", "../a/b.txt", "", None):
        assert links.parse_id_url(url) is None


# ------------------------------------------------------- record / delete ----
def test_record_link_requires_exactly_one_source(svc, tree):
    with pytest.raises(Invalid):
        links.record_link(svc.ctx, target_item=tree["rda"])
    page = svc.set_nav_page("acq", "Acquisitions", "x")
    with pytest.raises(Invalid):
        links.record_link(svc.ctx, source_item=tree["rda"], source_page=page["id"],
                          target_item=tree["rda"])


def test_record_link_refuses_two_targets(svc, tree):
    with pytest.raises(Invalid):
        links.record_link(svc.ctx, source_item=tree["rda"], target_item=tree["rda"],
                          external_url="https://example.org/")


def test_schema_enforces_one_source_too(svc, tree):
    """Belt and braces: the CHECK constraint backs up the service check."""
    with pytest.raises(sqlite3.IntegrityError):
        svc.ctx.conn.execute(
            "INSERT INTO links(source_item, source_page, updated_at) VALUES(NULL, NULL, 'now')"
        )


def test_delete_links_for_requires_exactly_one_source(svc, tree):
    with pytest.raises(Invalid):
        links.delete_links_for(svc.ctx)


# -------------------------------------------------------------- scanning ----
def test_scan_document_indexes_id_and_external_links(svc, tree):
    doc = add_docx(svc, tree["docs"], "manual.docx", [
        ("The register", links.id_url(tree["rda"])),
        ("BA website", "https://www.bibalex.org/"),
    ])
    rows = svc.document_links(doc)
    assert [r["target_item"] for r in rows] == [tree["rda"], None]
    assert [r["external_url"] for r in rows] == [None, "https://www.bibalex.org/"]
    assert [r["anchor_text"] for r in rows] == ["The register", "BA website"]
    assert all(r["location_hint"] for r in rows)
    assert all(r["source_item"] == doc for r in rows)


def test_scan_document_is_idempotent_and_drops_removed_links(svc, tree):
    doc = add_docx(svc, tree["docs"], "manual.docx", [("A", links.id_url(tree["rda"]))])
    svc.document_links(doc)
    svc.document_links(doc)
    assert len(links.links_from(svc.ctx, doc)) == 1

    svc.replace_content(doc, make_docx([]))
    assert svc.document_links(doc) == []


def test_scan_document_handles_xlsx(svc, tree):
    item = svc.create_file(tree["docs"], "orders.xlsx",
                           make_xlsx([("Register", links.id_url(tree["rda"]))]))["id"]
    rows = svc.document_links(item)
    assert rows[0]["target_item"] == tree["rda"]
    assert rows[0]["location_hint"] == "Sheet1!B2"


def test_scan_document_handles_pdf(svc, tree):
    item = svc.create_file(tree["docs"], "scan.pdf",
                           make_pdf([("Register", links.id_url(tree["rda"]))]))["id"]
    rows = svc.document_links(item)
    assert rows[0]["target_item"] == tree["rda"]
    assert rows[0]["location_hint"].startswith("page 1 rect ")


def test_scan_document_keeps_a_dangling_id_as_an_external_url(svc, tree):
    doc = add_docx(svc, tree["docs"], "manual.docx", [("Gone", "ba-item:999999")])
    row = svc.document_links(doc)[0]
    assert row["target_item"] is None and row["external_url"] == "ba-item:999999"


def test_scan_document_without_an_adapter_raises(svc, tree):
    item = svc.create_file(tree["docs"], "notes.txt", b"plain\n")["id"]
    with pytest.raises(Invalid) as exc:
        svc.document_links(item)
    assert ".docx" in str(exc.value), "the message should name what is supported"


def test_scan_document_on_a_folder_raises(svc, tree):
    with pytest.raises(Invalid):
        svc.document_links(tree["docs"])


# ------------------------------------------------------- inbound queries ----
def test_links_to_labels_its_sources(svc, tree):
    doc = add_docx(svc, tree["docs"], "manual.docx", [("A", links.id_url(tree["rda"]))])
    svc.document_links(doc)
    svc.set_nav_page("acq", "Acquisitions", f"[[{tree['rda']}]]")

    rows = svc.links_to(tree["rda"])
    assert [r["source_kind"] for r in rows] == ["item", "page"]
    assert [r["source_label"] for r in rows] == ["docs/manual.docx", "Acquisitions"]
    assert all(r["target_label"] == "docs/manuals/rda.txt" for r in rows)


def test_links_to_follows_a_move_and_a_rename(svc, tree):
    doc = add_docx(svc, tree["docs"], "manual.docx", [("A", links.id_url(tree["rda"]))])
    svc.document_links(doc)
    svc.move_item(tree["rda"], tree["archive"])
    svc.rename_item(tree["rda"], "rda-2024.txt")

    rows = svc.links_to(tree["rda"])
    assert len(rows) == 1, "identity is the key, so a move changes nothing"
    assert rows[0]["target_label"] == "archive/rda-2024.txt"


def test_move_warning_counts(svc, tree):
    assert links.move_warning(svc.ctx, tree["rda"]) is None

    for i in range(3):
        doc = add_docx(svc, tree["docs"], f"manual{i}.docx", [("A", links.id_url(tree["rda"]))])
        svc.document_links(doc)
        if i == 0:
            assert links.move_warning(svc.ctx, tree["rda"]) == (
                "1 document links to this item; publish will rewrite them."
            )
    assert links.move_warning(svc.ctx, tree["rda"]) == (
        "3 documents link to this item; publish will rewrite them."
    )


def test_move_warning_survives_the_move_it_warned_about(svc, tree):
    doc = add_docx(svc, tree["docs"], "manual.docx", [("A", links.id_url(tree["rda"]))])
    svc.document_links(doc)
    svc.move_item(tree["rda"], tree["archive"])
    assert links.move_warning(svc.ctx, tree["rda"]).startswith("1 document links")


# ------------------------------------------------------------- retarget -----
def test_retarget_updates_the_table_and_the_document(svc, tree):
    other = svc.create_file(tree["archive"], "orders.csv", b"id\n")["id"]
    doc = add_docx(svc, tree["docs"], "manual.docx", [("The register", links.id_url(tree["rda"]))])
    link_id = svc.document_links(doc)[0]["id"]

    row = svc.retarget_link(link_id, other)
    assert row["target_item"] == other and row["external_url"] is None
    assert row["target_label"] == "archive/orders.csv"

    on_disk = DocxAdapter().read_links(ws_bytes(svc, doc))
    assert [link.url for link in on_disk] == [links.id_url(other)]
    assert [link.anchor_text for link in on_disk] == ["The register"], "anchor text is untouched"
    assert svc.get_history(doc)[0]["origin"] == "workspace_edit"


def test_retarget_to_an_external_url(svc, tree):
    doc = add_docx(svc, tree["docs"], "manual.docx", [("A", links.id_url(tree["rda"]))])
    link_id = svc.document_links(doc)[0]["id"]

    row = svc.retarget_link(link_id, None, external_url="https://www.bibalex.org/")
    assert row["target_item"] is None and row["external_url"] == "https://www.bibalex.org/"
    assert [link.url for link in DocxAdapter().read_links(ws_bytes(svc, doc))] == [
        "https://www.bibalex.org/"
    ]


def test_retarget_an_external_link_back_to_an_item(svc, tree):
    item = svc.create_file(tree["docs"], "orders.xlsx",
                           make_xlsx([("Ext", "https://www.bibalex.org/")]))["id"]
    link_id = svc.document_links(item)[0]["id"]
    svc.retarget_link(link_id, tree["rda"])
    assert [link.url for link in XlsxAdapter().read_links(ws_bytes(svc, item))] == [
        links.id_url(tree["rda"])
    ]


def test_retarget_can_relabel(svc, tree):
    doc = add_docx(svc, tree["docs"], "manual.docx", [("A", links.id_url(tree["rda"]))])
    link_id = svc.document_links(doc)[0]["id"]
    row = svc.retarget_link(link_id, tree["docs"], anchor_text="The docs folder")
    assert row["anchor_text"] == "The docs folder"


def test_retarget_needs_exactly_one_target(svc, tree):
    doc = add_docx(svc, tree["docs"], "manual.docx", [("A", links.id_url(tree["rda"]))])
    link_id = svc.document_links(doc)[0]["id"]
    with pytest.raises(Invalid):
        svc.retarget_link(link_id, None)
    with pytest.raises(Invalid):
        svc.retarget_link(link_id, tree["docs"], external_url="https://example.org/")


def test_retarget_to_an_unknown_item_raises(svc, tree):
    doc = add_docx(svc, tree["docs"], "manual.docx", [("A", links.id_url(tree["rda"]))])
    link_id = svc.document_links(doc)[0]["id"]
    with pytest.raises(NotFound):
        svc.retarget_link(link_id, 999999)
    assert [link.url for link in DocxAdapter().read_links(ws_bytes(svc, doc))] == [
        links.id_url(tree["rda"])
    ], "a refused retarget must leave the document alone"


def test_retarget_of_an_unknown_link_raises(svc, tree):
    with pytest.raises(NotFound):
        svc.retarget_link(999999, tree["rda"])


def test_retarget_refuses_nav_page_links(svc, tree):
    svc.set_nav_page("acq", "Acquisitions", f"[[{tree['rda']}]]")
    link_id = svc.links_to(tree["rda"])[0]["id"]
    with pytest.raises(Invalid):
        svc.retarget_link(link_id, tree["docs"])


# ------------------------------------------------- publish-time rewriting ---
def test_rewrite_for_publish_after_a_move(svc, tree):
    """The P4 exit test: a docx linking an item by id publishes with a path.

    `target` stands in for SPEC's item 17: the id is whatever the database
    issued, which is the entire point.
    """
    target = tree["rda"]
    doc = add_docx(svc, tree["manuals"], "manual.docx",
                   [("The register", links.id_url(target)),
                    ("BA website", "https://www.bibalex.org/")])

    moved_to = svc.create_folder(tree["archive"], "2024")["id"]
    svc.move_item(target, moved_to)

    out = links.rewrite_for_publish(svc.ctx, doc, path_of=path_of(svc),
                                    base_relpath="docs/manuals")
    found = DocxAdapter().read_links(out)
    assert [link.url for link in found] == ["../../archive/2024/rda.txt",
                                            "https://www.bibalex.org/"]
    assert [link.anchor_text for link in found] == ["The register", "BA website"]


def test_rewrite_for_publish_leaves_the_workspace_copy_alone(svc, tree):
    doc = add_docx(svc, tree["manuals"], "manual.docx", [("A", links.id_url(tree["rda"]))])
    before = ws_bytes(svc, doc)
    links.rewrite_for_publish(svc.ctx, doc, path_of=path_of(svc), base_relpath="docs/manuals")
    assert ws_bytes(svc, doc) == before
    assert [link.url for link in DocxAdapter().read_links(before)] == [links.id_url(tree["rda"])]


def test_rewrite_for_publish_from_the_share_root(svc, tree):
    doc = add_docx(svc, tree["root"], "index.docx", [("A", links.id_url(tree["rda"]))])
    out = links.rewrite_for_publish(svc.ctx, doc, path_of=path_of(svc), base_relpath="")
    assert [link.url for link in DocxAdapter().read_links(out)] == ["docs/manuals/rda.txt"]


def test_rewrite_for_publish_quotes_spaces_and_unicode(svc, tree):
    folder = svc.create_folder(tree["root"], "Cataloging Manuals")["id"]
    target = svc.create_file(folder, "قائمة الاقتناء.txt", b"x")["id"]
    doc = add_docx(svc, tree["docs"], "manual.docx", [("A", links.id_url(target))])
    out = links.rewrite_for_publish(svc.ctx, doc, path_of=path_of(svc), base_relpath="docs")
    url = DocxAdapter().read_links(out)[0].url
    assert url.startswith("../Cataloging%20Manuals/") and "%D9%82" in url


def test_rewrite_for_publish_returns_none_when_there_is_nothing_to_do(svc, tree):
    external = add_docx(svc, tree["docs"], "external.docx", [("A", "https://www.bibalex.org/")])
    plain = svc.create_file(tree["docs"], "notes.txt", b"plain\n")["id"]
    for item in (external, plain, tree["docs"]):
        assert links.rewrite_for_publish(svc.ctx, item, path_of=path_of(svc),
                                         base_relpath="docs") is None


def test_rewrite_for_publish_covers_every_supported_format(svc, tree):
    builders = {"manual.docx": make_docx, "orders.xlsx": make_xlsx, "scan.pdf": make_pdf}
    for name, build in builders.items():
        item = svc.create_file(tree["docs"], name,
                               build([("Register", links.id_url(tree["rda"]))]))["id"]
        out = links.rewrite_for_publish(svc.ctx, item, path_of=path_of(svc), base_relpath="docs")
        assert [link.url for link in adapter_for(name).read_links(out)] == ["manuals/rda.txt"]
