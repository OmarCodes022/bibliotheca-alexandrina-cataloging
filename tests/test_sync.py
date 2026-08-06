"""Sync: the SPEC state table, move detection, and conflict discipline.

Three promises are on trial here. Sync never writes to the share. Sync never
resolves a conflict by itself. Sync never loses an item's identity to a
share-side move. Everything else is bookkeeping.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from ba.blobs import EMPTY_HASH
from ba.db import now
from ba.errors import Blocked, Invalid, NotFound
from ba.service import sync, versions
from tests.conftest import read_ws, write_share_file
from tests.test_items import assert_consistent

MTIME_BUMP = 2  # seconds, comfortably past the 1 second stamp granularity


# ---------------------------------------------------------------- helpers ----
def share_edit(share: Path, relpath: str, text: str) -> Path:
    """A colleague edits the share.

    The mtime is pushed forward explicitly rather than by sleeping: file stamps
    have 1 second granularity, so two writes inside one second are otherwise
    indistinguishable and the test would be measuring the clock, not the code.
    """
    p = write_share_file(share, relpath, text)
    st = p.stat()
    os.utime(p, (st.st_atime + MTIME_BUMP, st.st_mtime + MTIME_BUMP))
    return p


def share_move(share: Path, src: str, dst: str) -> Path:
    target = share / dst
    target.parent.mkdir(parents=True, exist_ok=True)
    (share / src).rename(target)
    return target


def share_delete(share: Path, relpath: str) -> None:
    (share / relpath).unlink()


def base_of(svc, item_id: int) -> dict | None:
    row = svc.ctx.conn.execute(
        "SELECT * FROM sync_base WHERE item_id = ?", (int(item_id),)
    ).fetchone()
    return dict(row) if row else None


def count(svc, table: str) -> int:
    return svc.ctx.conn.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()["n"]


# --------------------------------------------------------------- fixtures ----
@pytest.fixture
def twins(share: Path, svc):
    """Two byte-identical files, so only the name can tell their moves apart."""
    write_share_file(share, "Acquisitions/alpha.txt", "identical bytes\n")
    write_share_file(share, "Acquisitions/beta.txt", "identical bytes\n")
    svc.import_share()
    return svc


@pytest.fixture
def conflicted(imported, share, item_of):
    """readme.txt edited on both sides, synced into one open both_modified row."""
    item = item_of("readme.txt")
    imported.replace_content(item["id"], b"workspace side\n")
    share_edit(share, "readme.txt", "share side\n")
    imported.sync()
    open_conflicts = imported.get_conflicts()
    assert len(open_conflicts) == 1
    return open_conflicts[0]


@pytest.fixture
def delete_vs_modify(imported, share, item_of):
    """The share dropped rda.txt while the workspace was editing it."""
    item = item_of("Cataloging Manuals/rda.txt")
    imported.replace_content(item["id"], b"RDA guidance, 2nd ed\n")
    share_delete(share, "Cataloging Manuals/rda.txt")
    imported.sync()
    c = imported.get_conflicts()[0]
    assert c["kind"] == "delete_vs_modify"
    return c


@pytest.fixture
def modify_vs_delete(imported, share, item_of):
    """The workspace deleted rda.txt while the share was editing it."""
    item = item_of("Cataloging Manuals/rda.txt")
    imported.soft_delete(item["id"])
    share_edit(share, "Cataloging Manuals/rda.txt", "RDA guidance, revised\n")
    imported.sync()
    c = imported.get_conflicts()[0]
    assert c["kind"] == "modify_vs_delete"
    return c


# ------------------------------------------------------------ state table ----
def test_unchanged_on_both_sides_does_nothing_twice(imported):
    """The regression that matters most: sync must be stable, not correct once."""
    before = (count(imported, "items"), count(imported, "versions"),
              count(imported, "sync_base"), count(imported, "blobs"))

    first = imported.sync()
    second = imported.sync()

    for result in (first, second):
        assert result["changes"] == 0
        assert result["conflicts"] == [] and result["skipped"] == []
        assert result["scanned"] == 9
    assert (count(imported, "items"), count(imported, "versions"),
            count(imported, "sync_base"), count(imported, "blobs")) == before
    assert imported.get_conflicts() == []
    assert_consistent(imported)


def test_a_share_edit_is_pulled_into_the_workspace(imported, share, item_of):
    item = item_of("readme.txt")
    share_edit(share, "readme.txt", "department share, revised\n")

    result = imported.sync()

    assert result["pulled"] == ["readme.txt"]
    assert read_ws(imported, "readme.txt") == "department share, revised\n"
    history = imported.get_history(item["id"])
    assert len(history) == 2 and history[0]["origin"] == "share_sync"
    assert imported.find_by_path("readme.txt")["id"] == item["id"], "identity is not reissued"
    assert base_of(imported, item["id"])["base_hash"] == history[0]["blob_hash"]
    assert imported.sync()["changes"] == 0


def test_a_workspace_only_change_is_left_alone_for_publish(imported, item_of):
    item = item_of("Acquisitions/notes.md")
    imported.replace_content(item["id"], b"# Notes, expanded\n")

    result = imported.sync()

    assert result["changes"] == 0 and result["conflicts"] == []
    assert read_ws(imported, "Acquisitions/notes.md") == "# Notes, expanded\n"
    assert len(imported.get_history(item["id"])) == 2, "sync appended nothing"


def test_both_modified_raises_exactly_one_conflict(imported, conflicted, share):
    assert conflicted["kind"] == "both_modified"
    assert conflicted["share_relpath"] == "readme.txt"
    assert conflicted["share_hash"] and conflicted["workspace_hash"]
    assert conflicted["share_hash"] != conflicted["workspace_hash"]
    assert read_ws(imported, "readme.txt") == "workspace side\n"
    assert (share / "readme.txt").read_text(encoding="utf-8") == "share side\n"
    assert len(imported.get_history(conflicted["item_id"])) == 2, "no side was applied"


def test_share_delete_against_a_workspace_edit_conflicts(imported, delete_vs_modify):
    item = imported.get_item(delete_vs_modify["item_id"])
    assert item["status"] == "active"
    assert read_ws(imported, "Cataloging Manuals/rda.txt") == "RDA guidance, 2nd ed\n"
    assert delete_vs_modify["share_hash"] is None
    assert delete_vs_modify["workspace_hash"]


def test_share_edit_against_a_workspace_delete_conflicts(imported, modify_vs_delete, share):
    item = imported.get_item(modify_vs_delete["item_id"])
    assert item["status"] == "deleted"
    assert modify_vs_delete["workspace_hash"] is None
    assert (share / "Cataloging Manuals/rda.txt").read_text(encoding="utf-8") == \
        "RDA guidance, revised\n"


def test_a_share_deletion_soft_deletes_in_the_workspace(imported, share, item_of):
    item = item_of("Cataloging Manuals/rda.txt")
    share_delete(share, "Cataloging Manuals/rda.txt")

    result = imported.sync()

    assert result["deleted"] == ["Cataloging Manuals/rda.txt"]
    assert imported.get_item(item["id"])["status"] == "deleted"
    assert not (imported.cfg.workspace / "Cataloging Manuals/rda.txt").exists()
    assert base_of(imported, item["id"]) is None
    assert imported.sync()["changes"] == 0
    assert_consistent(imported)


def test_a_new_file_on_the_share_becomes_a_new_item(imported, share):
    write_share_file(share, "Acquisitions/2025/plan.txt", "next year\n")

    result = imported.sync()

    assert set(result["added"]) == {"Acquisitions/2025", "Acquisitions/2025/plan.txt"}
    item = imported.find_by_path("Acquisitions/2025/plan.txt")
    assert read_ws(imported, "Acquisitions/2025/plan.txt") == "next year\n"
    history = imported.get_history(item["id"])
    assert len(history) == 1 and history[0]["origin"] == "share_sync"
    assert base_of(imported, item["id"])["base_hash"] == history[0]["blob_hash"]
    assert imported.sync()["changes"] == 0


def test_a_new_empty_folder_on_the_share_becomes_a_new_item(imported, share):
    (share / "Serials").mkdir()

    result = imported.sync()

    assert result["added"] == ["Serials"]
    node = imported.find_by_path("Serials")
    assert node["is_dir"] == 1 and (imported.cfg.workspace / "Serials").is_dir()
    assert base_of(imported, node["id"])["base_is_dir"] == 1
    assert imported.sync()["changes"] == 0


def test_a_brand_new_nested_chain_is_created_parents_first(imported, share):
    write_share_file(share, "Archive/2019/Q1/scan.txt", "scanned\n")

    imported.sync()

    leaf = imported.find_by_path("Archive/2019/Q1/scan.txt")
    assert [a["name"] for a in imported.ancestors(leaf["id"])] == ["", "Archive", "2019", "Q1"]
    assert read_ws(imported, "Archive/2019/Q1/scan.txt") == "scanned\n"
    assert imported.sync()["changes"] == 0
    assert_consistent(imported)


# --------------------------------------------------------- move detection ----
def test_a_share_move_preserves_identity_acl_history_and_links(imported, share, item_of):
    item = item_of("Restricted/salaries.txt")
    source = item_of("readme.txt")
    imported.ctx.conn.execute(
        "INSERT INTO links(source_item, target_item, anchor_text, updated_at) VALUES(?,?,?,?)",
        (source["id"], item["id"], "salaries", now()),
    )
    acl_before = imported.get_acl(item["id"])
    share_move(share, "Restricted/salaries.txt", "Archive/salaries.txt")

    result = imported.sync()

    assert result["moved"] == ["Restricted/salaries.txt -> Archive/salaries.txt"]
    assert imported.get_item(item["id"])["path"] == "Archive/salaries.txt"
    assert read_ws(imported, "Archive/salaries.txt") == "confidential\n"
    assert not (imported.cfg.workspace / "Restricted/salaries.txt").exists()
    assert imported.get_acl(item["id"]) == acl_before
    assert len(imported.get_history(item["id"])) == 1, "a move is not a content change"
    inbound = imported.ctx.conn.execute(
        "SELECT * FROM links WHERE target_item = ?", (item["id"],)
    ).fetchall()
    assert len(inbound) == 1 and inbound[0]["anchor_text"] == "salaries"
    assert base_of(imported, item["id"])["base_relpath"] == "Archive/salaries.txt"
    assert imported.sync()["changes"] == 0
    assert_consistent(imported)


def test_a_share_rename_in_place_is_a_move_not_delete_plus_add(imported, share, item_of):
    item = item_of("Cataloging Manuals/rda.txt")
    share_move(share, "Cataloging Manuals/rda.txt", "Cataloging Manuals/rda-2024.txt")

    result = imported.sync()

    assert result["moved"] and not result["added"] and not result["deleted"]
    assert imported.get_item(item["id"])["path"] == "Cataloging Manuals/rda-2024.txt"
    assert len(imported.get_history(item["id"])) == 1
    assert not (imported.cfg.workspace / "Cataloging Manuals/rda.txt").exists()
    assert_consistent(imported)


def test_a_move_into_a_folder_the_workspace_has_never_seen(imported, share, item_of):
    item = item_of("readme.txt")
    share_move(share, "readme.txt", "Archive/2019/readme.txt")

    imported.sync()

    assert imported.get_item(item["id"])["path"] == "Archive/2019/readme.txt"
    parent = imported.find_by_path("Archive/2019")
    assert parent["is_dir"] == 1
    assert imported.get_item(item["id"])["parent_id"] == parent["id"]
    assert base_of(imported, parent["id"])["base_is_dir"] == 1
    assert imported.sync()["changes"] == 0
    assert_consistent(imported)


def test_identical_content_moves_do_not_cross_over(twins, share):
    """Same bytes, different folders: the name tiebreak has to pair them straight."""
    alpha = twins.find_by_path("Acquisitions/alpha.txt")["id"]
    beta = twins.find_by_path("Acquisitions/beta.txt")["id"]
    share_move(share, "Acquisitions/alpha.txt", "Cataloging Manuals/alpha.txt")
    share_move(share, "Acquisitions/beta.txt", "Restricted/beta.txt")

    twins.sync()

    assert twins.get_item(alpha)["path"] == "Cataloging Manuals/alpha.txt"
    assert twins.get_item(beta)["path"] == "Restricted/beta.txt"
    assert twins.sync()["changes"] == 0
    assert_consistent(twins)


def test_identical_content_one_moved_one_deleted(twins, share):
    """alpha is gone and beta moved. Pairing beta's add with alpha's delete would
    hand beta's history and links to alpha and quietly drop beta instead."""
    alpha = twins.find_by_path("Acquisitions/alpha.txt")["id"]
    beta = twins.find_by_path("Acquisitions/beta.txt")["id"]
    share_delete(share, "Acquisitions/alpha.txt")
    share_move(share, "Acquisitions/beta.txt", "Archive/beta.txt")

    twins.sync()

    assert twins.get_item(beta)["path"] == "Archive/beta.txt"
    assert twins.get_item(beta)["status"] == "active"
    assert twins.get_item(alpha)["status"] == "deleted"
    assert base_of(twins, alpha) is None
    assert_consistent(twins)


