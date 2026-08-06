"""Publish step 5: explicit descriptors, reapplied at the new share paths.

SPEC line 220 makes this the P3 exit test: a restructure is only safe if the
permissions travel with the items. The two failure modes that matter are
opposite in shape, so both are pinned here: a restricted item silently losing
its descriptor, and an inherited-only item silently gaining one it should have
inherited from its new home instead.
"""

from __future__ import annotations

import json
from pathlib import Path

from ba.platform import posix
from ba.service import publish

RESTRICTED_SDDL = "O:BAG:DUD:P(A;OICI;FA;;;BA)(A;OICI;0x1200a9;;;S-1-5-21-99-1)"
SALARIES_SDDL = "O:BAG:DUD:P(A;ID;FA;;;BA)(A;;0x1200a9;;;S-1-5-21-99-1)"


def sidecar(share: Path) -> dict[str, str]:
    """The posix backend's stand-in for NTFS descriptors, read raw."""
    return json.loads((share / posix.SIDECAR).read_text(encoding="utf-8"))


def publish_now(svc, **kw) -> dict:
    token = svc.diff_vs_share()["meta"]["confirm_token"]
    return svc.publish(confirm_token=token, **kw)


def move_restricted_under_acquisitions(svc, item_of) -> int:
    restricted = item_of("Restricted")
    svc.move_item(restricted["id"], item_of("Acquisitions")["id"])
    return restricted["id"]


# ------------------------------------------------------------- exit test ----
def test_an_explicit_descriptor_survives_the_move(imported, item_of, share):
    """P3 exit test: the exact SDDL is present at the item's new share path."""
    svc = imported
    move_restricted_under_acquisitions(svc, item_of)
    result = publish_now(svc)

    assert (share / "Acquisitions/Restricted/salaries.txt").read_text() == "confidential\n"
    assert svc.ctx.fs.read_sddl(share / "Acquisitions/Restricted") == RESTRICTED_SDDL
    assert svc.ctx.fs.read_sddl(share / "Acquisitions/Restricted/salaries.txt") == SALARIES_SDDL

    applied = {a["path"] for a in result["acls"]["applied"]}
    assert applied == {"Acquisitions/Restricted", "Acquisitions/Restricted/salaries.txt"}
    assert result["acls"]["skipped"] is False and result["acls"]["failed"] == []


def test_an_inherited_only_item_gets_no_descriptor(imported, item_of, share):
    """Inheriting naturally at the new location is the whole point of not writing."""
    svc = imported
    svc.move_item(item_of("Cataloging Manuals/rda.txt")["id"], item_of("Acquisitions")["id"])
    publish_now(svc)

    assert (share / "Acquisitions/rda.txt").exists()
    written = sidecar(share)
    assert "Acquisitions/rda.txt" not in written
    assert "Restricted" in written, "the explicit ones were still written"


# ------------------------------------------------------ the leak warning ----
def test_a_restricted_folder_moving_elsewhere_is_flagged(imported, item_of):
    svc = imported
    move_restricted_under_acquisitions(svc, item_of)
    diff = svc.diff_vs_share()

    entry = next(p for p in diff["permissions"] if p["path"] == "Acquisitions/Restricted")
    assert entry["from"] == "Restricted" and entry["kind"] == "move"
    assert entry["warning"] and "Acquisitions" in entry["warning"]
    assert "read" in entry["warning"]


def test_an_item_moving_inside_its_own_subtree_is_not_flagged(imported, item_of, share):
    """salaries.txt travels with Restricted: same folder, same permissions, no cry wolf."""
    svc = imported
    move_restricted_under_acquisitions(svc, item_of)
    diff = svc.diff_vs_share()

    salaries = next(p for p in diff["permissions"]
                    if p["path"] == "Acquisitions/Restricted/salaries.txt")
    assert salaries["kind"] == "move" and salaries["warning"] is None


def test_an_untouched_explicit_item_is_left_alone(imported, item_of, share):
    """Nothing moved it and nothing rewrote it, so its descriptor is not in play.

    Reapplying an identical descriptor to every explicit item on every publish
    would be thousands of icacls calls that change nothing, and a review screen
    full of rows the administrator did not cause.
    """
    svc = imported
    svc.replace_content(item_of("readme.txt")["id"], b"department share, revised\n")
    assert svc.diff_vs_share()["permissions"] == []

    result = publish_now(svc)
    assert result["acls"]["applied"] == []
    assert svc.ctx.fs.read_sddl(share / "Restricted") == RESTRICTED_SDDL


# --------------------------------------------------------- probe failure ----
def test_a_failed_rights_probe_skips_acls_but_still_publishes(imported, item_of, share):
    """Content must still reach colleagues; the permissions gap must be loud."""
    svc = imported
    posix.PROBE_SHOULD_FAIL = True
    assert svc.rights_probe()["ok"] is False

    move_restricted_under_acquisitions(svc, item_of)
    result = publish_now(svc)

    assert result["ok"] is True
    assert (share / "Acquisitions/Restricted/salaries.txt").read_text() == "confidential\n"
    assert result["acls"]["skipped"] is True and result["acls"]["applied"] == []
    assert "Acquisitions/Restricted" not in sidecar(share)

    warning = result["warnings"][0]
    assert "PERMISSIONS WERE NOT REAPPLIED" in warning
    assert "WRITE_DAC" in warning
    assert any("rights probe failed" in n for n in svc.diff_vs_share()["meta"]["notes"])


# -------------------------------------------------------------- rollback ----
def test_rollback_restores_the_snapshot_descriptors(imported, item_of, share):
    svc = imported
    before = sidecar(share)
    move_restricted_under_acquisitions(svc, item_of)
    result = publish_now(svc)
    assert svc.ctx.fs.read_sddl(share / "Acquisitions/Restricted") == RESTRICTED_SDDL

    rolled = svc.rollback(result["publish_id"], confirm=True)

    assert rolled["acls_restored"] > 0 and rolled["acl_failures"] == []
    assert not (share / "Acquisitions/Restricted").exists()
    assert svc.ctx.fs.read_sddl(share / "Restricted") == RESTRICTED_SDDL
    assert svc.ctx.fs.read_sddl(share / "Restricted/salaries.txt") == SALARIES_SDDL
    for rel, sddl in before.items():
        if rel:
            assert sidecar(share)[rel] == sddl


def test_the_snapshot_keeps_its_own_descriptor_dump(imported, item_of):
    svc = imported
    move_restricted_under_acquisitions(svc, item_of)
    result = publish_now(svc)

    dump = svc.ctx.fs.load_acl_dump(Path(result["snapshot"]["path"]) / publish.ACL_DUMP)
    assert dump.get("Restricted") == RESTRICTED_SDDL
    assert dump.get("Acquisitions/Restricted") is None, "the dump predates the move"
    assert result["snapshot"]["acl_entries"] > 0
