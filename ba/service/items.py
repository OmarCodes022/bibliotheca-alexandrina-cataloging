"""Item identity, tree reads, and structural writes.

Every metadata record in the system hangs off `items.id`. `items.path` is a
cache of the derived relpath and is rewritten whenever an ancestor moves; it
is never authoritative and never a key.
"""

from __future__ import annotations

from pathlib import Path
from typing import BinaryIO, Iterable

from ..db import now, tx
from ..errors import Conflict, Invalid, NotFound
from ..paths import join_rel, norm_relpath, safe_join, validate_name
from .ctx import Ctx

ROOT_NAME = ""


# ---------------------------------------------------------------- reads -----
def get_root(ctx: Ctx) -> dict:
    row = ctx.conn.execute(
        "SELECT * FROM items WHERE parent_id IS NULL ORDER BY id LIMIT 1"
    ).fetchone()
    if not row:
        raise NotFound("No root item: the share has not been imported yet.")
    return dict(row)


def ensure_root(ctx: Ctx) -> dict:
    try:
        return get_root(ctx)
    except NotFound:
        stamp = now()
        cur = ctx.conn.execute(
            "INSERT INTO items(parent_id, name, is_dir, status, path, created_at, updated_at) "
            "VALUES(NULL, '', 1, 'active', '', ?, ?)",
            (stamp, stamp),
        )
        return get_item(ctx, cur.lastrowid)


def get_item(ctx: Ctx, item_id: int) -> dict:
    row = ctx.conn.execute("SELECT * FROM items WHERE id = ?", (int(item_id),)).fetchone()
    if not row:
        raise NotFound(f"No item {item_id}.")
    return dict(row)


def find_by_path(ctx: Ctx, relpath: str, *, include_deleted: bool = False) -> dict | None:
    rel = norm_relpath(relpath)
    sql = "SELECT * FROM items WHERE path = ?"
    if not include_deleted:
        sql += " AND status = 'active'"
    row = ctx.conn.execute(sql + " ORDER BY status = 'active' DESC, id LIMIT 1", (rel,)).fetchone()
    return dict(row) if row else None


def list_children(ctx: Ctx, parent_id: int, *, include_deleted: bool = False) -> list[dict]:
    sql = "SELECT * FROM items WHERE parent_id = ?"
    if not include_deleted:
        sql += " AND status = 'active'"
    sql += " ORDER BY is_dir DESC, name COLLATE NOCASE"
    return [dict(r) for r in ctx.conn.execute(sql, (int(parent_id),))]


def get_tree(ctx: Ctx, item_id: int | None = None, depth: int = 1,
             *, include_deleted: bool = False) -> dict:
    """Nested dict of the subtree rooted at `item_id`, `depth` levels deep."""
    root = get_item(ctx, item_id) if item_id is not None else ensure_root(ctx)

    def build(node: dict, remaining: int) -> dict:
        out = dict(node)
        if node["is_dir"] and remaining > 0:
            out["children"] = [
                build(c, remaining - 1)
                for c in list_children(ctx, node["id"], include_deleted=include_deleted)
            ]
        elif node["is_dir"]:
            out["children"] = None  # not expanded
        return out

    return build(root, max(0, int(depth)))


def find_items(ctx: Ctx, query: str, *, limit: int = 50, include_deleted: bool = False) -> list[dict]:
    q = f"%{(query or '').strip()}%"
    sql = "SELECT * FROM items WHERE (name LIKE ? OR path LIKE ?)"
    if not include_deleted:
        sql += " AND status = 'active'"
    sql += " AND parent_id IS NOT NULL ORDER BY is_dir DESC, path LIMIT ?"
    return [dict(r) for r in ctx.conn.execute(sql, (q, q, int(limit)))]


def ancestors(ctx: Ctx, item_id: int) -> list[dict]:
    """Root-first chain of ancestors, excluding the item itself."""
    chain: list[dict] = []
    node = get_item(ctx, item_id)
    while node["parent_id"] is not None:
        node = get_item(ctx, node["parent_id"])
        chain.append(node)
    chain.reverse()
    return chain


