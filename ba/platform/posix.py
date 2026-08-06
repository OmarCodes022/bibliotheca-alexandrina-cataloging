"""POSIX stand-in backend, for development and tests on non-Windows hosts.

It behaves like the Windows backend in every way the pipelines can observe:
copies trees, captures per-path descriptors, reapplies them, and can be made
to fail the rights probe. Descriptors are stored in a sidecar file at the tree
root (`.ba-acl.json`) rather than in the filesystem's own metadata, and use
real SDDL syntax so `ba.acl` parsing is exercised for real.
"""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

from ..db import now, stamp_for_path
from .base import AclDump, CopyResult, FsBackend, ProbeResult, ScanEntry

SIDECAR = ".ba-acl.json"
DEFAULT_SDDL = "O:BAG:DUD:AI(A;OICIID;FA;;;BA)(A;OICIID;0x1200a9;;;BU)"

# Set by tests / the settings screen to simulate an environment where IT has
# not granted WRITE_DAC on the share.
PROBE_SHOULD_FAIL = False


class PosixBackend(FsBackend):
    name = "posix"

    # ---- content -----------------------------------------------------------
    def copy_tree(self, src: Path, dst: Path, *, mirror: bool = False) -> CopyResult:
        src, dst = Path(src), Path(dst)
        if not src.exists():
            return CopyResult(ok=False, detail=f"source missing: {src}")
        dst.mkdir(parents=True, exist_ok=True)
        files = dirs = total = 0
        seen: set[str] = set()
        for entry in self.scan(src):
            seen.add(entry.relpath)
            target = dst / entry.relpath
            if entry.is_dir:
                target.mkdir(parents=True, exist_ok=True)
                dirs += 1
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src / entry.relpath, target)
                files += 1
                total += entry.size
        if mirror:
            for entry in reversed(self.scan(dst)):
                if entry.relpath in seen:
                    continue
                victim = dst / entry.relpath
                if victim.is_dir():
                    shutil.rmtree(victim, ignore_errors=True)
                elif victim.exists():
                    victim.unlink()
        sidecar = src / SIDECAR
        if sidecar.exists():
            shutil.copy2(sidecar, dst / SIDECAR)
        return CopyResult(ok=True, files=files, dirs=dirs, bytes=total)

    def copy_file(self, src: Path, dst: Path) -> None:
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
                out.append(ScanEntry(_rel(root, p), True, 0, stamp_for_path(p)))
            for f in filenames:
                if f == SIDECAR and base == root:
                    continue
                p = base / f
                try:
                    st = p.stat()
                except OSError:
                    continue
                out.append(ScanEntry(_rel(root, p), False, st.st_size, stamp_for_path(p)))
        out.sort(key=lambda e: e.relpath)
        return out

    def reachable(self, path: Path) -> bool:
        # An unconfigured share path is '', and Path('') is the current working
        # directory, which would quietly make sync and publish operate on it.
        if not str(path).strip():
            return False
        p = Path(path)
        try:
            return p.is_dir() and os.access(p, os.R_OK)
        except OSError:
            return False

    # ---- security descriptors ---------------------------------------------
    def _sidecar_path(self, root: Path) -> Path:
        return Path(root) / SIDECAR

    def _read_sidecar(self, root: Path) -> dict[str, str]:
        p = self._sidecar_path(root)
        if not p.exists():
            return {}
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def _write_sidecar(self, root: Path, data: dict[str, str]) -> None:
        p = self._sidecar_path(root)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(data, indent=1, sort_keys=True), encoding="utf-8")

    def save_acls(self, root: Path, dump_file: Path) -> AclDump:
        root = Path(root)
        stored = self._read_sidecar(root)
        entries = {"": stored.get("", DEFAULT_SDDL)}
        for entry in self.scan(root):
            entries[entry.relpath] = stored.get(entry.relpath, DEFAULT_SDDL)
        dump = AclDump(entries)
        dump_file = Path(dump_file)
        dump_file.parent.mkdir(parents=True, exist_ok=True)
        dump_file.write_text(json.dumps(entries, indent=1, sort_keys=True), encoding="utf-8")
        return dump

    def load_acl_dump(self, dump_file: Path) -> AclDump:
        p = Path(dump_file)
        if not p.exists():
            return AclDump({})
        return AclDump(json.loads(p.read_text(encoding="utf-8")))

    def read_sddl(self, path: Path) -> str:
        path = Path(path)
        root, rel = _find_root(path)
        return self._read_sidecar(root).get(rel, DEFAULT_SDDL)

    def restore_acl(self, path: Path, sddl: str) -> None:
        path = Path(path)
        if not path.exists():
            raise FileNotFoundError(path)
        root, rel = _find_root(path)
        data = self._read_sidecar(root)
        data[rel] = sddl
        self._write_sidecar(root, data)

    def probe_rights(self, root: Path) -> ProbeResult:
        root = Path(root)
        stamp = now()
        if PROBE_SHOULD_FAIL:
            return ProbeResult(False, "simulated: WRITE_DAC denied on share", stamp)
        if not self.reachable(root):
            return ProbeResult(False, f"share not reachable: {root}", stamp)
        scrap = root / f".ba-probe-{os.getpid()}"
        try:
            scrap.write_text("probe", encoding="utf-8")
            self.restore_acl(scrap, DEFAULT_SDDL)
            data = self._read_sidecar(root)
            data.pop(_find_root(scrap)[1], None)
            self._write_sidecar(root, data)
            return ProbeResult(True, "descriptor write succeeded", stamp)
        except OSError as exc:
            return ProbeResult(False, f"{type(exc).__name__}: {exc}", stamp)
        finally:
            if scrap.exists():
                scrap.unlink()


def _rel(root: Path, p: Path) -> str:
    return p.relative_to(root).as_posix()


def _find_root(path: Path) -> tuple[Path, str]:
    """Locate the tree root owning `path` by walking up to a sidecar file.

    Falls back to the path's own directory, which makes the first
    `restore_acl` on a fresh tree create the sidecar next to the target.
    """
    path = Path(path).absolute()
    probe = path.parent
    while True:
        if (probe / SIDECAR).exists():
            return probe, path.relative_to(probe).as_posix()
        if probe.parent == probe:
            break
        probe = probe.parent
    return path.parent, path.name