def test_content_change_plus_move_is_an_unmatched_delete_and_add(imported, share, item_of):
    """No hash can pair these, so identity is not guessed. The old item is
    deleted and a new one adopted, and neither side's bytes are lost."""
    old = item_of("Cataloging Manuals/rda.txt")
    share_delete(share, "Cataloging Manuals/rda.txt")
    write_share_file(share, "Archive/rda.txt", "RDA guidance, rewritten\n")

    result = imported.sync()

    assert result["moved"] == []
    assert "Cataloging Manuals/rda.txt" in result["deleted"]
    assert "Archive/rda.txt" in result["added"]
    assert imported.get_item(old["id"])["status"] == "deleted"
    fresh = imported.find_by_path("Archive/rda.txt")
    assert fresh["id"] != old["id"]
    assert read_ws(imported, "Archive/rda.txt") == "RDA guidance, rewritten\n"
    assert imported.version_bytes(imported.get_history(old["id"])[-1]["id"]) == b"RDA guidance\n"
    assert_consistent(imported)


def test_a_share_move_does_not_relocate_a_pending_workspace_edit(imported, share, item_of):
    """Identity must not be dragged to a new path while the workspace holds an
    unpublished change: the edit stays exactly where the administrator left it."""
    item = item_of("Cataloging Manuals/rda.txt")
    imported.replace_content(item["id"], b"RDA guidance, 2nd ed\n")
    share_move(share, "Cataloging Manuals/rda.txt", "Archive/rda.txt")

    imported.sync()

    assert imported.get_item(item["id"])["path"] == "Cataloging Manuals/rda.txt"
    assert read_ws(imported, "Cataloging Manuals/rda.txt") == "RDA guidance, 2nd ed\n"
    assert len(imported.get_history(item["id"])) == 2, "no version was appended"
    assert base_of(imported, item["id"])["base_relpath"] == "Archive/rda.txt"
    assert imported.sync()["changes"] == 0
    assert_consistent(imported)