def descendants(ctx: Ctx, item_id: int, *, include_deleted: bool = False) -> list[dict]:
    """Every item beneath `item_id`, parents before children."""
    out: list[dict] = []
    frontier = [int(item_id)]
    while frontier:
        nxt: list[int] = []
        for pid in frontier:
            for child in list_children(ctx, pid, include_deleted=include_deleted):
                out.append(child)
                if child["is_dir"]:
                    nxt.append(child["id"])
        frontier = nxt
    return out


def item_path(ctx: Ctx, item_id: int) -> str:
    return get_item(ctx, item_id)["path"]


def abs_path(ctx: Ctx, item_id: int) -> Path:
    return safe_join(ctx.workspace, item_path(ctx, item_id))


def derive_path(ctx: Ctx, item_id: int) -> str:
    """Recompute a path from parent links, ignoring the cache."""
    node = get_item(ctx, item_id)
    parts: list[str] = []
    while node["parent_id"] is not None:
        parts.append(node["name"])
        node = get_item(ctx, node["parent_id"])
    return "/".join(reversed(parts))


# --------------------------------------------------------------- writes -----
def _require_dir(ctx: Ctx, item_id: int) -> dict:
    node = get_item(ctx, item_id)
    if not node["is_dir"]:
        raise Invalid(f"Item {item_id} is a file, not a folder.")
    if node["status"] != "active":
        raise Invalid(f"Item {item_id} is deleted.")
    return node


def _check_free(ctx: Ctx, parent_id: int, name: str, *, ignore_id: int | None = None) -> None:
    row = ctx.conn.execute(
        "SELECT id FROM items WHERE parent_id = ? AND name = ? AND status = 'active'"
        " AND id IS NOT ?",
        (int(parent_id), name, ignore_id),
    ).fetchone()
    if row:
        raise Conflict(f"'{name}' already exists here.")


def _insert(ctx: Ctx, parent_id: int, name: str, is_dir: bool) -> int:
    stamp = now()
    parent_path = get_item(ctx, parent_id)["path"]
    cur = ctx.conn.execute(
        "INSERT INTO items(parent_id, name, is_dir, status, path, created_at, updated_at) "
        "VALUES(?,?,?,'active',?,?,?)",
        (int(parent_id), name, 1 if is_dir else 0, join_rel(parent_path, name), stamp, stamp),
    )
    return int(cur.lastrowid)


def _touch(ctx: Ctx, item_id: int) -> None:
    ctx.conn.execute("UPDATE items SET updated_at = ? WHERE id = ?", (now(), int(item_id)))


def refresh_paths(ctx: Ctx, item_id: int) -> None:
    """Rewrite the cached path of an item and everything beneath it."""
    node = get_item(ctx, item_id)
    parent_path = "" if node["parent_id"] is None else get_item(ctx, node["parent_id"])["path"]
    new_path = join_rel(parent_path, node["name"]) if node["parent_id"] is not None else ""
    ctx.conn.execute("UPDATE items SET path = ? WHERE id = ?", (new_path, node["id"]))
    if node["is_dir"]:
        for child in list_children(ctx, node["id"], include_deleted=True):
            refresh_paths(ctx, child["id"])


def create_folder(ctx: Ctx, parent_id: int, name: str) -> dict:
    validate_name(name)
    with ctx.lock, tx(ctx.conn):
        _require_dir(ctx, parent_id)
        _check_free(ctx, parent_id, name)
        item_id = _insert(ctx, parent_id, name, True)
        safe_join(ctx.workspace, item_path(ctx, item_id)).mkdir(parents=True, exist_ok=True)
        return get_item(ctx, item_id)


def create_file(ctx: Ctx, parent_id: int, name: str, data: bytes | BinaryIO,
                *, author: str | None = None, origin: str = "workspace_edit") -> dict:
    """Create a new file item and its first version."""
    from . import versions

    validate_name(name)
    with ctx.lock, tx(ctx.conn):
        _require_dir(ctx, parent_id)
        _check_free(ctx, parent_id, name)
        item_id = _insert(ctx, parent_id, name, False)
        digest, _size = _store(ctx, data)
        ctx.blobs.materialize(digest, safe_join(ctx.workspace, item_path(ctx, item_id)))
        versions.add_version(ctx, item_id, digest, origin, author=author)
        _index_links(ctx, item_id)
        return get_item(ctx, item_id)


