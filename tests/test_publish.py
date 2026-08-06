"""Publish: the reviewed, reversible write to the share.

The load-bearing assertions here are the two the whole pipeline exists for:
after a publish the share is byte-for-byte what the workspace says it should
be, and an immediate sync afterwards finds nothing to do. Everything else in
this file guards the ways that can go wrong quietly.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from ba.db import now
from ba.errors import Blocked, NotFound, PathSafety
from ba.platform import posix
from ba.service import links, publish

from .conftest import write_share_file


# ------------------------------------------------------------------ tools ---
def tree_of(root: Path) -> dict[str, bytes | None]:
    """Every path under `root`; files map to their bytes, folders to None.

    The posix backend's descriptor sidecar is excluded: it stands in for NTFS
    metadata, not for content, and comparing it would compare the wrong thing.
    """
    out: dict[str, bytes | None] = {}
    for p in sorted(root.rglob("*")):
        rel = p.relative_to(root).as_posix()
        if rel == posix.SIDECAR:
            continue
        out[rel] = None if p.is_dir() else p.read_bytes()
    return out


def diff_of(svc) -> dict:
    return svc.diff_vs_share()


def publish_now(svc, **kw) -> dict:
    """Review and confirm in one step, the way a test administrator would."""
    token = diff_of(svc)["meta"]["confirm_token"]
    return svc.publish(confirm_token=token, **kw)


def kinds(diff: dict) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {}
    for entry in diff["structure"]:
        out.setdefault(entry["kind"], []).append(entry)
    return out


def restructure(svc, item_of) -> dict:
    """A mixed changeset: a create, a move, a rename, an edit and a delete."""
    root = svc.root()["id"]
    created = svc.create_file(root, "new-policy.txt", b"policy v1\n")
    manuals = item_of("Cataloging Manuals")
    svc.move_item(item_of("Acquisitions/2024")["id"], manuals["id"])
    svc.rename_item(item_of("Cataloging Manuals/rda.txt")["id"], "rda-2024.txt")
    svc.replace_content(item_of("Acquisitions/notes.md")["id"], b"# Notes\nrevised\n",
                        author="admin")
    svc.soft_delete(item_of("Restricted/salaries.txt")["id"])
    return {"created": created["id"], "manuals": manuals["id"]}


# ------------------------------------------------------------------- diff ---
def test_the_four_sections_populate_for_a_mixed_changeset(imported, item_of):
    svc = imported
    restructure(svc, item_of)
    svc.move_item(item_of("Restricted")["id"], item_of("Cataloging Manuals")["id"])
    diff = diff_of(svc)

    by_kind = kinds(diff)
    assert [e["to"] for e in by_kind["create"]] == ["new-policy.txt"]
    moved = {(e["from"], e["to"]) for e in by_kind["move"]}
    assert ("Acquisitions/2024", "Cataloging Manuals/2024") in moved
    assert ("Acquisitions/2024/orders.csv", "Cataloging Manuals/2024/orders.csv") in moved
    assert [(e["from"], e["to"]) for e in by_kind["rename"]] == [
        ("Cataloging Manuals/rda.txt", "Cataloging Manuals/rda-2024.txt")
    ]
    assert [e["from"] for e in by_kind["delete"]] == ["Restricted/salaries.txt"]

    # Content: modified files only, carrying the provenance of what will ship.
    assert [c["path"] for c in diff["content"]] == ["Acquisitions/notes.md"]
    edit = diff["content"][0]
    assert edit["origin"] == "workspace_edit" and edit["author"] == "admin"
    assert edit["version_count"] == 2 and edit["base_hash"] != edit["new_hash"]

    # Permissions: the explicit descriptors publish will reapply.
    assert [p["path"] for p in diff["permissions"]] == ["Cataloging Manuals/Restricted"]
    assert diff["permissions"][0]["trustees"] and diff["permissions"][0]["warning"]

    # Links: nothing in this share links anywhere yet.
    assert diff["links"] == []
    assert diff["meta"]["counts"]["creates"] == 1
    assert diff["meta"]["blocked"] is False


def test_deletes_are_surfaced_distinctly_and_counted(imported, item_of):
    svc = imported
    svc.soft_delete(item_of("Restricted")["id"])
    svc.create_file(svc.root()["id"], "kept.txt", b"kept\n")
    diff = diff_of(svc)

    deletes = [e for e in diff["structure"] if e["kind"] == "delete"]
    assert {e["from"] for e in deletes} == {"Restricted", "Restricted/salaries.txt"}
    assert diff["meta"]["delete_count"] == len(deletes) == 2
    assert diff["meta"]["counts"]["deletes"] == 2
    # Loudest means last: nothing follows the deletes in the list.
    tail = [e["kind"] for e in diff["structure"]][-2:]
    assert tail == ["delete", "delete"]


def test_an_unchanged_workspace_produces_an_empty_diff(imported):
    diff = diff_of(imported)
    assert diff["structure"] == [] and diff["content"] == []
    assert diff["meta"]["counts"]["total"] == 0


# --------------------------------------------------------------- refusals ---
def test_publish_refuses_while_a_conflict_is_open(imported, item_of, share):
    """Both sides edited: publish must name the item and stop."""
    svc = imported
    svc.replace_content(item_of("Acquisitions/notes.md")["id"], b"# Notes\nmine\n")
    write_share_file(share, "Acquisitions/notes.md", "# Notes\ntheirs\n")

    before = tree_of(share)
    with pytest.raises(Blocked) as err:
        svc.publish(confirm_token="whatever")
    assert "Acquisitions/notes.md" in str(err.value)
    assert tree_of(share) == before


def test_publish_refuses_a_token_from_a_stale_diff(imported, item_of):
    svc = imported
    svc.rename_item(item_of("readme.txt")["id"], "read-me.txt")
    token = diff_of(svc)["meta"]["confirm_token"]

    svc.soft_delete(item_of("Cataloging Manuals/rda.txt")["id"])  # reviewed by nobody

    with pytest.raises(Blocked) as err:
        svc.publish(confirm_token=token)
    assert "changed since" in str(err.value)
    assert svc.ctx.conn.execute("SELECT COUNT(*) n FROM publishes").fetchone()["n"] == 0


def test_the_token_is_stable_while_the_workspace_is(imported, item_of):
    svc = imported
    svc.rename_item(item_of("readme.txt")["id"], "read-me.txt")
    assert diff_of(svc)["meta"]["confirm_token"] == diff_of(svc)["meta"]["confirm_token"]


# ------------------------------------------------------------ round trip ----
def test_publish_makes_the_share_match_the_workspace_exactly(imported, item_of, share):
    svc = imported
    restructure(svc, item_of)
    result = publish_now(svc, author="admin")

    assert result["ok"] is True
    assert tree_of(share) == tree_of(svc.cfg.workspace)
    assert (share / "Cataloging Manuals/2024/orders.csv").read_text() == "id,title\n1,Book\n"
    assert (share / "new-policy.txt").read_text() == "policy v1\n"
    assert not (share / "Acquisitions/2024").exists()
    assert not (share / "Restricted/salaries.txt").exists()
    assert (share / "Restricted").is_dir(), "deleting a file must not take its folder"


def test_a_sync_straight_after_a_publish_finds_nothing_to_do(imported, item_of):
    """The rebase test. If this fails, the next sync undoes the publish."""
    svc = imported
    restructure(svc, item_of)
    publish_now(svc)

    summary = svc.sync()
    assert summary["changes"] == 0
    assert summary["conflicts"] == [] and summary["added"] == [] and summary["deleted"] == []
    assert diff_of(svc)["meta"]["counts"]["total"] == 0


def test_publish_with_nothing_to_do_is_a_clean_no_op(imported, share):
    svc = imported
    before = tree_of(share)
    result = publish_now(svc)

    assert result["ok"] is True and result["counts"]["total"] == 0
    assert result["written"] == [] and result["removed"] == [] and result["moved"] == []
    assert tree_of(share) == before


def test_unicode_and_spaced_names_publish(imported, item_of, share):
    svc = imported
    folder = svc.create_folder(item_of("Acquisitions")["id"], "مخطوطات ٢٠٢٤")
    svc.create_file(folder["id"], "قائمة الاقتناء.txt", "مرحبا".encode("utf-8"))
    svc.rename_item(item_of("Cataloging Manuals")["id"], "Cataloging Manuals 2024")
    publish_now(svc)

    landed = share / "Acquisitions/مخطوطات ٢٠٢٤/قائمة الاقتناء.txt"
    assert landed.read_text(encoding="utf-8") == "مرحبا"
    assert (share / "Cataloging Manuals 2024/rda.txt").exists()
    assert tree_of(share) == tree_of(svc.cfg.workspace)


# ------------------------------------------------------------------ order ---
def test_a_move_into_a_folder_a_delete_is_emptying_keeps_the_data(imported, item_of, share):
    """Deletes run last, and never over a path something else now occupies.

    `Acquisitions/notes.md` is deleted and `Cataloging Manuals/rda.txt` takes
    its exact place. Applied in the wrong order, or without checking who owns
    the path, the delete destroys the file that just arrived.
    """
    svc = imported
    svc.soft_delete(item_of("Acquisitions/notes.md")["id"])
    svc.move_item(item_of("Cataloging Manuals/rda.txt")["id"],
                  item_of("Acquisitions")["id"], new_name="notes.md")
    result = publish_now(svc)

    assert (share / "Acquisitions/notes.md").read_text() == "RDA guidance\n"
    assert not (share / "Cataloging Manuals/rda.txt").exists()
    assert [k["path"] for k in result["kept"]] == ["Acquisitions/notes.md"]
    assert tree_of(share) == tree_of(svc.cfg.workspace)


def test_a_file_moved_out_of_a_deleted_folder_survives(imported, item_of, share):
    """The folder is only removed after its last file has left it."""
    svc = imported
    acq = item_of("Acquisitions")
    svc.move_item(item_of("Acquisitions/2024/orders.csv")["id"], svc.root()["id"])
    svc.soft_delete(item_of("Acquisitions/2024")["id"])
    svc.soft_delete(acq["id"])
    publish_now(svc)

    assert (share / "orders.csv").read_text() == "id,title\n1,Book\n"
    assert not (share / "Acquisitions").exists()
    assert tree_of(share) == tree_of(svc.cfg.workspace)


# -------------------------------------------------------------- snapshots ---
def test_publish_snapshots_the_pre_publish_share(imported, item_of, share):
    svc = imported
    before = tree_of(share)
    restructure(svc, item_of)
    result = publish_now(svc)

    snap = Path(result["snapshot"]["path"])
    assert tree_of(snap / publish.TREE) == before
    assert (snap / publish.ACL_DUMP).exists()

    listed = svc.list_snapshots()
    assert [s["id"] for s in listed] == [result["publish_id"]]
    assert listed[0]["exists"] is True and listed[0]["ok"] == 1
    assert listed[0]["summary"]["meta"]["confirm_token"] == result["confirm_token"]


def test_rollback_restores_the_share_and_refuses_without_confirm(imported, item_of, share):
    svc = imported
    before = tree_of(share)
    restructure(svc, item_of)
    result = publish_now(svc)
    assert tree_of(share) != before

    with pytest.raises(Blocked) as err:
        svc.rollback(result["publish_id"])
    assert "confirm=True" in str(err.value)
    assert tree_of(share) != before, "a refused rollback changes nothing"

    svc.rollback(result["publish_id"], confirm=True)
    assert tree_of(share) == before


def test_rollback_of_an_unknown_publish_is_refused(imported):
    with pytest.raises(NotFound):
        imported.rollback(999, confirm=True)


# ---------------------------------------------------------------- dry run ---
def test_dry_run_reports_the_plan_and_touches_nothing(imported, item_of, share):
    svc = imported
    restructure(svc, item_of)
    before = tree_of(share)

    token = diff_of(svc)["meta"]["confirm_token"]
    result = svc.publish(confirm_token=token, dry_run=True)

    assert result["dry_run"] is True
    assert "new-policy.txt" in [w["path"] for w in result["plan"]["write_files"]]
    assert "Restricted/salaries.txt" in [p["path"] for p in result["plan"]["prune"]]
    assert tree_of(share) == before
    assert svc.ctx.conn.execute("SELECT COUNT(*) n FROM publishes").fetchone()["n"] == 0
    # And the token still describes the workspace, so the real publish follows.
    assert svc.publish(confirm_token=token)["ok"] is True


# ----------------------------------------------------------- path safety ----
def test_a_crafted_path_cannot_escape_the_share(imported, share):
    """Defence in depth: `validate_name` blocks this at the front door, so the
    row is planted with SQL. Nothing may reach the filesystem regardless."""
    svc = imported
    stamp = now()
    svc.ctx.conn.execute(
        "INSERT INTO items(parent_id, name, is_dir, status, path, created_at, updated_at) "
        "VALUES(?,?,0,'active',?,?,?)",
        (svc.root()["id"], "evil.txt", "../evil.txt", stamp, stamp),
    )
    before = tree_of(share)
    token = diff_of(svc)["meta"]["confirm_token"]

    with pytest.raises(PathSafety):
        svc.publish(confirm_token=token)

    assert not (share.parent / "evil.txt").exists()
    assert tree_of(share) == before
    assert svc.ctx.conn.execute("SELECT COUNT(*) n FROM publishes").fetchone()["n"] == 0


# ------------------------------------------------------- links and pages ---
def test_only_the_published_copy_of_a_document_is_rewritten(imported, item_of, share):
    """SPEC step 6. The workspace keeps id links; the share gets paths.

    That asymmetry is what makes the next restructure free, so it is asserted
    on both sides rather than on the share alone.
    """
    from ba.service.docs.docx_links import DocxAdapter
    from tests.test_doc_links import make_docx

    svc = imported
    target = item_of("Cataloging Manuals/rda.txt")["id"]
    doc = svc.create_file(item_of("Acquisitions")["id"], "guide.docx",
                          make_docx([("The register", links.id_url(target))]))["id"]
    svc.document_links(doc)
    svc.move_item(target, item_of("Acquisitions/2024")["id"])

    diff = diff_of(svc)
    entry = next(e for e in diff["links"] if e["kind"] == "document")
    assert entry["path"] == "Acquisitions/guide.docx"
    assert entry["links"][0]["target_path"] == "Acquisitions/2024/rda.txt"
    assert entry["links"][0]["href"] == "2024/rda.txt"

    result = svc.publish(confirm_token=diff["meta"]["confirm_token"])
    assert result["links"]["rewritten"] == ["Acquisitions/guide.docx"]

    published = DocxAdapter().read_links((share / "Acquisitions/guide.docx").read_bytes())
    assert [link.url for link in published] == ["2024/rda.txt"]
    workspace = DocxAdapter().read_links(svc.abs_path(doc).read_bytes())
    assert [link.url for link in workspace] == [links.id_url(target)]


def test_a_rewritten_document_does_not_come_back_on_the_next_sync(imported, item_of):
    """The rebase records the published bytes, not the workspace bytes.

    Get this wrong and the very next sync pulls the path-linked copy over the
    workspace original, destroying the id links for good.
    """
    from tests.test_doc_links import make_docx

    svc = imported
    target = item_of("Cataloging Manuals/rda.txt")["id"]
    doc = svc.create_file(svc.root()["id"], "guide.docx",
                          make_docx([("A", links.id_url(target))]))["id"]
    svc.document_links(doc)
    before = svc.abs_path(doc).read_bytes()
    publish_now(svc)

    assert svc.sync()["changes"] == 0
    assert svc.abs_path(doc).read_bytes() == before


def test_a_nav_page_renders_into_its_folder_as_index_html(imported, item_of, share):
    svc = imported
    folder = item_of("Cataloging Manuals")
    rda = item_of("Cataloging Manuals/rda.txt")
    svc.set_nav_page("manuals", "Manuals", f"See [[{rda['id']}]].", publish_to=folder["id"])

    diff = diff_of(svc)
    page = next(e for e in diff["links"] if e["kind"] == "nav_page")
    assert page["to"] == "Cataloging Manuals/index.html"

    result = svc.publish(confirm_token=diff["meta"]["confirm_token"])
    assert result["links"]["nav_pages"] == ["Cataloging Manuals/index.html"]
    html = (share / "Cataloging Manuals/index.html").read_text(encoding="utf-8")
    assert 'href="rda.txt"' in html and "<h1>Manuals</h1>" in html


# ------------------------------------------------------------- bookkeeping --
def test_the_result_is_stored_as_json_on_the_publish_row(imported, item_of):
    svc = imported
    restructure(svc, item_of)
    result = publish_now(svc, author="admin")

    row = svc.ctx.conn.execute(
        "SELECT * FROM publishes WHERE id = ?", (result["publish_id"],)
    ).fetchone()
    stored = json.loads(row["result"])
    assert stored["author"] == "admin" and stored["ok"] is True
    assert stored["summary"] == result["summary"]
    assert json.loads(row["summary"])["meta"]["counts"] == result["counts"]