def test_a_whole_folder_move_keeps_every_file_id(imported, share, item_of):
    notes = item_of("Acquisitions/notes.md")["id"]
    orders = item_of("Acquisitions/2024/orders.csv")["id"]
    share_move(share, "Acquisitions", "Archive/Acquisitions")

    imported.sync()

    assert imported.get_item(notes)["path"] == "Archive/Acquisitions/notes.md"
    assert imported.get_item(orders)["path"] == "Archive/Acquisitions/2024/orders.csv"
    assert read_ws(imported, "Archive/Acquisitions/2024/orders.csv") == "id,title\n1,Book\n"
    assert not (imported.cfg.workspace / "Acquisitions").exists()
    assert imported.sync()["changes"] == 0
    assert_consistent(imported)


# ---------------------------------------------------- conflict discipline ----
def test_no_conflict_kind_touches_either_side(imported, share, item_of):
    """One pass producing all three kinds at once. Nothing is applied anywhere."""
    both = item_of("readme.txt")
    del_mod = item_of("Cataloging Manuals/rda.txt")
    mod_del = item_of("Restricted/salaries.txt")
    imported.replace_content(both["id"], b"workspace side\n")
    share_edit(share, "readme.txt", "share side\n")
    imported.replace_content(del_mod["id"], b"RDA guidance, 2nd ed\n")
    share_delete(share, "Cataloging Manuals/rda.txt")
    imported.soft_delete(mod_del["id"])
    share_edit(share, "Restricted/salaries.txt", "confidential, revised\n")

    imported.sync()

    assert {c["kind"] for c in imported.get_conflicts()} == \
        {"both_modified", "delete_vs_modify", "modify_vs_delete"}
    assert read_ws(imported, "readme.txt") == "workspace side\n"
    assert read_ws(imported, "Cataloging Manuals/rda.txt") == "RDA guidance, 2nd ed\n"
    assert not (imported.cfg.workspace / "Restricted/salaries.txt").exists()
    assert (share / "readme.txt").read_text(encoding="utf-8") == "share side\n"
    assert not (share / "Cataloging Manuals/rda.txt").exists()
    assert (share / "Restricted/salaries.txt").read_text(encoding="utf-8") == \
        "confidential, revised\n"


