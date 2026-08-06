"""Windows backend: robocopy for content, icacls for security descriptors.

robocopy exit codes below 8 are success (bit 0 = files copied, bit 1 = extras,
bit 2 = mismatches); 8 and above are genuine failures.
"""

from __future__ import annotations

import ntpath
import os
import re
import subprocess
from pathlib import Path

from ..db import now, stamp_for_path
from ..errors import BackendError
from .base import AclDump, CopyResult, FsBackend, ProbeResult, ScanEntry

ROBOCOPY_OK = 8  # exit codes >= this are failures


class WindowsBackend(FsBackend):
    name = "windows"

    # ---- content -----------------------------------------------------------
    def copy_tree(self, src: Path, dst: Path, *, mirror: bool = False) -> CopyResult:
        src, dst = Path(src), Path(dst)
        dst.mkdir(parents=True, exist_ok=True)
        args = ["robocopy", long_path(src), long_path(dst), "/MIR" if mirror else "/E",
                "/R:2", "/W:2", "/NFL", "/NDL", "/NP", "/NJH"]
        proc = subprocess.run(args, capture_output=True, text=True, shell=False)
        out = (proc.stdout or "") + (proc.stderr or "")
        if proc.returncode >= ROBOCOPY_OK:
            return CopyResult(ok=False, detail=f"robocopy exit {proc.returncode}: {out[-2000:]}")
        files, dirs, total = _parse_robocopy_summary(out)
        return CopyResult(ok=True, files=files, dirs=dirs, bytes=total, detail=out[-2000:])

    def copy_file(self, src: Path, dst: Path) -> None:
        import shutil

        dst = Path(dst)
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)

    def scan(self, root: Path) -> list[ScanEntry]:
        """Walk the tree in extended-length form.

        A plain walk of the department share reports hundreds of "cannot find
        the path specified" errors that are really MAX_PATH failures, so the
        walk starts from the prefixed root and relpaths are measured against
        it rather than against the caller's path.
        """
        root = Path(root)
        out: list[ScanEntry] = []
        if not root.exists():
            return out
        base_root = Path(long_path(root))
        for dirpath, dirnames, filenames in os.walk(base_root):
            dirnames.sort()
            filenames.sort()
            base = Path(dirpath)
            for d in dirnames:
                p = base / d
                out.append(ScanEntry(_rel(base_root, p), True, 0, _mtime(p)))
            for f in filenames:
                p = base / f
                try:
                    size = p.stat().st_size
                except OSError:
                    continue
                out.append(ScanEntry(_rel(base_root, p), False, size, _mtime(p)))
        out.sort(key=lambda e: e.relpath)
        return out

    def reachable(self, path: Path) -> bool:
        # An unconfigured share path is '', and Path('') is the current working
        # directory, which would quietly make sync and publish operate on it.
        if not str(path).strip():
            return False
        try:
            return Path(path).is_dir()
        except OSError:
            return False

    # ---- security descriptors ---------------------------------------------
    def save_acls(self, root: Path, dump_file: Path) -> AclDump:
        root = Path(root)
        dump_file = Path(dump_file)
        dump_file.parent.mkdir(parents=True, exist_ok=True)
        proc = subprocess.run(
            ["icacls", long_path(root), "/save", str(dump_file), "/t", "/c", "/q"],
            capture_output=True, text=True,
        )
        if not dump_file.exists():
            raise BackendError(f"icacls /save produced nothing: {proc.stderr or proc.stdout}")
        return self.load_acl_dump(dump_file, strip_prefix=root.name)

    def load_acl_dump(self, dump_file: Path, *, strip_prefix: str = "") -> AclDump:
        """Parse an icacls save file: alternating path / D:... SDDL lines.

        Verified against real icacls output on Windows Server 2019: the file is
        UTF-16 and the paths are relative to the *parent* of the saved root, so
        they carry the root folder's own name as a first segment. The rest of
        the system keys ACLs by path relative to the root itself, so that
        segment is stripped here. Without it every lookup misses and publish
        reapplies nothing while reporting success.
        """
        p = Path(dump_file)
        if not p.exists():
            return AclDump({})
        text = p.read_text(encoding="utf-16", errors="replace")
        entries: dict[str, str] = {}
        pending: str | None = None
        for raw in text.splitlines():
            line = raw.strip("﻿").rstrip()
            if not line:
                continue
            if _looks_like_sddl(line):
                if pending is not None:
                    entries[pending] = line
                    pending = None
            else:
                pending = _relative_key(line, strip_prefix)
        return AclDump(entries)

    def read_sddl(self, path: Path) -> str:
        import tempfile

        with tempfile.TemporaryDirectory() as td:
            dump = Path(td) / "one.acl"
            subprocess.run(
                ["icacls", long_path(path), "/save", str(dump), "/c", "/q"],
                capture_output=True, text=True,
            )
            entries = self.load_acl_dump(dump).entries
        return next(iter(entries.values()), "")

    def restore_acl(self, path: Path, sddl: str) -> None:
        """icacls /restore works per directory, keyed by child name."""
        import tempfile

        path = Path(path)
        parent, name = path.parent, path.name
        with tempfile.TemporaryDirectory() as td:
            dump = Path(td) / "one.acl"
            dump.write_text(f"{name}\r\n{sddl}\r\n", encoding="utf-16")
            proc = subprocess.run(
                ["icacls", long_path(parent), "/restore", str(dump), "/c", "/q"],
                capture_output=True, text=True,
            )
            if proc.returncode != 0:
                raise BackendError(
                    f"icacls /restore failed for {path}: {proc.stderr or proc.stdout}"
                )

    def probe_rights(self, root: Path) -> ProbeResult:
        root = Path(root)
        stamp = now()
        if not self.reachable(root):
            return ProbeResult(False, f"share not reachable: {root}", stamp)
        scrap = root / f".ba-probe-{os.getpid()}"
        try:
            scrap.write_text("probe", encoding="utf-8")
            sddl = self.read_sddl(scrap)
            if not sddl:
                return ProbeResult(False, "could not read a descriptor from the share", stamp)
            self.restore_acl(scrap, sddl)
            return ProbeResult(True, "descriptor write succeeded", stamp)
        except (OSError, BackendError) as exc:
            return ProbeResult(False, f"{type(exc).__name__}: {exc}", stamp)
        finally:
            try:
                if scrap.exists():
                    scrap.unlink()
            except OSError:
                pass


