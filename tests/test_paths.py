"""Path safety and name validation.

This is the guard the whole system leans on: every materialized path in either
store goes through `safe_join` before a filesystem call, so a hole here is a
hole everywhere.
"""

from __future__ import annotations

import pytest

from ba.errors import Invalid, PathSafety
from ba.paths import join_rel, norm_relpath, parent_rel, safe_join, validate_name


# ---- norm_relpath ----------------------------------------------------------
@pytest.mark.parametrize(
    "raw, expected",
    [
        ("a/b/c", "a/b/c"),
        ("a\\b\\c", "a/b/c"),                 # Windows separators normalize
        ("Acquisitions\\2024\\orders.csv", "Acquisitions/2024/orders.csv"),
        ("/a/b/", "a/b"),
        ("///a///b///", "a/b"),
        ("a//b", "a/b"),
        ("./a/./b", "a/b"),
        ("a/./b/", "a/b"),
        ("Cataloging Manuals/rda.txt", "Cataloging Manuals/rda.txt"),
        ("réglementation/notes.md", "réglementation/notes.md"),
    ],
)
def test_norm_relpath_normalizes(raw, expected):
    assert norm_relpath(raw) == expected


@pytest.mark.parametrize("raw", ["", "/", "//", ".", "./", "\\", "\\\\", None, "/./"])
def test_norm_relpath_root_inputs_are_empty(raw):
    assert norm_relpath(raw) == ""


@pytest.mark.parametrize(
    "raw",
    [
        "..",
        "../x",
        "../../etc/passwd",
        "a/../b",
        "a/..",
        "a/b/../../..",
        "a/b/../c",
        "..\\x",
        "a\\..\\b",
        "/../x",
        "./../x",
    ],
)
def test_norm_relpath_rejects_traversal_in_every_position(raw):
    with pytest.raises(PathSafety):
        norm_relpath(raw)


@pytest.mark.parametrize("raw", ["C:\\Windows", "c:/windows", "D:", "Z:\\a\\b"])
def test_norm_relpath_rejects_drive_paths(raw):
    with pytest.raises(PathSafety):
        norm_relpath(raw)


@pytest.mark.parametrize("raw", ["\\\\server\\share", "\\\\server\\share\\file.txt", "//server/share"])
def test_norm_relpath_rejects_unc_paths(raw):
    """BUG (ba/paths.py): the `p.startswith("//")` UNC guard is unreachable.

    `strip("/")` runs first, so `\\\\server\\share` arrives at the check as
    `server/share` and is silently accepted as an ordinary relative path.
    """
    with pytest.raises(PathSafety):
        norm_relpath(raw)


def test_absolute_posix_path_is_stripped_not_rejected(tmp_path):
    """A leading '/' means "relative to the root", per the module docstring.

    Documented here because it is the one absolute form norm_relpath accepts;
    what matters is that it still cannot escape, asserted below.
    """
    assert norm_relpath("/etc/passwd") == "etc/passwd"
    root = tmp_path / "root"
    root.mkdir()
    assert safe_join(root, "/etc/passwd") == root.resolve() / "etc" / "passwd"


# ---- safe_join -------------------------------------------------------------
def test_safe_join_inside_root(tmp_path):
    root = tmp_path / "ws"
    (root / "Acquisitions" / "2024").mkdir(parents=True)
    got = safe_join(root, "Acquisitions/2024")
    assert got == root.resolve() / "Acquisitions" / "2024"


def test_safe_join_allows_paths_that_do_not_exist_yet(tmp_path):
    """The common case: we resolve a path in order to create the file there."""
    root = tmp_path / "ws"
    root.mkdir()
    got = safe_join(root, "new/deep/tree/file.txt")
    assert not got.exists()
    assert got == root.resolve() / "new" / "deep" / "tree" / "file.txt"


def test_safe_join_root_itself(tmp_path):
    root = tmp_path / "ws"
    root.mkdir()
    assert safe_join(root, "") == root.resolve()


@pytest.mark.parametrize("raw", ["../outside", "a/../../outside", "..", "C:\\evil"])
def test_safe_join_rejects_traversal(tmp_path, raw):
    root = tmp_path / "ws"
    root.mkdir()
    with pytest.raises(PathSafety):
        safe_join(root, raw)


def test_safe_join_rejects_path_through_symlink_escaping_root(tmp_path):
    """A link planted inside the root must not become a door out of it."""
    root = tmp_path / "ws"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("confidential", encoding="utf-8")
    (root / "link").symlink_to(outside, target_is_directory=True)

    with pytest.raises(PathSafety):
        safe_join(root, "link/secret.txt")
    with pytest.raises(PathSafety):
        safe_join(root, "link")
    with pytest.raises(PathSafety):
        safe_join(root, "link/not-created-yet.txt")


def test_safe_join_allows_symlink_that_stays_inside_root(tmp_path):
    root = tmp_path / "ws"
    (root / "real").mkdir(parents=True)
    (root / "alias").symlink_to(root / "real", target_is_directory=True)
    assert safe_join(root, "alias/file.txt").name == "file.txt"


# ---- validate_name ---------------------------------------------------------
@pytest.mark.parametrize(
    "name",
    [
        "readme.txt",
        "Cataloging Manuals",
        "orders 2024.final.csv",
        "réglementation",
        "الفهرسة",
        "名簿",
        ".hidden",
        "a" * 255,
        "CONTRACT.txt",       # only the exact device stem is reserved
        "NULL.txt",
    ],
)
def test_validate_name_accepts(name):
    assert validate_name(name) == name


@pytest.mark.parametrize(
    "name",
    [
        "", "   ", "\t", " leading", "trailing ", ".", "..",
        "a<b", "a>b", "a:b", 'a"b', "a/b", "a\\b", "a|b", "a?b", "a*b",
        "a\x00b", "a\nb", "a\tb", "a\x1fb",
        "trailing.", "name...",
        "a" * 256,
        "CON", "NUL", "com1", "LPT9", "CON.txt", "nul.log", "aux",
    ],
)
def test_validate_name_rejects(name):
    with pytest.raises(Invalid):
        validate_name(name)


# ---- join_rel / parent_rel -------------------------------------------------
@pytest.mark.parametrize(
    "parent, name",
    [("", "readme.txt"), ("Acquisitions", "notes.md"), ("Acquisitions/2024", "orders.csv")],
)
def test_join_and_parent_round_trip(parent, name):
    rel = join_rel(parent, name)
    assert rel.endswith(name)
    assert parent_rel(rel) == parent


def test_join_rel_normalizes_its_parent():
    assert join_rel("\\Acquisitions\\2024\\", "orders.csv") == "Acquisitions/2024/orders.csv"


def test_parent_rel_of_root_and_top_level():
    assert parent_rel("") == ""
    assert parent_rel("readme.txt") == ""
    assert parent_rel("/a/b/c/") == "a/b"
