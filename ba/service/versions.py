"""Version history.

Every content change from any origin appends a row. Blobs are content
addressed, so an unchanged re-save costs nothing but still records that the
save happened. A NULL `blob_hash` is a delete tombstone.
"""

from __future__ import annotations

from ..db import now, tx
from ..errors import Invalid, NotFound
from ..paths import safe_join
from .ctx import Ctx

ORIGINS = ("import", "workspace_edit", "share_sync", "restore", "conflict_resolution", "publish")


def add_version(ctx: Ctx, item_id: int, blob_hash: str | None, origin: str,
                *, author: str | None = None, note: str | None = None) -> int:
    if origin not in ORIGINS:
        raise Invalid(f"Unknown version origin: {origin}")
    cur = ctx.conn.execute(
        "INSERT INTO versions(item_id, blob_hash, origin, author, note, created_at) "
        "VALUES(?,?,?,?,?,?)",
        (int(item_id), blob_hash, origin, author, note, now()),
    )
    ctx.conn.execute("UPDATE items SET updated_at = ? WHERE id = ?", (now(), int(item_id)))
    return int(cur.lastrowid)


def add_tombstone(ctx: Ctx, item_id: int, *, author: str | None = None,
                  origin: str = "workspace_edit") -> int:
    return add_version(ctx, item_id, None, origin, author=author, note="deleted")


def get_history(ctx: Ctx, item_id: int) -> list[dict]:
    rows = ctx.conn.execute(
        "SELECT v.*, b.size AS size, COALESCE(b.pruned, 0) AS pruned FROM versions v "
        "LEFT JOIN blobs b ON b.hash = v.blob_hash "
        "WHERE v.item_id = ? ORDER BY v.id DESC",
        (int(item_id),),
    ).fetchall()
    return [dict(r) for r in rows]


def get_version(ctx: Ctx, version_id: int) -> dict:
    row = ctx.conn.execute("SELECT * FROM versions WHERE id = ?", (int(version_id),)).fetchone()
    if not row:
        raise NotFound(f"No version {version_id}.")
    return dict(row)


def current_version(ctx: Ctx, item_id: int) -> dict | None:
    row = ctx.conn.execute(
        "SELECT * FROM versions WHERE item_id = ? ORDER BY id DESC LIMIT 1", (int(item_id),)
    ).fetchone()
    return dict(row) if row else None


def current_hash(ctx: Ctx, item_id: int) -> str | None:
    """Latest non-tombstone content hash, so a restore has something to write."""
    row = ctx.conn.execute(
        "SELECT blob_hash FROM versions WHERE item_id = ? AND blob_hash IS NOT NULL "
        "ORDER BY id DESC LIMIT 1",
        (int(item_id),),
    ).fetchone()
    return row["blob_hash"] if row else None


def restore_version(ctx: Ctx, version_id: int, *, author: str | None = None) -> dict:
    """Restoring is itself a new version, so history is never rewritten."""
    from . import items

    with ctx.lock, tx(ctx.conn):
        version = get_version(ctx, version_id)
        if not version["blob_hash"]:
            raise Invalid("That version is a deletion marker; restore the item instead.")
        if not ctx.blobs.has(version["blob_hash"]):
            raise NotFound("That version's content was pruned and is no longer retained.")
        node = items.get_item(ctx, version["item_id"])
        if node["status"] != "active":
            raise Invalid("Restore the item before restoring one of its versions.")
        ctx.blobs.materialize(version["blob_hash"], safe_join(ctx.workspace, node["path"]))
        add_version(
            ctx, node["id"], version["blob_hash"], "restore",
            author=author, note=f"restored version {version_id}",
        )
        return items.get_item(ctx, node["id"])


def version_bytes(ctx: Ctx, version_id: int) -> bytes:
    version = get_version(ctx, version_id)
    if not version["blob_hash"]:
        raise Invalid("That version has no content.")
    if not ctx.blobs.has(version["blob_hash"]):
        # Pruned: the bytes genuinely do not exist, so this is a 404 rather than
        # a bad request, and callers get a BAError instead of a bare OSError.
        raise NotFound("That version's content was pruned and is no longer retained.")
    return ctx.blobs.read(version["blob_hash"])


def count(ctx: Ctx, item_id: int) -> int:
    return ctx.conn.execute(
        "SELECT COUNT(*) AS n FROM versions WHERE item_id = ?", (int(item_id),)
    ).fetchone()["n"]
