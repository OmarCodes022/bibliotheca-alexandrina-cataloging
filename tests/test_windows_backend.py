"""Windows backend helpers, pinned against real output from the target host.

The POSIX stand-in cannot reproduce icacls' own conventions, so these tests
use output captured from the real machine (Windows Server 2019 build 17763,
the BA departmental file server). Everything here is pure string and path
handling, so it runs on any platform.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from ba.platform.windows import (
    _parse_robocopy_summary,
    _relative_key,
    long_path,
)
from ba.platform.windows import WindowsBackend

# Captured verbatim from `icacls "%TEMP%\ba-acltest" /save ... /t /c` on the
# target host. Note the paths are relative to the PARENT of the saved root and
# carry the root folder's own name, which is the whole point of strip_prefix.
REAL_DUMP = (
    "ba-acltest\r\n"
    "D:(A;OICIID;FA;;;SY)(A;OICIID;FA;;;BA)"
    "(A;OICIID;FA;;;S-1-5-21-602162358-1336601894-1801674531-1398)\r\n"
    "ba-acltest\\a.txt\r\n"
    "D:(A;ID;FA;;;SY)(A;ID;FA;;;BA)"
    "(A;ID;FA;;;S-1-5-21-602162358-1336601894-1801674531-1398)\r\n"
)


@pytest.fixture
def dump_file(tmp_path: Path) -> Path:
    """The dump written as icacls writes it: UTF-16, CRLF."""
    p = tmp_path / "real.acl"
    p.write_text(REAL_DUMP, encoding="utf-16")
    return p


def test_dump_parses_as_utf16_alternating_lines(dump_file):
    entries = WindowsBackend().load_acl_dump(dump_file).entries
    assert set(entries) == {"ba-acltest", "ba-acltest/a.txt"}
    assert entries["ba-acltest"].startswith("D:(A;OICIID;FA;;;SY)")


def test_the_root_folder_name_is_stripped_from_keys(dump_file):
    """Without this, every ACL lookup misses and publish reapplies nothing.

    icacls saves paths relative to the parent of the root it was given, so
    every key arrives prefixed with the root's own folder name, while the rest
    of the system keys ACLs relative to the root itself.
    """
    dump = WindowsBackend().load_acl_dump(dump_file, strip_prefix="ba-acltest")
    assert dump.get("a.txt"), "the file must be findable by its share-relative path"
    assert "" in dump.entries, "the root itself keys to the empty path"
    assert not any(k.startswith("ba-acltest") for k in dump.entries)


def test_strip_prefix_is_case_insensitive_and_optional():
    assert _relative_key(r"BA-AclTest\a.txt", "ba-acltest") == "a.txt"
    assert _relative_key(r"Acq\orders.csv", "") == "Acq/orders.csv"
    assert _relative_key(r"other\a.txt", "ba-acltest") == "other/a.txt"
    assert _relative_key("ba-acltest", "ba-acltest") == ""


def test_explicit_and_inherited_are_told_apart_in_real_descriptors(dump_file):
    """The captured ACEs are all inherited (ID), so nothing needs reapplying."""
    from ba.acl import has_explicit, parse_dacl

    entries = WindowsBackend().load_acl_dump(dump_file).entries
    for sddl in entries.values():
        info = parse_dacl(sddl)
        assert info.ace_count == 3
        assert not info.explicit_aces
        assert not has_explicit(sddl)


def test_a_protected_descriptor_is_recognised_as_explicit():
    """What a folder with inheritance disabled looks like, per icacls /inheritance:d."""
    from ba.acl import has_explicit

    sddl = "D:P(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)"
    assert has_explicit(sddl)


# ---- long paths ------------------------------------------------------------
def test_unc_paths_get_the_extended_length_prefix():
    r"""The share is full of paths past 260 characters, which need \\?\UNC\."""
    got = long_path(Path(r"\\fileserver\Departments\Cataloging"))
    assert got == r"\\?\UNC\fileserver\Departments\Cataloging"


def test_an_already_prefixed_path_is_left_alone():
    already = r"\\?\UNC\server\share\thing"
    assert long_path(Path(already)) == already


def test_a_deeply_nested_share_path_survives():
    deep = "\\".join(["\\\\fileserver\\Departments\\Cataloging"]
                     + ["Unit Confidential"] * 12 + ["Bibliographic Updates 30_HTML"])
    assert len(deep) > 260
    got = long_path(Path(deep))
    assert got.startswith(r"\\?\UNC\fileserver")
    assert got.endswith("Bibliographic Updates 30_HTML")


# ---- robocopy summary ------------------------------------------------------
def test_robocopy_summary_is_parsed():
    out = (
        "------------------------------------------------------------\n"
        "                Total    Copied   Skipped  Mismatch    FAILED\n"
        "     Dirs :        12         3         9         0         0\n"
        "    Files :       104        41        63         0         0\n"
        "    Bytes :   1.234 m   512.0 k   700.0 k         0         0\n"
    )
    files, dirs, total = _parse_robocopy_summary(out)
    assert (files, dirs) == (41, 3)
    assert total >= 0


def test_robocopy_summary_of_garbage_is_zeroes():
    assert _parse_robocopy_summary("robocopy exploded") == (0, 0, 0)
