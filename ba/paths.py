"""Path safety and name validation.

Every filesystem call in the system goes through `safe_join`. Both stores get
the same guarantee: a materialized path is resolved and verified inside its
root before anything touches it.
"""

from __future__ import annotations

import posixpath
import re
from pathlib import Path

from .errors import Invalid, PathSafety

# Windows reserved device names, checked case-insensitively without extension.
_RESERVED = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}

_BAD_NAME_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')

MAX_NAME = 255


def validate_name(name: str) -> str:
    """Return `name` if it is usable as a single path segment on Windows."""
    if not name or not name.strip():
        raise Invalid("Name must not be empty.")
    if name != name.strip():
        raise Invalid("Name must not start or end with whitespace.")
    if len(name) > MAX_NAME:
        raise Invalid(f"Name must be at most {MAX_NAME} characters.")
    if name in (".", ".."):
        raise Invalid("Name must not be '.' or '..'.")
    if _BAD_NAME_CHARS.search(name):
        raise Invalid(r'Name must not contain < > : " / \ | ? * or control characters.')
    if name.endswith("."):
        raise Invalid("Name must not end with a period.")
    stem = name.split(".")[0].upper()
    if stem in _RESERVED:
        raise Invalid(f"'{stem}' is a reserved Windows device name.")
    return name


def norm_relpath(relpath: str) -> str:
    """Normalize to a forward-slash relative path. '' is the root.

    A leading slash is stripped, not rejected: '/docs/a.txt' is the root-anchored
    form used throughout the UI and means the same as 'docs/a.txt'. Callers that
    accept paths from outside (the MCP tools, for instance) should refuse
    absolute input themselves before calling this, since a POSIX absolute path
    would otherwise be quietly reinterpreted as relative to the workspace.
    """
    if relpath is None:
        return ""
    raw = str(relpath).replace("\\", "/")
    # Checked before stripping: afterwards a UNC path is indistinguishable from
    # an ordinary relative one and would be silently reinterpreted as a folder
    # named after the server. Two slashes then a hostname is UNC; a run of three
    # or more is just sloppy separators.
    if re.match(r"^//[^/]", raw) or re.match(r"^[a-zA-Z]:", raw):
        raise PathSafety(f"Absolute path not allowed: {relpath!r}")
    p = raw.strip("/")
    if not p or p == ".":
        return ""
    parts: list[str] = []
    for seg in p.split("/"):
        if seg in ("", "."):
            continue
        if seg == "..":
            raise PathSafety(f"Parent traversal not allowed: {relpath!r}")
        parts.append(seg)
    return posixpath.join(*parts) if parts else ""


def safe_join(root: Path, relpath: str) -> Path:
    """Resolve `relpath` under `root`, refusing anything that escapes it.

    Resolves symlinks on both sides so a link planted inside the root cannot
    be used to reach outside it.
    """
    root = Path(root)
    rel = norm_relpath(relpath)
    base = root.resolve()
    target = (base / rel) if rel else base
    resolved = _resolve_existing(target)
    if resolved != base and base not in resolved.parents:
        raise PathSafety(f"Path escapes root: {relpath!r}")
    return target


def _resolve_existing(p: Path) -> Path:
    """Resolve the longest existing prefix, then re-append the rest.

    `Path.resolve()` on a missing path does not follow links in its existing
    ancestors on every platform, so walk up to something real first.
    """
    probe = p
    tail: list[str] = []
    while True:
        try:
            if probe.exists() or probe.is_symlink():
                return probe.resolve().joinpath(*reversed(tail))
        except OSError:  # pragma: no cover - permission oddities
            pass
        if probe.parent == probe:
            return p.absolute()
        tail.append(probe.name)
        probe = probe.parent


def join_rel(parent_rel: str, name: str) -> str:
    """Append one segment to a relative path."""
    parent_rel = norm_relpath(parent_rel)
    return f"{parent_rel}/{name}" if parent_rel else name


def parent_rel(relpath: str) -> str:
    rel = norm_relpath(relpath)
    return rel.rsplit("/", 1)[0] if "/" in rel else ""