_SUMMARY = re.compile(r"^\s*(Dirs|Files|Bytes)\s*:\s*(\S+)\s+(\S+)", re.MULTILINE)


def _parse_robocopy_summary(out: str) -> tuple[int, int, int]:
    files = dirs = total = 0
    for kind, _total, copied in _SUMMARY.findall(out):
        try:
            n = int(float(copied.replace(",", "").rstrip("kmg")))
        except ValueError:
            continue
        if kind == "Files":
            files = n
        elif kind == "Dirs":
            dirs = n
        else:
            total = n
    return files, dirs, total


def _relative_key(line: str, strip_prefix: str) -> str:
    """Turn an icacls save-file path into a key relative to the saved root."""
    rel = line.replace("\\", "/").strip("/")
    if strip_prefix:
        head, _, tail = rel.partition("/")
        if head.lower() == strip_prefix.lower():
            rel = tail
    return rel


def long_path(path: Path) -> str:
    r"""Return a path in extended-length form so it can exceed 260 characters.

    The department share is full of deeply nested folders with long Arabic and
    French names; a plain scan of it reports hundreds of "The system cannot
    find the path specified" errors that are really MAX_PATH failures. The
    `\\?\` prefix lifts the limit, and UNC paths take the `\\?\UNC\server\share`
    form rather than keeping their leading double slash.

    Already-prefixed and relative paths are returned untouched.
    """
    text = str(path)
    if text.startswith("\\\\?\\"):
        return text
    # ntpath rather than os.path: this must be testable off Windows, where
    # os.path would not treat a backslash as a separator at all.
    norm = ntpath.normpath(text.replace("/", "\\"))
    if norm.startswith("\\\\"):
        return "\\\\?\\UNC\\" + norm[2:]
    if ntpath.isabs(norm) and len(norm) > 1 and norm[1] == ":":
        return "\\\\?\\" + norm
    return text


def _looks_like_sddl(line: str) -> bool:
    return line.startswith(("D:", "O:", "G:", "S:"))


def _rel(root: Path, p: Path) -> str:
    return p.relative_to(root).as_posix()


def _mtime(p: Path) -> str:
    try:
        return stamp_for_path(p)
    except OSError:
        return now()
