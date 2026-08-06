"""Import pipeline: identity, blobs, sync base, and the rights probe."""

from __future__ import annotations

from pathlib import Path

import pytest

from ba.config import Config
from ba.errors import Blocked
from ba.platform import posix
from ba.service import Service, items

SHARE_DIRS = ["Acquisitions", "Acquisitions/2024", "Cataloging Manuals", "Restricted"]
SHARE_FILES = {
    "readme.txt": "department share\n",
    "Acquisitions/notes.md": "# Notes\n",
    "Acquisitions/2024/orders.csv": "id,title\n1,Book\n",
    "Cataloging Manuals/rda.txt": "RDA guidance\n",
    "Restricted/salaries.txt": "confidential\n",
}


def _service_for(tmp_path: Path, share: Path, name: str) -> Service:
    cfg = Config(root=tmp_path / name, share_path=str(share), backend="posix", sync_enabled=False)
    cfg.ensure_dirs()
    return Service.open(cfg)


def _count(svc, sql: str, *args) -> int:
    return svc.ctx.conn.execute(sql, args).fetchone()[0]


# ------------------------------------------------------------ tree shape -----
def test_import_creates_the_whole_tree(svc):
    summary = svc.import_share()

    assert summary["items"] == 9
    assert summary["dirs"] == 4
    assert summary["files"] == 5
    assert summary["bytes"] == sum(len(t) for t in SHARE_FILES.values())
    assert summary["share_path"] == str(svc.cfg.share)
    assert _count(svc, "SELECT COUNT(*) FROM items") == 10  # plus the root

    for rel in SHARE_DIRS:
        node = svc.find_by_path(rel)
        assert node and node["is_dir"] == 1
    for rel in SHARE_FILES:
        node = svc.find_by_path(rel)
        assert node and node["is_dir"] == 0

    parent = svc.find_by_path("Acquisitions")
    child = svc.find_by_path("Acquisitions/2024")
    grandchild = svc.find_by_path("Acquisitions/2024/orders.csv")
    assert child["parent_id"] == parent["id"]
    assert grandchild["parent_id"] == child["id"]
    assert svc.root()["id"] == parent["parent_id"]


def test_import_marks_it_imported(svc):
    assert svc.is_imported() is False
    svc.import_share()
    assert svc.is_imported() is True


def test_every_file_has_an_import_version_and_base(imported):
    for rel in SHARE_FILES:
        node = imported.find_by_path(rel)
        history = imported.get_history(node["id"])
        assert len(history) == 1
        assert history[0]["origin"] == "import"
        assert history[0]["blob_hash"]
        base = imported.ctx.conn.execute(
            "SELECT * FROM sync_base WHERE item_id = ?", (node["id"],)
        ).fetchone()
        assert base["base_relpath"] == rel
        assert base["base_hash"] == history[0]["blob_hash"]
        assert base["base_mtime"]
        assert base["base_is_dir"] == 0


def test_directories_get_a_base_row_without_a_hash(imported):
    for rel in SHARE_DIRS:
        node = imported.find_by_path(rel)
        base = imported.ctx.conn.execute(
            "SELECT * FROM sync_base WHERE item_id = ?", (node["id"],)
        ).fetchone()
        assert base["base_hash"] is None
        assert base["base_is_dir"] == 1
        assert base["base_relpath"] == rel


def test_root_gets_a_base_row(imported):
    base = imported.ctx.conn.execute(
        "SELECT * FROM sync_base WHERE item_id = ?", (imported.root()["id"],)
    ).fetchone()
    assert base is not None
    assert base["base_relpath"] == ""
    assert base["base_is_dir"] == 1


def test_cached_path_matches_derived_path(imported):
    ctx = imported.ctx
    rows = ctx.conn.execute("SELECT id, path FROM items").fetchall()
    assert rows
    for row in rows:
        assert items.derive_path(ctx, row["id"]) == row["path"]


# ---------------------------------------------------------------- blobs -----
def test_blobs_exist_on_disk_and_round_trip(imported):
    for rel, text in SHARE_FILES.items():
        node = imported.find_by_path(rel)
        version = imported.get_history(node["id"])[0]
        assert imported.ctx.blobs.path_for(version["blob_hash"]).exists()
        assert imported.version_bytes(version["id"]).decode("utf-8") == text
        assert (imported.cfg.workspace / rel).read_text(encoding="utf-8") == text


