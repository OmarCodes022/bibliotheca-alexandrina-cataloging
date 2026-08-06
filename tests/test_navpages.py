"""Nav pages: CRUD, link indexing, and both rendering modes.

The thing worth protecting here is that a page never hard-codes a path. Every
assertion below is really asking the same question: does the token still point
at the right place after the tree moved underneath it?
"""

from __future__ import annotations

import pytest

from ba.errors import Invalid, NotFound
from ba.service import navpages


@pytest.fixture
def tree(svc):
    """/docs/manuals/rda.txt plus /archive, with ids handy."""
    root = svc.root()["id"]
    docs = svc.create_folder(root, "docs")["id"]
    manuals = svc.create_folder(docs, "manuals")["id"]
    archive = svc.create_folder(root, "archive")["id"]
    rda = svc.create_file(manuals, "rda.txt", b"RDA guidance\n")["id"]
    top = svc.create_file(root, "readme.txt", b"hi\n")["id"]
    return dict(root=root, docs=docs, manuals=manuals, archive=archive, rda=rda, top=top)


def page_links(svc, slug):
    page = svc.get_nav_page(slug)
    return [dict(r) for r in svc.ctx.conn.execute(
        "SELECT * FROM links WHERE source_page = ? ORDER BY id", (page["id"],)
    )]


# ------------------------------------------------------------------- slugs --
def test_slugify():
    assert navpages.slugify("Acquisitions Register 2024!") == "acquisitions-register-2024"
    assert navpages.slugify("  Café  Notes  ") == "cafe-notes"
    assert navpages.slugify("--A--B--") == "a-b"
    assert navpages.slugify("مخطوطات") == ""


def test_bad_slugs_refused(svc):
    for bad in ("", "Upper", "with space", "trailing-", "a--b", "slash/es", "ünicode"):
        with pytest.raises(Invalid):
            svc.set_nav_page(bad, "Title", "body")


def test_title_is_required(svc):
    with pytest.raises(Invalid):
        svc.set_nav_page("ok-slug", "   ", "body")


# -------------------------------------------------------------------- CRUD --
def test_create_and_get(svc):
    page = svc.set_nav_page("acquisitions", "Acquisitions", "# Hello\n")
    assert page["slug"] == "acquisitions" and page["title"] == "Acquisitions"
    assert svc.get_nav_page("acquisitions")["body"] == "# Hello\n"
    assert [p["slug"] for p in svc.list_nav_pages()] == ["acquisitions"]


def test_get_missing_raises(svc):
    with pytest.raises(NotFound):
        svc.get_nav_page("nope")


def test_set_page_is_an_upsert(svc, tree):
    svc.set_nav_page("acq", "Acquisitions", f"see [[{tree['rda']}]]")
    svc.set_nav_page("acq", "Acquisitions 2024", "no links now", publish_to=tree["docs"])
    pages = svc.list_nav_pages()
    assert len(pages) == 1
    assert pages[0]["title"] == "Acquisitions 2024"
    assert pages[0]["publish_to"] == tree["docs"]
    assert page_links(svc, "acq") == [], "stale link rows must not survive an edit"


def test_publish_to_must_be_a_folder(svc, tree):
    with pytest.raises(Invalid):
        svc.set_nav_page("acq", "Acquisitions", "x", publish_to=tree["rda"])


def test_set_page_indexes_its_links(svc, tree):
    svc.set_nav_page("acq", "Acquisitions", f"[[{tree['rda']}|The register]] and [[{tree['docs']}]]")
    rows = page_links(svc, "acq")
    assert [r["target_item"] for r in rows] == [tree["rda"], tree["docs"]]
    assert rows[0]["anchor_text"] == "The register"
    assert all(r["source_item"] is None for r in rows), "schema allows exactly one source"


def test_tokens_for_unknown_ids_are_not_indexed(svc, tree):
    svc.set_nav_page("acq", "Acquisitions", "[[999999]]")
    assert page_links(svc, "acq") == []


def test_delete_page_removes_its_links(svc, tree):
    svc.set_nav_page("acq", "Acquisitions", f"[[{tree['rda']}]]")
    assert page_links(svc, "acq")
    svc.delete_nav_page("acq")
    with pytest.raises(NotFound):
        svc.get_nav_page("acq")
    left = svc.ctx.conn.execute("SELECT COUNT(*) n FROM links").fetchone()["n"]
    assert left == 0


def test_delete_missing_page_raises(svc):
    with pytest.raises(NotFound):
        svc.delete_nav_page("nope")


# ---------------------------------------------------------- portal render ---
def test_portal_render_resolves_tokens(svc, tree):
    svc.set_nav_page("acq", "Acquisitions", f"Start at [[{tree['rda']}]].")
    out = svc.render_nav_page("acq")
    assert f'<a href="/id/{tree["rda"]}">rda.txt</a>' in out
    assert "<h1>Acquisitions</h1>" in out


def test_portal_render_uses_a_label_when_given(svc, tree):
    svc.set_nav_page("acq", "Acquisitions", f"[[{tree['rda']} | RDA rules ]]")
    assert f'<a href="/id/{tree["rda"]}">RDA rules</a>' in svc.render_nav_page("acq")


def test_render_follows_a_rename_and_a_move(svc, tree):
    svc.set_nav_page("acq", "Acquisitions", f"[[{tree['rda']}]]")
    svc.rename_item(tree["rda"], "rda-2024.txt")
    svc.move_item(tree["manuals"], tree["archive"])
    out = svc.render_nav_page("acq")
    assert f'<a href="/id/{tree["rda"]}">rda-2024.txt</a>' in out


