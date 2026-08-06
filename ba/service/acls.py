"""ACL records: what was captured, and what publish will have to reapply.

We never author descriptors, only store them and make one judgement:
`has_explicit`. Inherited-only items are deliberately given nothing at publish,
so they inherit naturally wherever the restructure puts them.
"""

from __future__ import annotations

from ..acl import has_explicit, summarize, trustees
from ..db import now, tx
from ..errors import Invalid
from . import items
from .ctx import Ctx


def get_acl(ctx: Ctx, item_id: int) -> dict | None:
    row = ctx.conn.execute(
        "SELECT * FROM acl_records WHERE item_id = ?", (int(item_id),)
    ).fetchone()
    return _decorate(dict(row)) if row else None


def set_acl(ctx: Ctx, item_id: int, sddl: str) -> dict:
    """Store a descriptor for an item, recomputing whether it is explicit."""
    sddl = (sddl or "").strip()
    if not sddl:
        raise Invalid("A security descriptor must not be empty.")
    with ctx.lock, tx(ctx.conn):
        items.get_item(ctx, item_id)  # raises NotFound
        ctx.conn.execute(
            "INSERT INTO acl_records(item_id, sddl, has_explicit, captured_at) VALUES(?,?,?,?) "
            "ON CONFLICT(item_id) DO UPDATE SET sddl = excluded.sddl, "
            "has_explicit = excluded.has_explicit, captured_at = excluded.captured_at",
            (int(item_id), sddl, 1 if has_explicit(sddl) else 0, now()),
        )
        return get_acl(ctx, item_id)


def capture_from_dump(ctx: Ctx, dump, *, relpath_of=None) -> int:
    """Match a whole-tree descriptor dump onto items by path. Returns rows written.

    `relpath_of` maps an item row to the path it had in the dump, which differs
    from the cached path once the workspace has been restructured. Items the
    dump says nothing about get no record at all.
    """
    stamp = now()
    payload = []
    for row in ctx.conn.execute("SELECT id, path FROM items WHERE status = 'active'"):
        rel = relpath_of(dict(row)) if relpath_of else row["path"]
        if rel is None:
            continue
        sddl = dump.get(rel)
        if not sddl:
            continue
        payload.append((row["id"], sddl, 1 if has_explicit(sddl) else 0, stamp))
    ctx.conn.executemany(
        "INSERT INTO acl_records(item_id, sddl, has_explicit, captured_at) VALUES(?,?,?,?) "
        "ON CONFLICT(item_id) DO UPDATE SET sddl = excluded.sddl, "
        "has_explicit = excluded.has_explicit, captured_at = excluded.captured_at",
        payload,
    )
    return len(payload)


def explicit_items(ctx: Ctx) -> list[dict]:
    """Active items whose descriptor must be reapplied at publish."""
    rows = ctx.conn.execute(
        "SELECT i.*, a.sddl, a.has_explicit, a.captured_at FROM items i "
        "JOIN acl_records a ON a.item_id = i.id "
        "WHERE a.has_explicit = 1 AND i.status = 'active' ORDER BY i.path"
    )
    return [_decorate(dict(r)) for r in rows]


def _decorate(rec: dict) -> dict:
    """Attach the human-readable bits the permissions diff section shows."""
    rec["summary"] = summarize(rec["sddl"])
    rec["trustees"] = trustees(rec["sddl"])
    return rec
