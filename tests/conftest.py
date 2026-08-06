"""Shared fixtures.

Tests run against the POSIX backend, which stands in for robocopy/icacls with
real SDDL strings in a sidecar file. That keeps import, sync, publish and ACL
reapplication exercised end to end on any host.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ba.config import Config  # noqa: E402
from ba.platform import posix  # noqa: E402
from ba.service import Service  # noqa: E402


@pytest.fixture(autouse=True)
def _reset_probe():
    posix.PROBE_SHOULD_FAIL = False
    yield
    posix.PROBE_SHOULD_FAIL = False


@pytest.fixture
def share(tmp_path: Path) -> Path:
    """A small fake departmental share with a couple of explicit ACLs."""
    root = tmp_path / "share"
    (root / "Acquisitions" / "2024").mkdir(parents=True)
    (root / "Cataloging Manuals").mkdir(parents=True)
    (root / "Restricted").mkdir(parents=True)
    (root / "readme.txt").write_text("department share\n", encoding="utf-8")
    (root / "Acquisitions" / "2024" / "orders.csv").write_text("id,title\n1,Book\n", encoding="utf-8")
    (root / "Acquisitions" / "notes.md").write_text("# Notes\n", encoding="utf-8")
    (root / "Cataloging Manuals" / "rda.txt").write_text("RDA guidance\n", encoding="utf-8")
    (root / "Restricted" / "salaries.txt").write_text("confidential\n", encoding="utf-8")
    acls = {
        "": posix.DEFAULT_SDDL,
        "Restricted": "O:BAG:DUD:P(A;OICI;FA;;;BA)(A;OICI;0x1200a9;;;S-1-5-21-99-1)",
        "Restricted/salaries.txt": "O:BAG:DUD:P(A;ID;FA;;;BA)(A;;0x1200a9;;;S-1-5-21-99-1)",
    }
    (root / posix.SIDECAR).write_text(json.dumps(acls, indent=1), encoding="utf-8")
    return root


@pytest.fixture
def cfg(tmp_path: Path, share: Path) -> Config:
    cfg = Config(root=tmp_path / "data", share_path=str(share), backend="posix", sync_enabled=False)
    cfg.ensure_dirs()
    return cfg


@pytest.fixture
def svc(cfg: Config):
    s = Service.open(cfg)
    yield s
    s.close()


@pytest.fixture
def imported(svc):
    """A service with the fixture share already imported."""
    svc.import_share()
    return svc


@pytest.fixture
def item_of(imported):
    """Look up an imported item by its share-relative path."""

    def _find(relpath: str) -> dict:
        node = imported.find_by_path(relpath)
        assert node is not None, f"no item at {relpath!r}"
        return node

    return _find


def write_share_file(share: Path, relpath: str, text: str) -> Path:
    """Simulate a colleague editing the live share directly."""
    p = share / relpath
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    return p


def read_ws(svc, relpath: str) -> str:
    return (svc.cfg.workspace / relpath).read_text(encoding="utf-8")