def replace_content(ctx: Ctx, item_id: int, data: bytes | BinaryIO,
                    *, author: str | None = None, origin: str = "workspace_edit",
                    note: str | None = None) -> dict:
    from . import versions

    with ctx.lock, tx(ctx.conn):
        node = get_item(ctx, item_id)
        if node["is_dir"]:
            raise Invalid("Cannot replace the content of a folder.")
        digest, _size = _store(ctx, data)
        ctx.blobs.materialize(digest, safe_join(ctx.workspace, node["path"]))
        versions.add_version(ctx, item_id, digest, origin, author=author, note=note)
        _index_links(ctx, item_id)
        _touch(ctx, item_id)
        return get_item(ctx, item_id)


def rename_item(ctx: Ctx, item_id: int, new_name: str) -> dict:
    validate_name(new_name)
    with ctx.lock, tx(ctx.conn):
        node = get_item(ctx, item_id)
        if node["parent_id"] is None:
            raise Invalid("The root cannot be renamed.")
        if node["name"] == new_name:
            return node
        _check_free(ctx, node["parent_id"], new_name, ignore_id=node["id"])
        old_abs = safe_join(ctx.workspace, node["path"])
        ctx.conn.execute(
            "UPDATE items SET name = ?, updated_at = ? WHERE id = ?", (new_name, now(), node["id"])
        )
        refresh_paths(ctx, node["id"])
        _move_on_disk(ctx, old_abs, safe_join(ctx.workspace, item_path(ctx, item_id)),
                      is_dir=bool(node["is_dir"]))
        return get_item(ctx, item_id)


def move_item(ctx: Ctx, item_id: int, new_parent_id: int, *, new_name: str | None = None) -> dict:
    with ctx.lock, tx(ctx.conn):
        node = get_item(ctx, item_id)
        if node["parent_id"] is None:
            raise Invalid("The root cannot be moved.")
        _require_dir(ctx, new_parent_id)
        if int(new_parent_id) == node["id"] or _is_ancestor(ctx, node["id"], int(new_parent_id)):
            raise Invalid("Cannot move a folder inside itself.")
        name = new_name or node["name"]
        validate_name(name)
        _check_free(ctx, new_parent_id, name, ignore_id=node["id"])
        old_abs = safe_join(ctx.workspace, node["path"])
        ctx.conn.execute(
            "UPDATE items SET parent_id = ?, name = ?, updated_at = ? WHERE id = ?",
            (int(new_parent_id), name, now(), node["id"]),
        )
        refresh_paths(ctx, node["id"])
        _move_on_disk(ctx, old_abs, safe_join(ctx.workspace, item_path(ctx, item_id)),
                      is_dir=bool(node["is_dir"]))
        return get_item(ctx, item_id)


def soft_delete(ctx: Ctx, item_id: int, *, author: str | None = None) -> dict:
    """Mark deleted and remove from the workspace disk. Content stays in blobs."""
    from . import versions

    with ctx.lock, tx(ctx.conn):
        node = get_item(ctx, item_id)
        if node["parent_id"] is None:
            raise Invalid("The root cannot be deleted.")
        if node["status"] == "deleted":
            return node
        # `descendants` without include_deleted skips anything already gone, and
        # the batch id lets restore resurrect exactly this cascade and no more.
        targets = [node, *descendants(ctx, item_id)]
        abs_target = safe_join(ctx.workspace, node["path"])
        stamp = now()
        batch = (ctx.conn.execute("SELECT COALESCE(MAX(del_batch), 0) + 1 AS n FROM items")
                 .fetchone()["n"])
        for t in targets:
            ctx.conn.execute(
                "UPDATE items SET status = 'deleted', updated_at = ?, del_batch = ? WHERE id = ?",
                (stamp, batch, t["id"]),
            )
            if not t["is_dir"]:
                versions.add_tombstone(ctx, t["id"], author=author)
        _remove_from_disk(abs_target)
        return get_item(ctx, item_id)


