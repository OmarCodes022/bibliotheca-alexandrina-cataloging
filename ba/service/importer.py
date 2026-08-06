"""One-time import of the share into the workspace and the database.

Everything downstream is measured against what this writes: item identity, the
ACL records publish reapplies, and the `sync_base` rows every later comparison
uses as its origin. A second unforced import is refused because it would mint
new ids for items that already carry history.
"""

from __future__ import annotations

import shutil
from pathlib import Path

from ..db import get_setting, now, set_setting, tx
from ..errors import BackendError, Blocked
from ..paths import norm_relpath, parent_rel, safe_join
from . import acls, items, versions
from .ctx import Ctx

DUMP_NAME = "acl-import.sddl"


def is_imported(ctx: Ctx) -> bool:
    if get_setting(ctx.conn, "imported_at"):
        return True
    row = ctx.conn.execute("SELECT 1 FROM items WHERE parent_id IS NOT NULL LIMIT 1").fetchone()
    return row is not None


def import_share(ctx: Ctx, *, share_path: str | None = None, force: bool = False) -> dict:
    """Copy the share in, identify every entry, and record the starting state."""
    share = _share_of(ctx, share_path)
    with ctx.lock:
        if is_imported(ctx) and not force:
            raise Blocked("Already imported. Re-import with force to discard the current state.")
        if not ctx.fs.reachable(share):
            raise Blocked(f"Share not reachable: {share}")
        if force:
            with tx(ctx.conn):
                _wipe_db(ctx)
            _wipe_workspace(ctx)
        elif _nonempty(ctx.cfg.workspace):
            raise Blocked(f"Workspace directory is not empty: {ctx.cfg.workspace}")

        copied = ctx.fs.copy_tree(share, ctx.cfg.workspace)
        if not copied.ok:
            raise BackendError(f"Copying the share failed: {copied.detail}")
        dump = ctx.fs.save_acls(share, ctx.cfg.root / DUMP_NAME)
        entries = ctx.fs.scan(ctx.cfg.workspace)

        with tx(ctx.conn):
            counts = _record_tree(ctx, entries)
            acl_count = acls.capture_from_dump(ctx, dump)
            explicit = ctx.conn.execute(
                "SELECT COUNT(*) AS n FROM acl_records WHERE has_explicit = 1"
            ).fetchone()["n"]
            set_setting(ctx.conn, "share_path", str(share))
            set_setting(ctx.conn, "imported_at", now())
        _remember_share(ctx, share)

        # Probe last: it writes a scrap file to the share, and a failure must
        # not undo an otherwise good import.
        probe = run_rights_probe(ctx, share_path=str(share))
        return {**counts, "acls": acl_count, "explicit_acls": explicit,
                "probe": probe, "share_path": str(share)}


def run_rights_probe(ctx: Ctx, *, share_path: str | None = None) -> dict:
    """Can we write security descriptors back? Recorded, never fatal."""
    share = _share_of(ctx, share_path)
    result = ctx.fs.probe_rights(share)
    with ctx.lock, tx(ctx.conn):
        set_setting(ctx.conn, "rights_probe_ok", 1 if result.ok else 0)
        set_setting(ctx.conn, "rights_probe_detail", result.detail)
        set_setting(ctx.conn, "rights_probe_at", result.checked_at or now())
    return result.to_dict()


def probe_status(ctx: Ctx) -> dict:
    """`ok` is None when the probe has never run, which the banner treats as unknown."""
    raw = get_setting(ctx.conn, "rights_probe_ok")
    return {
        "ok": None if raw is None else raw == "1",
        "detail": get_setting(ctx.conn, "rights_probe_detail", "") or "",
        "checked_at": get_setting(ctx.conn, "rights_probe_at", "") or "",
    }


# ------------------------------------------------------------- internals -----
def _share_of(ctx: Ctx, share_path: str | None) -> Path:
    raw = str(share_path if share_path is not None else ctx.cfg.share_path or "").strip()
    if not raw:
        raise Blocked("No share path configured.")
    return Path(raw).expanduser()


def _remember_share(ctx: Ctx, share: Path) -> None:
    """Persist the share used, so sync after a restart looks in the same place."""
    if ctx.cfg.share_path != str(share):
        ctx.cfg.share_path = str(share)
        ctx.cfg.save()


def _record_tree(ctx: Ctx, entries) -> dict:
    """Create items/versions/sync_base for a scan, parents before children.

    The relpath -> id map is built as we go: deriving each path by walking
    parents would be quadratic on a real share.
    """
    root = items.ensure_root(ctx)
    ids: dict[str, int] = {"": root["id"]}
    _set_base(ctx, root["id"], None, "", "", True)
    stamp = now()
    files = dirs = total = 0
    for entry in entries:
        rel = norm_relpath(entry.relpath)
        parent_id = ids.get(parent_rel(rel))
        if parent_id is None:  # pragma: no cover - scan always yields parents first
            raise BackendError(f"Scan produced a child before its parent: {rel!r}")
        name = rel.rsplit("/", 1)[-1]
        item_id = _insert_item(ctx, parent_id, name, rel, entry.is_dir, stamp)
        ids[rel] = item_id
        if entry.is_dir:
            dirs += 1
            _set_base(ctx, item_id, None, entry.mtime, rel, True)
            continue
        digest, size = ctx.blobs.put_file(safe_join(ctx.workspace, rel))
        versions.add_version(ctx, item_id, digest, "import")
        _set_base(ctx, item_id, digest, entry.mtime, rel, False)
        files += 1
        total += size
    return {"items": len(ids) - 1, "files": files, "dirs": dirs, "bytes": total}


def _insert_item(ctx: Ctx, parent_id: int, name: str, rel: str, is_dir: bool, stamp: str) -> int:
    cur = ctx.conn.execute(
        "INSERT INTO items(parent_id, name, is_dir, status, path, created_at, updated_at) "
        "VALUES(?,?,?,'active',?,?,?)",
        (int(parent_id), name, 1 if is_dir else 0, rel, stamp, stamp),
    )
    return int(cur.lastrowid)


def _set_base(ctx: Ctx, item_id: int, base_hash, mtime: str, rel: str, is_dir: bool) -> None:
    ctx.conn.execute(
        "INSERT INTO sync_base(item_id, base_hash, base_mtime, base_relpath, base_is_dir) "
        "VALUES(?,?,?,?,?) ON CONFLICT(item_id) DO UPDATE SET "
        "base_hash = excluded.base_hash, base_mtime = excluded.base_mtime, "
        "base_relpath = excluded.base_relpath, base_is_dir = excluded.base_is_dir",
        (int(item_id), base_hash, mtime, rel, 1 if is_dir else 0),
    )


def _wipe_db(ctx: Ctx) -> None:
    """Drop everything keyed by item id. Blobs stay: they are content-addressed."""
    ctx.conn.execute("UPDATE nav_pages SET publish_to = NULL")
    for table in ("links", "conflicts", "acl_records", "versions", "sync_base", "items"):
        ctx.conn.execute(f"DELETE FROM {table}")


def _wipe_workspace(ctx: Ctx) -> None:
    ws = ctx.cfg.workspace
    if not ws.is_dir():
        return
    for child in ws.iterdir():
        if child.is_dir() and not child.is_symlink():
            shutil.rmtree(child, ignore_errors=True)
        else:
            child.unlink(missing_ok=True)


def _nonempty(path: Path) -> bool:
    return path.is_dir() and any(path.iterdir())