def test_a_conflicted_item_freezes_while_the_rest_keeps_syncing(imported, conflicted, share):
    share_edit(share, "readme.txt", "share side, again\n")
    share_edit(share, "Cataloging Manuals/rda.txt", "RDA guidance, revised\n")

    result = imported.sync()

    assert result["skipped"] == ["readme.txt"]
    assert read_ws(imported, "readme.txt") == "workspace side\n"
    assert result["pulled"] == ["Cataloging Manuals/rda.txt"]
    assert read_ws(imported, "Cataloging Manuals/rda.txt") == "RDA guidance, revised\n"


def test_repeated_syncs_do_not_duplicate_a_conflict(imported, conflicted):
    imported.sync()
    imported.sync()

    assert len(imported.get_conflicts()) == 1
    assert count(imported, "conflicts") == 1


def test_resolve_kept_share_pulls_and_leaves_the_loser_restorable(imported, conflicted):
    item_id = conflicted["item_id"]
    losing = next(v for v in imported.get_history(item_id) if v["origin"] == "workspace_edit")

    imported.resolve_conflict(conflicted["id"], "kept_share")

    assert read_ws(imported, "readme.txt") == "share side\n"
    assert imported.get_history(item_id)[0]["origin"] == "conflict_resolution"
    assert imported.get_conflicts() == []
    assert imported.sync()["changes"] == 0
    imported.restore_version(losing["id"])
    assert read_ws(imported, "readme.txt") == "workspace side\n"


