"""The whole system, one scenario at a time.

Each phase has its own focused suite. These tests exist to catch what only
shows up when the phases meet: identity surviving a restructure that is then
synced, conflicted, resolved and published, with links and permissions still
pointing at the right things on the other side.
"""

from __future__ import annotations

import json

import pytest

from ba.platform import posix
from ba.service import items


def assert_share_matches_workspace(svc):
    """Every active workspace file exists on the share with identical bytes."""
    ws, share = svc.cfg.workspace, svc.cfg.share
    for node in items.descendants(svc.ctx, svc.root()["id"]):
        if node["status"] != "active":
            continue
        base = svc.ctx.conn.execute(
            "SELECT base_relpath FROM sync_base WHERE item_id = ?", (node["id"],)
        ).fetchone()
        assert base is not None, f"{node['path']} was never rebased"
        target = share / base["base_relpath"]
        assert target.exists(), f"{node['path']} is missing from the share"
        if not node["is_dir"]:
            assert target.read_bytes() == (ws / node["path"]).read_bytes(), node["path"]


def publish_now(svc):
    diff = svc.diff_vs_share()
    assert not diff["meta"]["blocked"], diff["meta"]["reasons"]
    return svc.publish(confirm_token=diff["meta"]["confirm_token"], author="admin")


# --------------------------------------------------------------------------
def test_restructure_then_publish_lands_on_the_share(imported, share):
    """The core promise: reorganize the draft, review it, push it out."""
    root = imported.root()["id"]
    archive = imported.create_folder(root, "Archive")["id"]
    manuals = imported.find_by_path("Cataloging Manuals")
    orders = imported.find_by_path("Acquisitions/2024/orders.csv")

    imported.move_item(manuals["id"], archive)
    imported.rename_item(manuals["id"], "Manuals (retired)")
    imported.replace_content(orders["id"], b"id,title\n1,Book\n2,Atlas\n", author="admin")
    imported.create_file(archive, "note.txt", b"moved here 2026\n", author="admin")
    imported.soft_delete(imported.find_by_path("readme.txt")["id"])

    result = publish_now(imported)

    assert result["ok"]
    assert (share / "Archive/Manuals (retired)/rda.txt").read_text() == "RDA guidance\n"
    assert (share / "Acquisitions/2024/orders.csv").read_text().endswith("2,Atlas\n")
    assert (share / "Archive/note.txt").exists()
    assert not (share / "readme.txt").exists(), "the delete was applied"
    assert not (share / "Cataloging Manuals").exists(), "the old location is gone"
    assert_share_matches_workspace(imported)


def test_publish_then_sync_is_quiet(imported):
    """The rebase has to be exact, or every publish leaves phantom changes."""
    root = imported.root()["id"]
    imported.create_folder(root, "New Series")
    imported.replace_content(
        imported.find_by_path("Acquisitions/notes.md")["id"], b"# Notes\nrevised\n"
    )
    publish_now(imported)

    assert imported.sync()["changes"] == 0
    assert imported.sync()["changes"] == 0, "and it stays quiet"
    assert imported.diff_vs_share()["meta"]["counts"]["total"] == 0


def test_identity_survives_the_full_round_trip(imported, share):
    """An id assigned at import still names the same bytes after everything."""
    rda = imported.find_by_path("Cataloging Manuals/rda.txt")["id"]
    root = imported.root()["id"]

    imported.move_item(rda, imported.create_folder(root, "Guidance")["id"])
    imported.rename_item(rda, "rda-2024.txt")
    imported.replace_content(rda, b"RDA guidance, revised\n", author="admin")
    publish_now(imported)

    # A colleague then moves it again on the share.
    (share / "Guidance" / "rda-2024.txt").rename(share / "rda-2024.txt")
    imported.sync()

    assert imported.get_item(rda)["path"] == "rda-2024.txt", "same item, new home"
    history = imported.get_history(rda)
    # A move and a rename are not content changes, so only the import and the
    # edit appear. What matters is that both survived four relocations.
    assert [h["origin"] for h in history] == ["workspace_edit", "import"]
    assert imported.version_bytes(history[-1]["id"]) == b"RDA guidance\n"
    assert imported.abs_path(rda).read_bytes() == b"RDA guidance, revised\n"


def test_a_colleague_edit_and_a_workspace_edit_collide_and_resolve(imported, share):
    """SPEC's conflict discipline, end to end, without touching the share."""
    notes = imported.find_by_path("Acquisitions/notes.md")["id"]
    imported.replace_content(notes, b"# Notes\nmy draft\n", author="admin")
    (share / "Acquisitions" / "notes.md").write_text("# Notes\ntheir edit\n", encoding="utf-8")

    imported.sync()
    open_conflicts = imported.get_conflicts()
    assert [c["kind"] for c in open_conflicts] == ["both_modified"]

    # Publish is refused while it is open.
    diff = imported.diff_vs_share(resync=False)
    assert diff["meta"]["blocked"] and diff["meta"]["open_conflicts"] == 1

    imported.resolve_conflict(open_conflicts[0]["id"], "kept_workspace", author="admin")
    result = publish_now(imported)

    assert result["ok"]
    assert (share / "Acquisitions" / "notes.md").read_text() == "# Notes\nmy draft\n"
    # The version we overrode is still recoverable.
    assert any(imported.version_bytes(v["id"]) == b"# Notes\ntheir edit\n"
               for v in imported.get_history(notes) if v["blob_hash"])


