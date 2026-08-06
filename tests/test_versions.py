"""Version history and restore.

History is append-only: a restore is a new version, never a rewrite, so the
losing side of any decision stays recoverable.
"""

from __future__ import annotations

import pytest

from ba.errors import Invalid, NotFound
from ba.service import versions


@pytest.fixture
def doc(svc):
    """A file with three content versions, oldest first."""
    root = svc.root()["id"]
    folder = svc.create_folder(root, "docs")["id"]
    item = svc.create_file(folder, "policy.txt", b"draft one\n", author="admin")["id"]
    svc.replace_content(item, b"draft two\n", author="admin")
    svc.replace_content(item, b"final\n", author="admin")
    return item


def test_history_is_newest_first_with_sizes(svc, doc):
    hist = svc.get_history(doc)
    assert len(hist) == 3
    assert [h["origin"] for h in hist] == ["workspace_edit"] * 3
    assert hist[0]["size"] == len(b"final\n")
    assert all(h["author"] == "admin" for h in hist)
    assert [h["id"] for h in hist] == sorted((h["id"] for h in hist), reverse=True)


def test_current_hash_tracks_the_latest_write(svc, doc):
    assert svc.ctx.blobs.read(versions.current_hash(svc.ctx, doc)) == b"final\n"


def test_restore_writes_a_new_version_rather_than_rewinding(svc, doc):
    oldest = svc.get_history(doc)[-1]
    svc.restore_version(oldest["id"], author="admin")
    assert svc.abs_path(doc).read_bytes() == b"draft one\n"
    hist = svc.get_history(doc)
    assert len(hist) == 4, "restore appends"
    assert hist[0]["origin"] == "restore"
    assert hist[0]["note"] == f"restored version {oldest['id']}"
    # The version we restored away from is still there.
    assert any(h["blob_hash"] == oldest["blob_hash"] for h in hist[1:])


def test_restore_is_itself_restorable(svc, doc):
    hist = svc.get_history(doc)
    svc.restore_version(hist[-1]["id"])
    svc.restore_version(hist[0]["id"])
    assert svc.abs_path(doc).read_bytes() == b"final\n"
    assert len(svc.get_history(doc)) == 5


def test_version_bytes_reads_any_point_in_history(svc, doc):
    hist = svc.get_history(doc)
    assert svc.version_bytes(hist[-1]["id"]) == b"draft one\n"
    assert svc.version_bytes(hist[1]["id"]) == b"draft two\n"


def test_unknown_version_raises(svc):
    with pytest.raises(NotFound):
        svc.restore_version(4242)


def test_a_tombstone_cannot_be_restored_as_content(svc, doc):
    svc.soft_delete(doc)
    tombstone = svc.get_history(doc)[0]
    assert tombstone["blob_hash"] is None
    with pytest.raises(Invalid):
        svc.restore_version(tombstone["id"])


def test_restoring_a_version_of_a_deleted_item_refused(svc, doc):
    live = svc.get_history(doc)[1]
    svc.soft_delete(doc)
    with pytest.raises(Invalid):
        svc.restore_version(live["id"])


def test_restore_after_undelete_recovers_old_content(svc, doc):
    """Delete, restore the item, then reach back into history."""
    oldest = svc.get_history(doc)[-1]
    svc.soft_delete(doc)
    svc.restore_item(doc)
    assert svc.abs_path(doc).read_bytes() == b"final\n", "undelete brings back latest content"
    svc.restore_version(oldest["id"])
    assert svc.abs_path(doc).read_bytes() == b"draft one\n"


def test_identical_content_reuses_one_blob_across_versions(svc, doc):
    svc.replace_content(doc, b"draft one\n")
    hashes = {h["blob_hash"] for h in svc.get_history(doc)}
    assert len(hashes) == 3, "four versions, three distinct contents"
    stored = svc.ctx.conn.execute("SELECT COUNT(*) n FROM blobs").fetchone()["n"]
    assert stored == 3


def test_unknown_origin_refused(svc, doc):
    with pytest.raises(Invalid):
        versions.add_version(svc.ctx, doc, None, "made_up_origin")


def test_versions_survive_a_move(svc, doc):
    """Identity is the key, so history does not care where the file lives."""
    root = svc.root()["id"]
    archive = svc.create_folder(root, "archive")["id"]
    svc.move_item(doc, archive)
    svc.rename_item(doc, "policy-2024.txt")
    hist = svc.get_history(doc)
    assert len(hist) == 3
    assert svc.version_bytes(hist[-1]["id"]) == b"draft one\n"
    svc.restore_version(hist[-1]["id"])
    assert (svc.cfg.workspace / "archive/policy-2024.txt").read_bytes() == b"draft one\n"


def test_reading_pruned_content_raises_cleanly(svc, doc):
    """A pruned blob must surface as a BAError, not a bare OSError from the disk."""
    oldest = svc.get_history(doc)[-1]
    svc.ctx.conn.execute(
        "UPDATE versions SET created_at = '2001-01-01T00:00:00Z' WHERE id = ?", (oldest["id"],)
    )
    assert svc.ctx.blobs.prune(30) == 1

    with pytest.raises(NotFound):
        svc.version_bytes(oldest["id"])
    with pytest.raises(NotFound):
        svc.restore_version(oldest["id"])
    # The version is still listed, flagged as no longer retained.
    row = next(h for h in svc.get_history(doc) if h["id"] == oldest["id"])
    assert row["pruned"] == 1


def test_get_version_is_reachable_from_the_facade(svc, doc):
    """Routes holding only a version id need to find their way back to the item."""
    v = svc.get_history(doc)[0]
    assert svc.get_version(v["id"])["item_id"] == doc