def test_missing_and_deleted_targets_render_broken(svc, tree):
    svc.set_nav_page("acq", "Acquisitions", f"[[999999]] and [[{tree['rda']}]]")
    svc.soft_delete(tree["rda"])
    out = svc.render_nav_page("acq")
    assert '<span class="broken-link">[missing item 999999]</span>' in out
    assert f'<span class="broken-link">[missing item {tree["rda"]}]</span>' in out
    assert "href" not in out


def test_markdown_features_survive(svc, tree):
    body = "# Title\n\nSome *emphasis* and **strong**.\n\n- one\n- two\n"
    out = svc.set_nav_page("acq", "Acquisitions", body) and svc.render_nav_page("acq")
    assert "<h1>Title</h1>" in out
    assert "<em>emphasis</em>" in out and "<strong>strong</strong>" in out
    assert out.count("<li>") == 2


def test_a_token_inside_a_list_still_renders(svc, tree):
    svc.set_nav_page("acq", "Acquisitions", f"- first\n- [[{tree['rda']}]]\n")
    out = svc.render_nav_page("acq")
    assert f'<li><a href="/id/{tree["rda"]}">rda.txt</a></li>' in out


# ----------------------------------------------------------------- escaping -
def test_ampersands_in_a_name_are_escaped(svc, tree):
    item = svc.create_file(tree["docs"], "Smith & Sons' list.txt", b"x")
    svc.set_nav_page("acq", "Acquisitions", f"[[{item['id']}]]")
    assert "Smith &amp; Sons&#x27; list.txt" in svc.render_nav_page("acq")


def test_a_hostile_name_from_the_share_cannot_inject(svc, tree):
    """`validate_name` blocks '<' on our side; a share-side name is not ours."""
    svc.ctx.conn.execute(
        "UPDATE items SET name = ?, path = ? WHERE id = ?",
        ("<script>alert(1)</script>.txt", "docs/manuals/x.txt", tree["rda"]),
    )
    svc.set_nav_page("acq", "Acquisitions", f"[[{tree['rda']}]]")
    out = svc.render_nav_page("acq")
    assert "<script>" not in out
    assert "&lt;script&gt;alert(1)&lt;/script&gt;.txt" in out


def test_label_is_escaped(svc, tree):
    svc.set_nav_page("acq", "Acquisitions", f"[[{tree['rda']}|<img src=x onerror=1>]]")
    out = svc.render_nav_page("acq")
    assert "<img" not in out and "&lt;img" in out


def test_title_is_escaped(svc, tree):
    svc.set_nav_page("acq", "<script>alert(1)</script>", "body")
    for mode in ("portal", "static"):
        out = svc.render_nav_page("acq", mode=mode)
        assert "<script>" not in out
        assert "&lt;script&gt;" in out


def test_unknown_mode_refused(svc, tree):
    with pytest.raises(Invalid):
        navpages.render_body(svc.ctx, "hi", mode="sideways")


# ---------------------------------------------------------- static render ---
def test_static_render_from_a_nested_folder(svc, tree):
    """index.html lands in /docs/manuals, so a sibling is just its name."""
    svc.set_nav_page("acq", "Acquisitions",
                     f"[[{tree['rda']}]] and [[{tree['top']}]] and [[{tree['archive']}]]",
                     publish_to=tree["manuals"])
    out = svc.render_nav_page("acq", mode="static")
    assert '<a href="rda.txt">rda.txt</a>' in out
    assert '<a href="../../readme.txt">readme.txt</a>' in out
    assert '<a href="../../archive">archive</a>' in out
    assert out.startswith("<!doctype html>") and 'charset="utf-8"' in out


def test_static_render_at_the_share_root(svc, tree):
    svc.set_nav_page("acq", "Acquisitions", f"[[{tree['rda']}]] and [[{tree['top']}]]",
                     publish_to=tree["root"])
    out = svc.render_nav_page("acq", mode="static")
    assert '<a href="docs/manuals/rda.txt">rda.txt</a>' in out
    assert '<a href="readme.txt">readme.txt</a>' in out


def test_static_render_quotes_spaces_and_unicode(svc, tree):
    folder = svc.create_folder(tree["root"], "Cataloging Manuals")["id"]
    arabic = svc.create_file(folder, "قائمة.txt", b"x")["id"]
    spaced = svc.create_file(folder, "order list.txt", b"x")["id"]
    svc.set_nav_page("acq", "Acquisitions", f"[[{arabic}]] and [[{spaced}]]",
                     publish_to=tree["docs"])
    out = svc.render_nav_page("acq", mode="static")
    assert "../Cataloging%20Manuals/order%20list.txt" in out
    assert "%D9%82" in out, "unicode names must be percent-encoded, not raw"
    assert " " not in out.split('href="')[1].split('"')[0]


def test_static_href_follows_a_move(svc, tree):
    svc.set_nav_page("acq", "Acquisitions", f"[[{tree['rda']}]]", publish_to=tree["docs"])
    assert '<a href="manuals/rda.txt">' in svc.render_nav_page("acq", mode="static")
    svc.move_item(tree["rda"], tree["archive"])
    assert '<a href="../archive/rda.txt">' in svc.render_nav_page("acq", mode="static")


def test_render_body_takes_an_explicit_base(svc, tree):
    out = navpages.render_body(svc.ctx, f"[[{tree['rda']}]]", mode="static",
                               base_relpath="archive")
    assert '<a href="../docs/manuals/rda.txt">rda.txt</a>' in out