def test_an_explicit_acl_follows_a_restricted_folder_to_its_new_home(imported, share):
    """SPEC line 220: explicit descriptors survive at the new path."""
    restricted = imported.find_by_path("Restricted")
    before = imported.get_acl(restricted["id"])
    assert before["has_explicit"] == 1

    root = imported.root()["id"]
    imported.move_item(restricted["id"], imported.create_folder(root, "Personnel")["id"])

    diff = imported.diff_vs_share()
    flagged = [p for p in diff["permissions"] if p["item_id"] == restricted["id"]]
    assert flagged, "a moving restricted folder must appear in the permissions section"

    result = imported.publish(confirm_token=diff["meta"]["confirm_token"], author="admin")
    assert result["ok"] and not result["acls"]["skipped"]
    assert imported.ctx.fs.read_sddl(share / "Personnel/Restricted") == before["sddl"]


def test_publish_still_succeeds_when_the_rights_probe_failed(imported, share, monkeypatch):
    """SPEC line 162: skip ACLs with a warning, never fail the publish."""
    monkeypatch.setattr(posix, "PROBE_SHOULD_FAIL", True)
    imported.rights_probe()
    assert imported.probe_status()["ok"] is False

    root = imported.root()["id"]
    imported.create_file(root, "policy.txt", b"new policy\n", author="admin")
    result = publish_now(imported)

    assert result["ok"]
    assert result["acls"]["skipped"] is True
    assert result["warnings"], "the administrator has to be told ACLs were skipped"
    assert (share / "policy.txt").read_text() == "new policy\n"


def test_a_snapshot_restores_the_share_exactly(imported, share):
    """The break-glass path has to actually work, or it is not a safety net."""
    before = {p.relative_to(share).as_posix(): p.read_bytes()
              for p in share.rglob("*") if p.is_file() and p.name != posix.SIDECAR}

    imported.soft_delete(imported.find_by_path("Cataloging Manuals")["id"])
    imported.replace_content(imported.find_by_path("readme.txt")["id"], b"rewritten\n")
    result = publish_now(imported)
    assert not (share / "Cataloging Manuals").exists()

    imported.rollback(result["publish_id"], confirm=True)

    after = {p.relative_to(share).as_posix(): p.read_bytes()
             for p in share.rglob("*") if p.is_file() and p.name != posix.SIDECAR}
    assert after == before


def test_rollback_refuses_without_confirmation(imported):
    imported.create_file(imported.root()["id"], "x.txt", b"x")
    result = publish_now(imported)
    with pytest.raises(Exception):
        imported.rollback(result["publish_id"])


def test_a_nav_page_publishes_as_a_working_static_index(imported, share):
    """SPEC line 171: the page has to work in Explorer with the portal off."""
    manuals = imported.find_by_path("Cataloging Manuals")
    rda = imported.find_by_path("Cataloging Manuals/rda.txt")
    imported.set_nav_page(
        "guidance", "Guidance", f"# Guidance\n\nSee [[{rda['id']}]] for the rules.\n",
        publish_to=manuals["id"],
    )

    publish_now(imported)

    index = share / "Cataloging Manuals" / "index.html"
    assert index.exists()
    html = index.read_text(encoding="utf-8")
    assert "<!doctype html>" in html.lower()
    assert 'href="rda.txt"' in html, "a relative path, not a portal id link"
    # And the generated file does not loop back into the workspace.
    assert imported.sync()["added"] == []


def test_a_document_link_is_rewritten_to_the_targets_new_path(imported, share):
    """SPEC line 221, the P4 exit test, exercised through a real publish."""
    docx = pytest.importorskip("docx")

    root = imported.root()["id"]
    target = imported.find_by_path("Cataloging Manuals/rda.txt")
    doc = docx.Document()
    para = doc.add_paragraph()
    run = para.add_run("the cataloging rules")
    part = para.part
    rel_id = part.relate_to(f"ba-item:{target['id']}", docx.opc.constants.RELATIONSHIP_TYPE.HYPERLINK,
                            is_external=True)
    hyperlink = docx.oxml.shared.OxmlElement("w:hyperlink")
    hyperlink.set(docx.oxml.shared.qn("r:id"), rel_id)
    hyperlink.append(run._r)
    para._p.append(hyperlink)

    import io

    buf = io.BytesIO()
    doc.save(buf)
    guides = imported.create_folder(root, "Guides")["id"]
    imported.create_file(guides, "handbook.docx", buf.getvalue(), author="admin")

    # Move the target after the link was made, which is the whole point.
    imported.move_item(target["id"], imported.create_folder(root, "Rules")["id"])
    publish_now(imported)

    from ba.service.docs import adapter_for

    published = adapter_for("handbook.docx").read_links((share / "Guides/handbook.docx").read_bytes())
    assert published, "the published copy still carries its hyperlink"
    assert published[0].url == "../Rules/rda.txt"
    # The workspace copy keeps the id form, per SPEC line 163.
    workspace = adapter_for("handbook.docx").read_links(
        (imported.cfg.workspace / "Guides/handbook.docx").read_bytes()
    )
    assert workspace[0].url == f"ba-item:{target['id']}"


def test_the_publish_record_is_auditable(imported):
    """`publishes` has to say what was approved and what happened."""
    imported.create_file(imported.root()["id"], "audit.txt", b"trail\n", author="admin")
    result = publish_now(imported)

    row = imported.ctx.conn.execute(
        "SELECT * FROM publishes WHERE id = ?", (result["publish_id"],)
    ).fetchone()
    assert row["ok"] == 1
    assert json.loads(row["summary"])["meta"]["counts"]["total"] >= 1
    assert json.loads(row["result"])["author"] == "admin"
    assert row["snapshot_path"]
