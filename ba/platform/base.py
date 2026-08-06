"""Filesystem backend contract.

Everything Windows-specific (robocopy, icacls) lives behind this interface so
the import / sync / publish pipelines are ordinary code that can be exercised
on any platform. `WindowsBackend` is the real one; `PosixBackend` is a faithful
stand-in used for development and the test suite.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class CopyResult:
    ok: bool
    files: int = 0
    dirs: int = 0
    bytes: int = 0
    detail: str = ""


@dataclass
class ProbeResult:
    """Outcome of the rights probe: can we write security descriptors back?"""

    ok: bool
    detail: str = ""
    checked_at: str = ""

    def to_dict(self) -> dict:
        return {"ok": self.ok, "detail": self.detail, "checked_at": self.checked_at}


@dataclass
class ScanEntry:
    relpath: str
    is_dir: bool
    size: int = 0
    mtime: str = ""


@dataclass
class AclDump:
    """relpath -> SDDL, as captured by a whole-tree save."""

    entries: dict[str, str] = field(default_factory=dict)

    def get(self, relpath: str) -> str | None:
        return self.entries.get(relpath.replace("\\", "/").strip("/"))


class FsBackend(ABC):
    """The only place the rest of the system learns what OS it is on."""

    name: str = "base"

    # ---- content -----------------------------------------------------------
    @abstractmethod
    def copy_tree(self, src: Path, dst: Path, *, mirror: bool = False) -> CopyResult:
        """Recursive copy. `mirror=True` also removes extras from `dst`."""

    @abstractmethod
    def copy_file(self, src: Path, dst: Path) -> None: ...

    @abstractmethod
    def scan(self, root: Path) -> list[ScanEntry]:
        """Depth-first listing of `root`, relpaths forward-slashed."""

    @abstractmethod
    def reachable(self, path: Path) -> bool:
        """Is the share (or any path) present and listable right now?"""

    # ---- security descriptors ---------------------------------------------
    @abstractmethod
    def save_acls(self, root: Path, dump_file: Path) -> AclDump:
        """Capture descriptors for the whole tree and also write them out."""

    @abstractmethod
    def load_acl_dump(self, dump_file: Path) -> AclDump: ...

    @abstractmethod
    def read_sddl(self, path: Path) -> str: ...

    @abstractmethod
    def restore_acl(self, path: Path, sddl: str) -> None:
        """Apply one explicit descriptor to one path."""

    @abstractmethod
    def probe_rights(self, root: Path) -> ProbeResult:
        """Create a scrap file, write a descriptor onto it, delete it."""


def get_backend(kind: str = "auto") -> FsBackend:
    import os

    from .posix import PosixBackend
    from .windows import WindowsBackend

    if kind == "auto":
        kind = "windows" if os.name == "nt" else "posix"
    if kind == "windows":
        return WindowsBackend()
    if kind == "posix":
        return PosixBackend()
    raise ValueError(f"Unknown backend: {kind}")