def test_identical_files_share_one_blob(tmp_path):
    share = tmp_path / "dup-share"
    (share / "a").mkdir(parents=True)
    (share / "b").mkdir(parents=True)
    (share / "a" / "policy.txt").write_text("same bytes\n", encoding="utf-8")
    (share / "b" / "policy-copy.txt").write_text("same bytes\n", encoding="utf-8")
    (share / "b" / "other.txt").write_text("different\n", encoding="utf-8")

    svc = _service_for(tmp_path, share, "dup-data")
    try:
        svc.import_share()
        first = svc.get_history(svc.find_by_path("a/policy.txt")["id"])[0]
        second = svc.get_history(svc.find_by_path("b/policy-copy.txt")["id"])[0]
        assert first["blob_hash"] == second["blob_hash"]
        assert _count(svc, "SELECT COUNT(*) FROM blobs") == 2
    finally:
        svc.close()


# --------------------------------------------------------------- refusals ----
def test_second_import_is_refused(imported):
    with pytest.raises(Blocked):
        imported.import_share()


def test_force_reimports_without_duplicating(imported):
    before = _count(imported, "SELECT COUNT(*) FROM items")

    summary = imported.import_share(force=True)

    assert summary["items"] == 9
    assert _count(imported, "SELECT COUNT(*) FROM items") == before
    assert _count(imported, "SELECT COUNT(*) FROM sync_base") == before
    assert _count(imported, "SELECT COUNT(*) FROM acl_records") == 10
    assert _count(imported, "SELECT COUNT(*) FROM versions") == 5  # old rows are gone
    reborn = imported.find_by_path("readme.txt")
    assert reborn is not None
    assert len(imported.get_history(reborn["id"])) == 1
    assert (imported.cfg.workspace / "readme.txt").read_text(encoding="utf-8") == \
        SHARE_FILES["readme.txt"]


def test_import_from_an_unreachable_share_is_refused(svc, tmp_path):
    with pytest.raises(Blocked):
        svc.import_share(share_path=str(tmp_path / "no-such-share"))
    assert svc.is_imported() is False


def test_import_into_a_dirty_workspace_is_refused(svc):
    (svc.cfg.workspace / "stray.txt").write_text("edited in Explorer\n", encoding="utf-8")
    with pytest.raises(Blocked):
        svc.import_share()


# ---------------------------------------------------------- rights probe -----
def test_probe_result_is_recorded(svc):
    assert svc.probe_status()["ok"] is None
    summary = svc.import_share()
    assert summary["probe"]["ok"] is True
    status = svc.probe_status()
    assert status["ok"] is True
    assert status["detail"] and status["checked_at"]


def test_import_survives_a_failed_probe(svc):
    posix.PROBE_SHOULD_FAIL = True
    summary = svc.import_share()

    assert summary["files"] == 5
    assert summary["probe"]["ok"] is False
    assert svc.probe_status()["ok"] is False
    assert "WRITE_DAC" in svc.probe_status()["detail"]
    assert svc.find_by_path("Restricted/salaries.txt") is not None


# ---------------------------------------------------------------- acls ------
def test_import_captures_descriptors(svc):
    summary = svc.import_share()
    assert summary["acls"] == 10  # every item plus the root
    assert summary["explicit_acls"] == 2
    assert svc.get_acl(svc.find_by_path("Restricted")["id"])["has_explicit"] == 1


# ------------------------------------------------------------- odd names -----
def test_unicode_and_spaces_survive_import(tmp_path):
    share = tmp_path / "odd-share"
    folder = share / "دليل الفهرسة" / "Old Records (2019)"
    folder.mkdir(parents=True)
    (folder / "ملف تجريبي.txt").write_text("مرحبا\n", encoding="utf-8")
    (share / "Cataloging Manuals").mkdir()
    (share / "Cataloging Manuals" / "notes v2 & drafts.txt").write_text("x\n", encoding="utf-8")

    svc = _service_for(tmp_path, share, "odd-data")
    try:
        svc.import_share()
        deep = svc.find_by_path("دليل الفهرسة/Old Records (2019)/ملف تجريبي.txt")
        assert deep is not None
        assert deep["name"] == "ملف تجريبي.txt"
        assert items.derive_path(svc.ctx, deep["id"]) == deep["path"]
        assert svc.version_bytes(svc.get_history(deep["id"])[0]["id"]) == "مرحبا\n".encode("utf-8")
        assert svc.find_by_path("Cataloging Manuals/notes v2 & drafts.txt") is not None
    finally:
        svc.close()