def test_resolve_kept_workspace_keeps_our_bytes_and_logs_theirs(imported, conflicted):
    item_id = conflicted["item_id"]

    imported.resolve_conflict(conflicted["id"], "kept_workspace")

    assert read_ws(imported, "readme.txt") == "workspace side\n"
    assert conflicted["share_hash"] in [v["blob_hash"] for v in imported.get_history(item_id)]
    # Base now holds the share's bytes while the workspace holds ours, which is
    # exactly the "changed in the workspace" row: publish will overwrite there.
    assert base_of(imported, item_id)["base_hash"] == conflicted["share_hash"]
    assert versions.current_hash(imported.ctx, item_id) == conflicted["workspace_hash"]
    assert imported.sync()["changes"] == 0
    assert read_ws(imported, "readme.txt") == "workspace side\n"


def test_delete_vs_modify_kept_share_honours_the_deletion(imported, delete_vs_modify):
    """Keeping the share side means accepting the removal: the item goes away in
    the workspace and its base row with it, while our edit stays in history."""
    item_id = delete_vs_modify["item_id"]

    imported.resolve_conflict(delete_vs_modify["id"], "kept_share")

    assert imported.get_item(item_id)["status"] == "deleted"
    assert not (imported.cfg.workspace / "Cataloging Manuals/rda.txt").exists()
    assert base_of(imported, item_id) is None
    assert delete_vs_modify["workspace_hash"] in \
        [v["blob_hash"] for v in imported.get_history(item_id)]
    assert imported.sync()["changes"] == 0


