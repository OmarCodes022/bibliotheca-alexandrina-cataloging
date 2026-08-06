"""The POSIX backend contract.

PosixBackend stands in for robocopy/icacls everywhere the pipelines are tested,
so if it drifts from the interface the whole suite is testing a fiction. These
tests pin the behaviour the import, sync and publish code is entitled to rely
on.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from ba.platform import posix
from ba.platform.base import AclDump, CopyResult, ProbeResult
from ba.platform.posix import DEFAULT_SDDL, SIDECAR, PosixBackend


@pytest.fixture
def fs() -> PosixBackend:
    return PosixBackend()


def relpaths(entries) -> list[str]:
    return [e.relpath for e in entries]


# ---- scan ------------------------------------------------------------------
def test_scan_lists_the_whole_tree_with_forward_slashes(fs, share):
    got = relpaths(fs.scan(share))
    assert "Acquisitions/2024/orders.csv" in got
    assert "Cataloging Manuals/rda.txt" in got
    assert all("\\" not in rel for rel in got)
    assert all(not rel.startswith("/") for rel in got)


def test_scan_returns_parents_before_children(fs, share):
    got = relpaths(fs.scan(share))
    seen: set[str] = set()
    for rel in got:
        if "/" in rel:
            parent = rel.rsplit("/", 1)[0]
            assert parent in seen, f"{rel} listed before its parent {parent}"
        seen.add(rel)


def test_scan_excludes_the_acl_sidecar(fs, share):
    assert SIDECAR not in relpaths(fs.scan(share))


def test_scan_flags_dirs_and_sizes(fs, share):
    by_rel = {e.relpath: e for e in fs.scan(share)}
    assert by_rel["Acquisitions"].is_dir
    entry = by_rel["readme.txt"]
    assert not entry.is_dir
    assert entry.size == (share / "readme.txt").stat().st_size
    assert entry.mtime.endswith("Z")


def test_scan_of_a_missing_root_is_empty(fs, tmp_path):
    assert fs.scan(tmp_path / "nope") == []


# ---- copy_tree -------------------------------------------------------------
def test_copy_tree_copies_content_and_sidecar(fs, share, tmp_path):
    dst = tmp_path / "workspace"
    result = fs.copy_tree(share, dst)
    assert isinstance(result, CopyResult) and result.ok
    assert result.files == len([e for e in fs.scan(share) if not e.is_dir])
    assert result.dirs == len([e for e in fs.scan(share) if e.is_dir])

    assert (dst / "readme.txt").read_text(encoding="utf-8") == "department share\n"
    assert (dst / "Acquisitions" / "2024" / "orders.csv").exists()
    assert (dst / SIDECAR).exists()
    assert json.loads((dst / SIDECAR).read_text(encoding="utf-8")) == json.loads(
        (share / SIDECAR).read_text(encoding="utf-8")
    )
    assert relpaths(fs.scan(dst)) == relpaths(fs.scan(share))


def test_copy_tree_reports_a_missing_source(fs, tmp_path):
    result = fs.copy_tree(tmp_path / "nope", tmp_path / "dst")
    assert not result.ok
    assert "missing" in result.detail


def test_copy_tree_mirror_removes_extras(fs, share, tmp_path):
    dst = tmp_path / "workspace"
    fs.copy_tree(share, dst)
    (dst / "stale.txt").write_text("left over", encoding="utf-8")
    (dst / "stale-dir" / "deep").mkdir(parents=True)
    (dst / "stale-dir" / "deep" / "x.txt").write_text("x", encoding="utf-8")
    (dst / "Acquisitions" / "orphan.md").write_text("x", encoding="utf-8")

    fs.copy_tree(share, dst, mirror=True)
    assert not (dst / "stale.txt").exists()
    assert not (dst / "stale-dir").exists()
    assert not (dst / "Acquisitions" / "orphan.md").exists()
    assert relpaths(fs.scan(dst)) == relpaths(fs.scan(share))


def test_copy_tree_without_mirror_keeps_extras(fs, share, tmp_path):
    dst = tmp_path / "workspace"
    fs.copy_tree(share, dst)
    (dst / "stale.txt").write_text("left over", encoding="utf-8")
    fs.copy_tree(share, dst)
    assert (dst / "stale.txt").exists()


def test_copy_file_creates_missing_parents(fs, share, tmp_path):
    dst = tmp_path / "a" / "b" / "readme.txt"
    fs.copy_file(share / "readme.txt", dst)
    assert dst.read_text(encoding="utf-8") == "department share\n"


# ---- reachable -------------------------------------------------------------
def test_reachable(fs, share, tmp_path):
    assert fs.reachable(share) is True
    assert fs.reachable(tmp_path / "not-there") is False
    assert fs.reachable(share / "readme.txt") is False    # a file is not a share


# ---- descriptors -----------------------------------------------------------
def test_save_acls_round_trips_through_the_dump_file(fs, share, tmp_path):
    dump_file = tmp_path / "acls.json"
    dump = fs.save_acls(share, dump_file)

    assert isinstance(dump, AclDump)
    assert set(dump.entries) == {""} | set(relpaths(fs.scan(share)))
    assert dump.get("") == DEFAULT_SDDL
    assert dump.get("Restricted").startswith("O:BAG:DUD:P(")
    assert dump.get("readme.txt") == DEFAULT_SDDL

    loaded = fs.load_acl_dump(dump_file)
    assert loaded.entries == dump.entries
    assert loaded.get("Restricted\\salaries.txt") == dump.get("Restricted/salaries.txt")
    assert loaded.get("/Restricted/") == dump.get("Restricted")


def test_load_acl_dump_of_a_missing_file_is_empty(fs, tmp_path):
    assert fs.load_acl_dump(tmp_path / "nope.json").entries == {}


def test_read_sddl_default_for_unrecorded_and_stored_for_recorded(fs, share):
    assert fs.read_sddl(share / "readme.txt") == DEFAULT_SDDL
    recorded = json.loads((share / SIDECAR).read_text(encoding="utf-8"))
    assert fs.read_sddl(share / "Restricted") == recorded["Restricted"]
    assert fs.read_sddl(share / "Restricted" / "salaries.txt") == recorded["Restricted/salaries.txt"]


def test_restore_acl_then_read_sddl_round_trips(fs, share):
    sddl = "O:BAG:DUD:P(A;OICI;FA;;;BA)(A;OICI;0x1200a9;;;S-1-5-21-99-7)"
    target = share / "Cataloging Manuals" / "rda.txt"
    fs.restore_acl(target, sddl)
    assert fs.read_sddl(target) == sddl
    # untouched neighbours keep what they had
    assert fs.read_sddl(share / "readme.txt") == DEFAULT_SDDL


def test_restore_acl_on_a_tree_with_no_sidecar_yet(fs, tmp_path):
    """Import restores descriptors onto a fresh copy, before any sidecar exists."""
    root = tmp_path / "fresh"
    root.mkdir()
    target = root / "a.txt"
    target.write_text("x", encoding="utf-8")
    fs.restore_acl(target, "O:BAG:DUD:P(A;;FA;;;BA)")
    assert fs.read_sddl(target) == "O:BAG:DUD:P(A;;FA;;;BA)"


def test_restore_acl_on_a_missing_path_raises(fs, share):
    with pytest.raises(FileNotFoundError):
        fs.restore_acl(share / "ghost.txt", DEFAULT_SDDL)


# ---- rights probe ----------------------------------------------------------
def probe_leftovers(root: Path) -> list[str]:
    return [p.name for p in root.iterdir() if p.name.startswith(".ba-probe")]


def test_probe_rights_succeeds_and_cleans_up(fs, share):
    before = json.loads((share / SIDECAR).read_text(encoding="utf-8"))
    result = fs.probe_rights(share)

    assert isinstance(result, ProbeResult)
    assert result.ok
    assert result.detail
    assert result.checked_at.endswith("Z")
    assert probe_leftovers(share) == [], "scrap file left on the share"
    after = json.loads((share / SIDECAR).read_text(encoding="utf-8"))
    assert after == before, "probe left a stray sidecar entry"


def test_probe_rights_reports_the_simulated_denial(fs, share):
    posix.PROBE_SHOULD_FAIL = True
    result = fs.probe_rights(share)
    assert not result.ok
    assert "WRITE_DAC" in result.detail
    assert probe_leftovers(share) == []


def test_probe_rights_fails_when_the_share_is_missing(fs, tmp_path):
    result = fs.probe_rights(tmp_path / "not-mounted")
    assert not result.ok
    assert "not reachable" in result.detail


def test_probe_result_to_dict(fs, share):
    assert fs.probe_rights(share).to_dict().keys() == {"ok", "detail", "checked_at"}


def test_backend_names_itself(fs):
    assert fs.name == "posix"