def restore_item(ctx: Ctx, item_id: int, *, author: str | None = None) -> dict:
    """Undo a soft delete, re-materializing content from the last live version."""
    from . import versions

    with ctx.lock, tx(ctx.conn):
        node = get_item(ctx, item_id)
        if node["status"] == "active":
            return node
        for anc in ancestors(ctx, item_id):
            if anc["status"] == "deleted":
                raise Conflict(
                    f"Restore '{anc['name']}' first: this item's folder is deleted."
                )
        _check_free(ctx, node["parent_id"], node["name"], ignore_id=node["id"])
        batch = node["del_batch"]
        stamp = now()
        targets = [node] + [
            d for d in descendants(ctx, item_id, include_deleted=True)
            if d["status"] == "deleted" and batch is not None and d["del_batch"] == batch
        ]
        for t in targets:
            ctx.conn.execute(
                "UPDATE items SET status = 'active', updated_at = ?, del_batch = NULL WHERE id = ?",
                (stamp, t["id"]),
            )
            _materialize(ctx, t["id"], versions)
        return get_item(ctx, item_id)


def _materialize(ctx: Ctx, item_id: int, versions) -> None:
    node = get_item(ctx, item_id)
    target = safe_join(ctx.workspace, node["path"])
    if node["is_dir"]:
        target.mkdir(parents=True, exist_ok=True)
        return
    digest = versions.current_hash(ctx, item_id)
    if digest and ctx.blobs.has(digest):
        ctx.blobs.materialize(digest, target)
    else:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.touch()


# ------------------------------------------------------------- helpers ------
def _index_links(ctx: Ctx, item_id: int) -> None:
    """Keep the link graph current for any document we can read links out of.

    Publish rewrites id links using the `links` table, so a document that was
    uploaded with id links but never opened in the link editor would otherwise
    publish with dead `ba-item:` URLs. Indexing on write keeps the table
    authoritative without scanning the whole tree at publish time.

    Best effort by design: an unreadable or malformed document must not block
    the upload that carries it.
    """
    from . import links

    try:
        links.scan_document(ctx, item_id)
    except Exception:  # noqa: BLE001 - a bad document is not a failed write
        pass


def _store(ctx: Ctx, data: bytes | BinaryIO) -> tuple[str, int]:
    if isinstance(data, (bytes, bytearray)):
        return ctx.blobs.put_bytes(bytes(data))
    if isinstance(data, (str, Path)):
        return ctx.blobs.put_file(data)
    return ctx.blobs.put_stream(data)


def _is_ancestor(ctx: Ctx, maybe_ancestor: int, item_id: int) -> bool:
    node = get_item(ctx, item_id)
    while node["parent_id"] is not None:
        if node["parent_id"] == int(maybe_ancestor):
            return True
        node = get_item(ctx, node["parent_id"])
    return False


def _move_on_disk(ctx: Ctx, old_abs: Path, new_abs: Path, *, is_dir: bool) -> None:
    """Follow a DB structural change on disk, tolerating a missing source.

    A missing source means the workspace drifted (a sync pull is mid-flight,
    or a restore has not materialized yet); recreate rather than fail, since
    the database is the authority and the file will be re-materialized.
    """
    import shutil

    new_abs.parent.mkdir(parents=True, exist_ok=True)
    if old_abs.exists():
        shutil.move(str(old_abs), str(new_abs))
    elif is_dir:
        new_abs.mkdir(parents=True, exist_ok=True)


def _remove_from_disk(p: Path) -> None:
    import shutil

    if p.is_dir():
        shutil.rmtree(p, ignore_errors=True)
    elif p.exists():
        p.unlink()


def walk_active(ctx: Ctx) -> Iterable[dict]:
    """Every active item except the root, parents before children."""
    yield from descendants(ctx, ensure_root(ctx)["id"])