def test_delete_vs_modify_kept_workspace_keeps_the_file_for_republishing(
        imported, delete_vs_modify):
    """Our edit stands. With no base row the item reads exactly like a file the
    workspace created, which is what publish needs to put it back on the share.
    The resolved conflict must not come straight back on the next pass."""
    item_id = delete_vs_modify["item_id"]

    imported.resolve_conflict(delete_vs_modify["id"], "kept_workspace")

    assert imported.get_item(item_id)["status"] == "active"
    assert read_ws(imported, "Cataloging Manuals/rda.txt") == "RDA guidance, 2nd ed\n"
    assert base_of(imported, item_id) is None
    assert imported.sync()["changes"] == 0
    assert imported.get_conflicts() == []


def test_modify_vs_delete_kept_share_brings_the_item_back(imported, modify_vs_delete):
    """The share's edit wins, so the deleted item is restored and takes the
    share's bytes; our deletion survives as the tombstone already in history."""
    item_id = modify_vs_delete["item_id"]

    imported.resolve_conflict(modify_vs_delete["id"], "kept_share")

    assert imported.get_item(item_id)["status"] == "active"
    assert read_ws(imported, "Cataloging Manuals/rda.txt") == "RDA guidance, revised\n"
    assert imported.get_history(item_id)[0]["origin"] == "conflict_resolution"
    assert imported.sync()["changes"] == 0


def test_modify_vs_delete_kept_workspace_leaves_it_deleted(imported, modify_vs_delete, share):
    """Our deletion stands: the item stays deleted and off disk, the share's
    losing version is still recorded, and the share itself is untouched."""
    item_id = modify_vs_delete["item_id"]

    imported.resolve_conflict(modify_vs_delete["id"], "kept_workspace")

    assert imported.get_item(item_id)["status"] == "deleted"
    assert not (imported.cfg.workspace / "Cataloging Manuals/rda.txt").exists()
    assert modify_vs_delete["share_hash"] in \
        [v["blob_hash"] for v in imported.get_history(item_id)]
    assert (share / "Cataloging Manuals/rda.txt").read_text(encoding="utf-8") == \
        "RDA guidance, revised\n"
    assert imported.sync()["changes"] == 0
    assert imported.get_conflicts() == []


def test_resolving_twice_is_refused(imported, conflicted):
    imported.resolve_conflict(conflicted["id"], "kept_share")
    with pytest.raises(Invalid):
        imported.resolve_conflict(conflicted["id"], "kept_workspace")


def test_an_unknown_resolution_is_refused(imported, conflicted):
    with pytest.raises(Invalid):
        imported.resolve_conflict(conflicted["id"], "kept_everything")
    assert imported.get_conflicts()[0]["resolved_at"] is None


def test_an_unknown_conflict_id_is_not_found(imported):
    with pytest.raises(NotFound):
        imported.resolve_conflict(4242, "kept_share")
    with pytest.raises(NotFound):
        sync.get_conflict(imported.ctx, 4242)


def test_conflict_side_bytes_serves_both_sides(imported, conflicted):
    assert sync.conflict_side_bytes(imported.ctx, conflicted["id"], "share") == b"share side\n"
    assert sync.conflict_side_bytes(imported.ctx, conflicted["id"], "workspace") == \
        b"workspace side\n"


