"""SDDL inspection and the ACL records import writes."""

from __future__ import annotations

import pytest

from ba import acl
from ba.errors import Invalid, NotFound
from ba.service import acls

INHERITED = "O:BAG:DUD:AI(A;OICIID;FA;;;BA)(A;OICIID;0x1200a9;;;BU)"
PROTECTED = "O:BAG:DUD:P(A;OICI;FA;;;BA)(A;OICI;0x1200a9;;;S-1-5-21-99-1)"
PROTECTED_INHERITED_ACES = "O:BAG:DUD:P(A;OICIID;FA;;;BA)"
MIXED = "O:BAG:DUD:AI(A;OICIID;FA;;;BA)(A;;0x1200a9;;;S-1-5-21-99-7)"


# ------------------------------------------------------------- parsing ------
def test_inherited_only_is_not_explicit():
    info = acl.parse_dacl(INHERITED)
    assert info.protected is False
    assert info.ace_count == 2
    assert info.explicit_aces == ()
    assert acl.has_explicit(INHERITED) is False


def test_protected_dacl_is_explicit():
    info = acl.parse_dacl(PROTECTED)
    assert info.protected is True
    assert len(info.explicit_aces) == 2
    assert acl.has_explicit(PROTECTED) is True


def test_protected_counts_even_when_every_ace_is_inherited():
    info = acl.parse_dacl(PROTECTED_INHERITED_ACES)
    assert info.explicit_aces == ()
    assert info.has_explicit is True


def test_mixed_dacl_is_explicit_through_its_one_direct_ace():
    info = acl.parse_dacl(MIXED)
    assert info.protected is False
    assert len(info.aces) == 2
    assert len(info.explicit_aces) == 1
    assert acl.has_explicit(MIXED) is True


def test_split_sections_ignores_markers_inside_ace_bodies():
    sections = acl.split_sections(PROTECTED)
    assert sections["O"] == "BA"
    assert sections["G"] == "DU"
    assert sections["D"].startswith("P(")


def test_summarize():
    assert acl.summarize(INHERITED) == "2 ACEs"
    assert acl.summarize(PROTECTED) == "2 ACEs, inheritance broken, 2 explicit"
    assert acl.summarize(MIXED) == "2 ACEs, 1 explicit"
    assert acl.summarize("O:BAG:DUD:P(A;OICI;FA;;;BA)") == "1 ACE, inheritance broken, 1 explicit"


def test_trustees_names_only_explicit_aces():
    assert acl.trustees(MIXED) == ["S-1-5-21-99-7"]
    assert acl.trustees(PROTECTED) == ["BA", "S-1-5-21-99-1"]
    assert acl.trustees(INHERITED) == []


@pytest.mark.parametrize("junk", ["", "   ", "not a descriptor", "D:", "((((", "O:BA"])
def test_garbage_sddl_parses_to_nothing(junk):
    info = acl.parse_dacl(junk)
    assert info.ace_count == 0
    assert info.has_explicit is False
    assert acl.summarize(junk) == "no DACL"
    assert acl.trustees(junk) == []


# ------------------------------------------------------- records on items ----
def test_get_acl_after_import(imported, item_of):
    record = acls.get_acl(imported.ctx, item_of("readme.txt")["id"])
    assert record["sddl"]
    assert record["has_explicit"] == 0
    assert record["captured_at"]
    assert record["summary"] == "2 ACEs"


def test_root_gets_a_record(imported):
    assert acls.get_acl(imported.ctx, imported.root()["id"]) is not None


def test_restricted_is_explicit_and_manuals_is_not(imported, item_of):
    ctx = imported.ctx
    assert acls.get_acl(ctx, item_of("Restricted")["id"])["has_explicit"] == 1
    assert acls.get_acl(ctx, item_of("Restricted/salaries.txt")["id"])["has_explicit"] == 1
    assert acls.get_acl(ctx, item_of("Cataloging Manuals")["id"])["has_explicit"] == 0
    assert acls.get_acl(ctx, item_of("Cataloging Manuals/rda.txt")["id"])["has_explicit"] == 0


def test_explicit_items_lists_exactly_the_explicit_ones(imported):
    paths = [r["path"] for r in acls.explicit_items(imported.ctx)]
    assert paths == ["Restricted", "Restricted/salaries.txt"]


def test_explicit_items_carries_the_diff_details(imported):
    record = acls.explicit_items(imported.ctx)[0]
    assert record["sddl"] == "O:BAG:DUD:P(A;OICI;FA;;;BA)(A;OICI;0x1200a9;;;S-1-5-21-99-1)"
    assert "inheritance broken" in record["summary"]
    assert "S-1-5-21-99-1" in record["trustees"]


def test_get_acl_is_none_for_an_item_without_one(imported):
    node = imported.create_folder(imported.root()["id"], "New Folder")
    assert acls.get_acl(imported.ctx, node["id"]) is None


def test_set_acl_updates_the_row_and_recomputes_explicit(imported, item_of):
    ctx = imported.ctx
    manuals = item_of("Cataloging Manuals")
    before = acls.get_acl(ctx, manuals["id"])["captured_at"]

    record = acls.set_acl(ctx, manuals["id"], PROTECTED)

    assert record["sddl"] == PROTECTED
    assert record["has_explicit"] == 1
    assert record["captured_at"] >= before
    assert acls.get_acl(ctx, manuals["id"])["has_explicit"] == 1
    assert "Cataloging Manuals" in [r["path"] for r in acls.explicit_items(ctx)]


def test_set_acl_back_to_inherited_clears_explicit(imported, item_of):
    ctx = imported.ctx
    restricted = item_of("Restricted")
    acls.set_acl(ctx, restricted["id"], INHERITED)
    assert acls.get_acl(ctx, restricted["id"])["has_explicit"] == 0
    assert [r["path"] for r in acls.explicit_items(ctx)] == ["Restricted/salaries.txt"]


def test_set_acl_refuses_empty_and_unknown_items(imported, item_of):
    ctx = imported.ctx
    with pytest.raises(Invalid):
        acls.set_acl(ctx, item_of("readme.txt")["id"], "  ")
    with pytest.raises(NotFound):
        acls.set_acl(ctx, 99999, PROTECTED)
