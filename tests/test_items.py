"""Item identity and structural operations.

The whole system exists to restructure paths, so these tests care most about
one thing: after any move, rename, delete or restore, identity survives and
the database still agrees with what is on disk.
"""

from __future__ import annotations

import pytest

from ba.errors import Conflict, Invalid, NotFound
from ba.service import items, versions


def build(svc):
    """A small tree: /docs/manuals/rda.txt, /docs/notes.md, /archive/."""
    root = svc.root()["id"]
    docs = svc.create_folder(root, "docs")["id"]
    manuals = svc.create_folder(docs, "manuals")["id"]
    archive = svc.create_folder(root, "archive")["id"]
    rda = svc.create_file(manuals, "rda.txt", b"RDA guidance\n")["id"]
    notes = svc.create_file(docs, "notes.md", b"# Notes\n")["id"]
    return dict(root=root, docs=docs, manuals=manuals, archive=archive, rda=rda, notes=notes)


def assert_consistent(svc):
    """Cached paths match derived paths, and the disk matches the active tree.

    A deleted item can share a path with a live replacement, so absence is only
    asserted for paths no active item claims.
    """
    ctx = svc.ctx
    rows = [dict(r) for r in ctx.conn.execute("SELECT * FROM items WHERE parent_id IS NOT NULL")]
    live = {r["path"] for r in rows if r["status"] == "active"}
    for node in rows:
        assert node["path"] == items.derive_path(ctx, node["id"]), f"stale path on {node['id']}"
        on_disk = (svc.cfg.workspace / node["path"]).exists()
        if node["status"] == "active":
            assert on_disk, f"missing on disk: {node['path']}"
        elif node["path"] not in live:
            assert not on_disk, f"deleted but still on disk: {node['path']}"


# ------------------------------------------------------------------ reads ---
def test_root_is_created_once(svc):
    first = svc.root()
    assert first["parent_id"] is None and first["path"] == "" and first["is_dir"]
    assert svc.root()["id"] == first["id"]


def test_tree_and_children(svc):
    ids = build(svc)
    tree = svc.get_tree(depth=3)
    names = {c["name"] for c in tree["children"]}
    assert names == {"docs", "archive"}
    docs = next(c for c in tree["children"] if c["name"] == "docs")
    assert {c["name"] for c in docs["children"]} == {"manuals", "notes.md"}
    # Folders sort before files.
    assert [c["name"] for c in docs["children"]] == ["manuals", "notes.md"]
    assert svc.get_tree(ids["docs"], depth=0)["children"] is None


def test_ancestors_and_paths(svc):
    ids = build(svc)
    chain = [a["name"] for a in svc.ancestors(ids["rda"])]
    assert chain == ["", "docs", "manuals"]
    assert svc.get_item(ids["rda"])["path"] == "docs/manuals/rda.txt"
    assert svc.abs_path(ids["rda"]).read_bytes() == b"RDA guidance\n"


def test_find_items_and_by_path(svc):
    build(svc)
    assert [i["name"] for i in svc.find_items("rda")] == ["rda.txt"]
    assert svc.find_items("docs/man")[0]["name"] == "manuals"
    assert svc.find_by_path("docs/notes.md")["name"] == "notes.md"
    assert svc.find_by_path("docs/nope.md") is None


def test_get_item_unknown_raises(svc):
    with pytest.raises(NotFound):
        svc.get_item(9999)


# ----------------------------------------------------------------- writes ---
def test_create_folder_and_file_land_on_disk(svc):
    ids = build(svc)
    assert (svc.cfg.workspace / "docs/manuals").is_dir()
    assert (svc.cfg.workspace / "docs/manuals/rda.txt").read_bytes() == b"RDA guidance\n"
    assert versions.count(svc.ctx, ids["rda"]) == 1
    assert svc.get_history(ids["rda"])[0]["origin"] == "workspace_edit"
    assert_consistent(svc)


def test_duplicate_sibling_name_refused(svc):
    ids = build(svc)
    with pytest.raises(Conflict):
        svc.create_folder(ids["docs"], "manuals")
    with pytest.raises(Conflict):
        svc.create_file(ids["docs"], "notes.md", b"x")
    # Same name under a different parent is fine.
    svc.create_folder(ids["archive"], "manuals")