# ------------------------------------------------------- status and plans ----
def test_status_reports_the_last_run_conflicts_and_reachability(imported, conflicted, tmp_path):
    st = imported.sync_status()

    assert st["last_run"]["ok"] == 1
    assert st["last_run"]["summary"]["conflicts"] == ["both_modified: readme.txt"]
    assert st["open_conflicts"] == 1
    assert st["share_reachable"] is True
    assert st["interval_minutes"] == imported.cfg.sync_interval_minutes

    imported.cfg.share_path = str(tmp_path / "vanished")
    assert imported.sync_status()["share_reachable"] is False


def test_an_unreachable_share_blocks_and_records_a_failed_run(imported, tmp_path):
    imported.cfg.share_path = str(tmp_path / "vanished")
    before = count(imported, "sync_runs")

    with pytest.raises(Blocked):
        imported.sync()

    assert count(imported, "sync_runs") == before + 1
    row = imported.ctx.conn.execute("SELECT * FROM sync_runs ORDER BY id DESC LIMIT 1").fetchone()
    assert row["ok"] == 0 and "not reachable" in row["error"]


def test_a_dry_run_reports_a_plan_and_changes_nothing(imported, share):
    share_edit(share, "readme.txt", "share side\n")
    write_share_file(share, "Serials/issues.txt", "issue 1\n")
    before = (count(imported, "versions"), count(imported, "sync_runs"),
              count(imported, "conflicts"), count(imported, "items"))

    result = imported.sync(dry_run=True)

    assert result["dry_run"] is True
    assert [p["relpath"] for p in result["plan"]["pulls"]] == ["readme.txt"]
    assert [a["relpath"] for a in result["plan"]["adds"]] == ["Serials", "Serials/issues.txt"]
    assert read_ws(imported, "readme.txt") == "department share\n"
    assert not (imported.cfg.workspace / "Serials").exists()
    assert (count(imported, "versions"), count(imported, "sync_runs"),
            count(imported, "conflicts"), count(imported, "items")) == before


# ------------------------------------------------------------- odd inputs ----
def test_a_same_second_share_edit_of_the_same_size_is_detected(imported, share):
    """Stamps have 1 second granularity, so mtime plus size cannot prove a file
    is unchanged: an overwrite of equal length inside one second looks identical.
    Only the content hash can answer, and sync has to ask it."""
    p = share / "readme.txt"
    st = p.stat()
    p.write_text("DEPARTMENT SHARE\n", encoding="utf-8")  # same byte count
    os.utime(p, (st.st_atime, st.st_mtime))

    result = imported.sync()

    assert result["pulled"] == ["readme.txt"]
    assert read_ws(imported, "readme.txt") == "DEPARTMENT SHARE\n"


def test_unicode_and_spaced_names_survive_a_pull_and_a_move(imported, share):
    rel = "دليل الفهرسة/قائمة الاقتناء ٢٠٢٤.txt"
    write_share_file(share, rel, "مرحبا\n")
    imported.sync()
    item = imported.find_by_path(rel)
    assert read_ws(imported, rel) == "مرحبا\n"

    share_edit(share, rel, "مرحبا بالعالم\n")
    imported.sync()
    assert read_ws(imported, rel) == "مرحبا بالعالم\n"

    moved = "Cataloging Manuals/قائمة الاقتناء ٢٠٢٤.txt"
    share_move(share, rel, moved)
    imported.sync()
    assert imported.get_item(item["id"])["path"] == moved
    assert read_ws(imported, moved) == "مرحبا بالعالم\n"
    assert_consistent(imported)


def test_an_empty_file_on_the_share_imports_and_then_syncs(imported, share):
    write_share_file(share, "Acquisitions/placeholder.txt", "")

    imported.sync()

    item = imported.find_by_path("Acquisitions/placeholder.txt")
    assert (imported.cfg.workspace / "Acquisitions/placeholder.txt").read_bytes() == b""
    assert imported.get_history(item["id"])[0]["blob_hash"] == EMPTY_HASH
    assert imported.sync()["changes"] == 0

    share_edit(share, "Acquisitions/placeholder.txt", "no longer empty\n")
    assert imported.sync()["pulled"] == ["Acquisitions/placeholder.txt"]


