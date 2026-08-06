"""Windows backend: robocopy for content, icacls for security descriptors.

robocopy exit codes below 8 are success (bit 0 = files copied, bit 1 = extras,
bit 2 = mismatches); 8 and above are genuine failures.
"""

from __future__ import annotations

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
        args = ["robocopy", str(src), str(dst), "/MIR" if mirror else "/E",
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
        root = Path(root)
        out: list[ScanEntry] = []
        if not root.exists():
            return out
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames.sort()
            filenames.sort()
            base = Path(dirpath)
            for d in dirnames:
                p = base / d
                out.append(ScanEntry(_rel(root, p), True, 0, _mtime(p)))
            for f in filenames:
                p = base / f
                try:
                    size = p.stat().st_size
                except OSError:
                    continue
                out.append(ScanEntry(_rel(root, p), False, size, _mtime(p)))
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
        dump_file = Path(dump_file)
        dump_file.parent.mkdir(parents=True, exist_ok=True)
        proc = subprocess.run(
            ["icacls", str(root), "/save", str(dump_file), "/t", "/c", "/q"],
            capture_output=True, text=True,
        )
        if not dump_file.exists():
            raise BackendError(f"icacls /save produced nothing: {proc.stderr or proc.stdout}")
        return self.load_acl_dump(dump_file)

    def load_acl_dump(self, dump_file: Path) -> AclDump:
        """Parse an icacls save file: alternating path / D:... SDDL lines."""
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
                pending = line.replace("\\", "/").strip("/")
        return AclDump(entries)

    def read_sddl(self, path: Path) -> str:
        import tempfile

        with tempfile.TemporaryDirectory() as td:
            dump = Path(td) / "one.acl"
            subprocess.run(
                ["icacls", str(path), "/save", str(dump), "/c", "/q"],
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
                ["icacls", str(parent), "/restore", str(dump), "/c", "/q"],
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


def _looks_like_sddl(line: str) -> bool:
    return line.startswith(("D:", "O:", "G:", "S:"))


def _rel(root: Path, p: Path) -> str:
    return p.relative_to(root).as_posix()


def _mtime(p: Path) -> str:
    try:
        return stamp_for_path(p)
    except OSError:
        return now()