def test_invalid_names_refused(svc):
    ids = build(svc)
    for bad in ("", "  ", "..", "a/b", "CON", "trailing.", "a<b"):
        with pytest.raises(Invalid):
            svc.create_folder(ids["docs"], bad)


def test_create_under_a_file_refused(svc):
    ids = build(svc)
    with pytest.raises(Invalid):
        svc.create_folder(ids["notes"], "nope")


def test_rename_preserves_identity(svc):
    ids = build(svc)
    svc.rename_item(ids["manuals"], "handbooks")
    assert svc.get_item(ids["manuals"])["path"] == "docs/handbooks"
    # The child moved with it, same id, same content.
    assert svc.get_item(ids["rda"])["path"] == "docs/handbooks/rda.txt"
    assert svc.abs_path(ids["rda"]).read_bytes() == b"RDA guidance\n"
    assert not (svc.cfg.workspace / "docs/manuals").exists()
    assert_consistent(svc)


def test_rename_to_same_name_is_a_noop(svc):
    ids = build(svc)
    svc.rename_item(ids["manuals"], "manuals")
    assert svc.get_item(ids["manuals"])["path"] == "docs/manuals"


def test_move_rewrites_the_whole_subtree(svc):
    ids = build(svc)
    svc.move_item(ids["manuals"], ids["archive"])
    assert svc.get_item(ids["manuals"])["path"] == "archive/manuals"
    assert svc.get_item(ids["rda"])["path"] == "archive/manuals/rda.txt"
    assert (svc.cfg.workspace / "archive/manuals/rda.txt").read_bytes() == b"RDA guidance\n"
    assert not (svc.cfg.workspace / "docs/manuals").exists()
    assert versions.count(svc.ctx, ids["rda"]) == 1, "a move is not a content change"
    assert_consistent(svc)


def test_move_with_rename(svc):
    ids = build(svc)
    svc.move_item(ids["notes"], ids["archive"], new_name="old-notes.md")
    assert svc.get_item(ids["notes"])["path"] == "archive/old-notes.md"
    assert_consistent(svc)


def test_move_into_own_subtree_refused(svc):
    ids = build(svc)
    with pytest.raises(Invalid):
        svc.move_item(ids["docs"], ids["manuals"])
    with pytest.raises(Invalid):
        svc.move_item(ids["docs"], ids["docs"])


def test_move_onto_occupied_name_refused(svc):
    ids = build(svc)
    svc.create_folder(ids["archive"], "manuals")
    with pytest.raises(Conflict):
        svc.move_item(ids["manuals"], ids["archive"])
    # The failed move left nothing behind.
    assert svc.get_item(ids["manuals"])["path"] == "docs/manuals"
    assert_consistent(svc)


def test_root_cannot_be_moved_renamed_or_deleted(svc):
    root = svc.root()["id"]
    for call in (lambda: svc.rename_item(root, "x"),
                 lambda: svc.soft_delete(root)):
        with pytest.raises(Invalid):
            call()


def test_replace_content_appends_a_version(svc):
    ids = build(svc)
    svc.replace_content(ids["rda"], b"RDA guidance, 2nd ed\n")
    assert svc.abs_path(ids["rda"]).read_bytes() == b"RDA guidance, 2nd ed\n"
    assert versions.count(svc.ctx, ids["rda"]) == 2


def test_identical_resave_still_records_a_version_but_no_new_blob(svc):
    ids = build(svc)
    before = svc.ctx.conn.execute("SELECT COUNT(*) n FROM blobs").fetchone()["n"]
    svc.replace_content(ids["rda"], b"RDA guidance\n")
    after = svc.ctx.conn.execute("SELECT COUNT(*) n FROM blobs").fetchone()["n"]
    assert after == before
    assert versions.count(svc.ctx, ids["rda"]) == 2


def test_replace_content_on_a_folder_refused(svc):
    ids = build(svc)
    with pytest.raises(Invalid):
        svc.replace_content(ids["docs"], b"x")