# ---- add vs add ------------------------------------------------------------
def test_a_path_created_on_both_sides_conflicts_rather_than_overwriting(imported, share):
    """An unpublished workspace file must not be silently replaced by a colleague's.

    Neither side has ever published this path, so there is no base to compare
    against and no basis for picking a winner. The schema reserves `add_vs_add`
    for exactly this.
    """
    acq = imported.find_by_path("Acquisitions")
    mine = imported.create_file(acq["id"], "draft.txt", b"my unpublished draft\n")
    (share / "Acquisitions" / "draft.txt").write_text("colleague's file\n", encoding="utf-8")

    result = imported.sync()

    assert any("add_vs_add" in c for c in result["conflicts"])
    assert result["added"] == []
    ws = imported.cfg.workspace / "Acquisitions/draft.txt"
    assert ws.read_bytes() == b"my unpublished draft\n", "workspace work survived"
    assert (share / "Acquisitions" / "draft.txt").read_text() == "colleague's file\n"

    conflict = next(c for c in imported.get_conflicts() if c["kind"] == "add_vs_add")
    assert conflict["item_id"] == mine["id"]


def test_add_vs_add_with_identical_content_is_not_a_conflict(imported, share):
    """Both sides invented the same bytes, so there is nothing to decide."""
    acq = imported.find_by_path("Acquisitions")
    imported.create_file(acq["id"], "same.txt", b"identical\n")
    (share / "Acquisitions" / "same.txt").write_text("identical\n", encoding="utf-8")

    imported.sync()

    assert imported.get_conflicts() == []
    assert imported.sync()["changes"] == 0, "and it settles, rather than recurring"


def test_add_vs_add_resolves_both_ways(imported, share):
    acq = imported.find_by_path("Acquisitions")
    item = imported.create_file(acq["id"], "draft.txt", b"mine\n")
    (share / "Acquisitions" / "draft.txt").write_text("theirs\n", encoding="utf-8")
    imported.sync()

    conflict = imported.get_conflicts()[0]
    imported.resolve_conflict(conflict["id"], "kept_share")
    assert (imported.cfg.workspace / "Acquisitions/draft.txt").read_bytes() == b"theirs\n"
    assert imported.get_conflicts() == []
    # The losing side stays recoverable.
    assert any(imported.version_bytes(v["id"]) == b"mine\n"
               for v in imported.get_history(item["id"]) if v["blob_hash"])


def test_a_published_nav_page_index_is_not_adopted_back_into_the_workspace(imported, share):
    """Publish writes index.html onto the share; sync must not pull it back.

    Otherwise publish output loops into the workspace as a hand-editable file
    that the administrator never created.
    """
    manuals = imported.find_by_path("Cataloging Manuals")
    imported.set_nav_page("guide", "Guide", "# Guide\n", publish_to=manuals["id"])
    (share / "Cataloging Manuals" / "index.html").write_text(
        "<!doctype html><html><body>generated</body></html>", encoding="utf-8"
    )

    result = imported.sync()

    assert result["added"] == []
    assert imported.find_by_path("Cataloging Manuals/index.html") is None
    assert not (imported.cfg.workspace / "Cataloging Manuals/index.html").exists()
    assert imported.sync()["changes"] == 0, "and it stays quiet on later passes"


def test_an_index_html_in_an_unpublished_folder_is_still_adopted(imported, share):
    """The exemption is scoped to folders a nav page actually publishes into."""
    (share / "Acquisitions" / "index.html").write_text("<p>hand written</p>", encoding="utf-8")

    result = imported.sync()

    assert result["added"] == ["Acquisitions/index.html"]
    assert imported.find_by_path("Acquisitions/index.html") is not None