# ------------------------------------------------------- delete / restore ---
def test_soft_delete_cascades_and_clears_disk(svc):
    ids = build(svc)
    svc.soft_delete(ids["docs"])
    for key in ("docs", "manuals", "rda", "notes"):
        assert svc.get_item(ids[key])["status"] == "deleted"
    assert not (svc.cfg.workspace / "docs").exists()
    assert svc.list_children(ids["root"]) == [svc.get_item(ids["archive"])]
    assert_consistent(svc)


def test_deleted_content_survives_in_blobs(svc):
    ids = build(svc)
    digest = versions.current_hash(svc.ctx, ids["rda"])
    svc.soft_delete(ids["docs"])
    assert svc.ctx.blobs.read(digest) == b"RDA guidance\n"


def test_restore_brings_back_content(svc):
    ids = build(svc)
    svc.soft_delete(ids["docs"])
    svc.restore_item(ids["docs"])
    assert svc.get_item(ids["rda"])["status"] == "active"
    assert (svc.cfg.workspace / "docs/manuals/rda.txt").read_bytes() == b"RDA guidance\n"
    assert_consistent(svc)


def test_restore_does_not_resurrect_an_earlier_deletion(svc):
    """Deleting notes.md, then docs, then restoring docs must leave notes deleted."""
    ids = build(svc)
    svc.soft_delete(ids["notes"])
    svc.soft_delete(ids["docs"])
    svc.restore_item(ids["docs"])
    assert svc.get_item(ids["manuals"])["status"] == "active"
    assert svc.get_item(ids["notes"])["status"] == "deleted"
    assert_consistent(svc)


def test_restore_refused_while_the_parent_is_deleted(svc):
    ids = build(svc)
    svc.soft_delete(ids["docs"])
    with pytest.raises(Conflict):
        svc.restore_item(ids["rda"])


def test_restore_refused_when_the_name_was_taken(svc):
    ids = build(svc)
    svc.soft_delete(ids["notes"])
    svc.create_file(ids["docs"], "notes.md", b"replacement\n")
    with pytest.raises(Conflict):
        svc.restore_item(ids["notes"])


def test_a_deleted_name_can_be_reused(svc):
    """The unique sibling index is partial, so deleted rows do not block reuse."""
    ids = build(svc)
    svc.soft_delete(ids["notes"])
    fresh = svc.create_file(ids["docs"], "notes.md", b"fresh\n")
    assert fresh["id"] != ids["notes"]
    assert_consistent(svc)


def test_delete_is_idempotent(svc):
    ids = build(svc)
    svc.soft_delete(ids["notes"])
    svc.soft_delete(ids["notes"])
    assert svc.get_item(ids["notes"])["status"] == "deleted"


def test_delete_writes_a_tombstone_version(svc):
    ids = build(svc)
    svc.soft_delete(ids["rda"])
    latest = svc.get_history(ids["rda"])[0]
    assert latest["blob_hash"] is None and latest["note"] == "deleted"


# ------------------------------------------------------------- path safety --
def test_names_cannot_escape_the_workspace(svc):
    ids = build(svc)
    for bad in ("../escape", "..", "a/../../b"):
        with pytest.raises(Invalid):
            svc.create_folder(ids["docs"], bad)


def test_unicode_and_spaces_survive(svc):
    ids = build(svc)
    folder = svc.create_folder(ids["docs"], "مخطوطات ٢٠٢٤")
    item = svc.create_file(folder["id"], "قائمة الاقتناء.txt", "مرحبا".encode("utf-8"))
    assert svc.abs_path(item["id"]).read_bytes().decode("utf-8") == "مرحبا"
    assert_consistent(svc)


def test_deep_restructure_keeps_every_id(svc):
    """The exit test for P1: shuffle the tree, nothing loses identity."""
    ids = build(svc)
    before = {k: v for k, v in ids.items()}
    svc.move_item(ids["manuals"], ids["archive"])
    svc.rename_item(ids["archive"], "retired")
    svc.move_item(ids["notes"], ids["manuals"])
    svc.rename_item(ids["rda"], "rda-2024.txt")
    assert svc.get_item(before["rda"])["path"] == "retired/manuals/rda-2024.txt"
    assert svc.get_item(before["notes"])["path"] == "retired/manuals/notes.md"
    assert svc.abs_path(before["rda"]).read_bytes() == b"RDA guidance\n"
    assert_consistent(svc)
