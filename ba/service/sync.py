"""Share to workspace reconciliation.

Sync never writes to the share. For every item it compares three states -- what
is on the share now, what the workspace holds now, and what `sync_base` says
both agreed on last time -- and applies the table in SPEC "Sync".

Two rules shape everything here:

* Conflicts are never auto-resolved. A conflicted item is frozen until the
  administrator picks a side; every other item keeps syncing.
* Share-side moves must not destroy identity. A delete plus an add with the
  same content is a move, and the item keeps its id, ACL record and links.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

from ..blobs import hash_file
from ..db import now, set_setting, tx
from ..errors import Blocked, Invalid, NotFound
from ..paths import norm_relpath, safe_join
from .ctx import Ctx

RESOLUTIONS = ("kept_share", "kept_workspace")


@dataclass
class SyncSummary:
    pulled: list[str] = field(default_factory=list)
    added: list[str] = field(default_factory=list)
    moved: list[str] = field(default_factory=list)
    deleted: list[str] = field(default_factory=list)
    conflicts: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    scanned: int = 0

    def to_dict(self) -> dict:
        return {
            "pulled": self.pulled, "added": self.added, "moved": self.moved,
            "deleted": self.deleted, "conflicts": self.conflicts,
            "skipped": self.skipped, "scanned": self.scanned,
            "changes": len(self.pulled) + len(self.added) + len(self.moved) + len(self.deleted),
        }


# --------------------------------------------------------------- status -----
def status(ctx: Ctx) -> dict:
    row = ctx.conn.execute(
        "SELECT * FROM sync_runs ORDER BY id DESC LIMIT 1"
    ).fetchone()
    last = dict(row) if row else None
    if last and last.get("summary"):
        try:
            last["summary"] = json.loads(last["summary"])
        except ValueError:
            pass
    open_conflicts = ctx.conn.execute(
        "SELECT COUNT(*) AS n FROM conflicts WHERE resolved_at IS NULL"
    ).fetchone()["n"]
    return {
        "last_run": last,
        "open_conflicts": open_conflicts,
        "share_reachable": ctx.fs.reachable(ctx.share),
        "share_path": str(ctx.share),
        "interval_minutes": ctx.cfg.sync_interval_minutes,
        "enabled": ctx.cfg.sync_enabled,
    }


# ----------------------------------------------------------------- scan -----
def _share_state(ctx: Ctx) -> dict[str, dict]:
    """Hash every file on the share.

    An mtime-plus-size fast path is tempting, but `stamp_for_path` records
    whole seconds: a colleague who overwrites a file with the same number of
    bytes inside the second the base was captured leaves both fields identical,
    and that edit would then be invisible for good and silently overwritten at
    the next publish. Content is the only honest answer, so it is always asked
    for. Reading is all it costs; blobs are content addressed, so an unchanged
    file still writes nothing.
    """
    state: dict[str, dict] = {}
    for entry in ctx.fs.scan(ctx.share):
        rel = entry.relpath
        state[rel] = {
            "relpath": rel, "is_dir": entry.is_dir, "mtime": entry.mtime,
            "size": entry.size,
            "hash": None if entry.is_dir else hash_file(ctx.share / rel),
        }
    return state


def _base_rows(ctx: Ctx) -> list[dict]:
    rows = ctx.conn.execute(
        "SELECT s.*, i.status AS item_status, i.is_dir AS item_is_dir, i.name AS item_name, "
        "       i.path AS ws_path "
        "FROM sync_base s JOIN items i ON i.id = s.item_id "
        "WHERE i.parent_id IS NOT NULL"
    ).fetchall()
    return [dict(r) for r in rows]


def _workspace_hash(ctx: Ctx, item_id: int) -> str | None:
    """What the workspace holds now, per the version log."""
    from . import versions

    row = ctx.conn.execute(
        "SELECT blob_hash FROM versions WHERE item_id = ? ORDER BY id DESC LIMIT 1", (item_id,)
    ).fetchone()
    if row is None:
        return versions.current_hash(ctx, item_id)
    return row["blob_hash"]


def _render_targets(ctx: Ctx) -> set[str]:
    """Share paths that publish generates, which sync must not adopt.

    A nav page with `publish_to` set is rendered to `index.html` in that folder
    on the share. Without this, the next sync sees an unknown share path, mints
    a workspace item for it and copies the generated file back in, so publish
    output loops round into the workspace as a hand-editable artifact.
    """
    targets: set[str] = set()
    rows = ctx.conn.execute(
        "SELECT COALESCE(s.base_relpath, i.path) AS folder "
        "FROM nav_pages p JOIN items i ON i.id = p.publish_to "
        "LEFT JOIN sync_base s ON s.item_id = i.id "
        "WHERE p.publish_to IS NOT NULL"
    ).fetchall()
    for row in rows:
        folder = norm_relpath(row["folder"] or "")
        targets.add(f"{folder}/index.html" if folder else "index.html")
    return targets


def _open_conflict_items(ctx: Ctx) -> set[int]:
    return {
        r["item_id"]
        for r in ctx.conn.execute("SELECT item_id FROM conflicts WHERE resolved_at IS NULL")
    }


# ----------------------------------------------------------------- sync -----
def run_sync(ctx: Ctx, *, dry_run: bool = False) -> dict:
    """One reconciliation pass. Returns the summary dict."""
    started = now()
    if not ctx.cfg.has_share:
        _record_run(ctx, started, ok=False, error="no share path is configured")
        raise Blocked("No share path is configured. Run `ba init --share ...` first.")
    if not ctx.fs.reachable(ctx.share):
        _record_run(ctx, started, ok=False, error=f"share not reachable: {ctx.share}")
        raise Blocked(f"Share not reachable: {ctx.share}")

    with ctx.lock:
        base_rows = _base_rows(ctx)
        share = _share_state(ctx)
        frozen = _open_conflict_items(ctx)
        summary = SyncSummary(scanned=len(share))

        plan = _classify(ctx, base_rows, share, frozen)
        if dry_run:
            return {**summary.to_dict(), "plan": plan, "dry_run": True}

        try:
            with tx(ctx.conn):
                _apply(ctx, plan, summary)
                set_setting(ctx.conn, "last_sync_at", started)
        except Exception as exc:  # pragma: no cover - defensive
            _record_run(ctx, started, ok=False, error=f"{type(exc).__name__}: {exc}")
            raise

    out = summary.to_dict()
    _record_run(ctx, started, ok=True, summary=out)
    return out


def _classify(ctx: Ctx, base_rows: list[dict], share: dict[str, dict],
              frozen: set[int]) -> dict:
    """Decide what happens to every item, without touching anything yet."""
    pulls, deletes, conflicts, skips = [], [], [], []
    matched_rels: set[str] = set()

    for base in base_rows:
        rel = base["base_relpath"]
        item_id = base["item_id"]
        if item_id in frozen:
            skips.append({"item_id": item_id, "relpath": rel, "why": "open conflict"})
            matched_rels.add(rel)
            continue

        on_share = share.get(rel)
        ws_deleted = base["item_status"] == "deleted"
        ws_hash = None if base["item_is_dir"] else _workspace_hash(ctx, item_id)
        ws_changed = ws_deleted or (not base["item_is_dir"] and ws_hash != base["base_hash"])

        if on_share is None:
            # Share side is gone. It may be one half of a move; that is settled
            # in the pairing pass below, so only record the candidate here.
            deletes.append({"item_id": item_id, "relpath": rel, "base": base,
                            "ws_changed": ws_changed, "ws_deleted": ws_deleted,
                            "ws_hash": ws_hash})
            continue

        matched_rels.add(rel)
        if on_share["is_dir"] or base["item_is_dir"]:
            continue  # directories carry no content to compare

        share_changed = on_share["hash"] != base["base_hash"]
        if not share_changed:
            continue                       # workspace-only changes wait for publish
        if ws_deleted:
            conflicts.append({"item_id": item_id, "kind": "modify_vs_delete", "relpath": rel,
                              "share_hash": on_share["hash"], "workspace_hash": None})
        elif ws_changed:
            conflicts.append({"item_id": item_id, "kind": "both_modified", "relpath": rel,
                              "share_hash": on_share["hash"], "workspace_hash": ws_hash})
        else:
            pulls.append({"item_id": item_id, "relpath": rel, "share": on_share})

    generated = _render_targets(ctx)
    adds = [share[rel] for rel in sorted(share)
            if rel not in matched_rels and rel not in generated]
    moves, adds, deletes = _detect_moves(adds, deletes)

    for d in deletes:
        if d["ws_changed"] and not d["ws_deleted"]:
            conflicts.append({"item_id": d["item_id"], "kind": "delete_vs_modify",
                              "relpath": d["relpath"], "share_hash": None,
                              "workspace_hash": d["ws_hash"]})
            deletes = [x for x in deletes if x is not d]

    return {"pulls": pulls, "adds": adds, "moves": moves,
            "deletes": [d for d in deletes if not d["ws_changed"] or d["ws_deleted"]],
            "conflicts": conflicts, "skips": skips}


def _detect_moves(adds: list[dict], deletes: list[dict]) -> tuple[list, list, list]:
    """Pair share-side deletes with adds of identical content.

    SPEC: match by content hash, with the file name as the tiebreak when the
    same content appears more than once. A match preserves identity, so the
    ACL record, link rows and history follow the file to its new home.

    The tiebreak runs as its own pass over every candidate before anything is
    paired on content alone. Greedily taking the first same-hash add would let
    a deleted file claim the add belonging to a moved twin: the moved file's
    history and links would land on the deleted one, and the survivor would be
    marked deleted instead.
    """
    by_hash: dict[str, list[dict]] = {}
    for add in adds:
        if not add["is_dir"] and add["hash"]:
            by_hash.setdefault(add["hash"], []).append(add)

    candidates = [
        d for d in deletes
        if not d["base"]["base_is_dir"] and d["base"]["base_hash"] and not d["ws_deleted"]
    ]
    moves, used_adds, used_deletes = [], set(), set()

    def pair(same_name_only: bool) -> None:
        for d in candidates:
            if id(d) in used_deletes:
                continue
            old_name = _leaf(d["relpath"])
            for add in by_hash.get(d["base"]["base_hash"], []):
                if id(add) in used_adds or (same_name_only and _leaf(add["relpath"]) != old_name):
                    continue
                used_adds.add(id(add))
                used_deletes.add(id(d))
                moves.append({"item_id": d["item_id"], "from": d["relpath"],
                              "to": add["relpath"], "share": add,
                              "ws_changed": d["ws_changed"]})
                break

    pair(True)   # a name match claims its partner first
    pair(False)  # then renames, on content alone

    return (
        moves,
        [a for a in adds if id(a) not in used_adds],
        [d for d in deletes if id(d) not in used_deletes],
    )


def _leaf(relpath: str) -> str:
    return relpath.rsplit("/", 1)[-1]


def _apply(ctx: Ctx, plan: dict, summary: SyncSummary) -> None:
    from . import items, versions

    for move in plan["moves"]:
        _apply_share_move(ctx, move)
        summary.moved.append(f"{move['from']} -> {move['to']}")

    for pull in plan["pulls"]:
        item = items.get_item(ctx, pull["item_id"])
        digest, _ = ctx.blobs.put_file(ctx.share / pull["relpath"])
        ctx.blobs.materialize(digest, safe_join(ctx.workspace, item["path"]))
        versions.add_version(ctx, item["id"], digest, "share_sync", note="pulled from share")
        _set_base(ctx, item["id"], digest, pull["share"]["mtime"], pull["relpath"], False)
        summary.pulled.append(pull["relpath"])

    for add in plan["adds"]:
        if _adopt(ctx, add) is not None:
            summary.added.append(add["relpath"])
        else:
            summary.conflicts.append(f"add_vs_add: {add['relpath']}")

    for delete in plan["deletes"]:
        item = items.get_item(ctx, delete["item_id"])
        if item["status"] == "active":
            items.soft_delete(ctx, item["id"])
        ctx.conn.execute("DELETE FROM sync_base WHERE item_id = ?", (item["id"],))
        summary.deleted.append(delete["relpath"])

    for c in plan["conflicts"]:
        _record_conflict(ctx, c)
        summary.conflicts.append(f"{c['kind']}: {c['relpath']}")

    summary.skipped.extend(s["relpath"] for s in plan["skips"])


def _apply_share_move(ctx: Ctx, move: dict) -> None:
    """Follow a share-side move: same id, new parent and name."""
    from . import items

    item = items.get_item(ctx, move["item_id"])
    new_rel = norm_relpath(move["to"])
    parent_rel, _, new_name = new_rel.rpartition("/")
    parent = _ensure_folder_chain(ctx, parent_rel)
    if item["status"] == "active" and not move["ws_changed"]:
        if item["parent_id"] != parent or item["name"] != new_name:
            items.move_item(ctx, item["id"], parent, new_name=new_name)
    _set_base(ctx, item["id"], move["share"]["hash"], move["share"]["mtime"], new_rel, False)


def _adopt(ctx: Ctx, entry: dict) -> int | None:
    """A path that appeared on the share becomes a new item with a fresh id.

    Returns the item id, or None when nothing was adopted because the path
    collided with unpublished workspace work. That case raises a conflict
    rather than picking a winner: both sides created the same path
    independently, and the share copy is a colleague's, not ours to discard.
    """
    from . import items, versions

    rel = norm_relpath(entry["relpath"])
    if not rel:
        return None
    parent_rel, _, name = rel.rpartition("/")
    parent = _ensure_folder_chain(ctx, parent_rel)
    existing = items.find_by_path(ctx, rel)
    if entry["is_dir"]:
        item = existing or items.create_folder(ctx, parent, name)
        _set_base(ctx, item["id"], None, entry["mtime"], rel, True)
        return item["id"]

    digest, _ = ctx.blobs.put_file(ctx.share / rel)
    if existing:
        if existing["is_dir"]:
            _record_conflict(ctx, {"item_id": existing["id"], "kind": "add_vs_add",
                                   "relpath": rel, "share_hash": digest,
                                   "workspace_hash": None,
                                   "detail": "a folder here in the workspace, a file on the share"})
            return None
        ws_hash = _workspace_hash(ctx, existing["id"])
        if ws_hash == digest:
            # Both sides invented the same bytes. Nothing to decide.
            _set_base(ctx, existing["id"], digest, entry["mtime"], rel, False)
            return existing["id"]
        _record_conflict(ctx, {"item_id": existing["id"], "kind": "add_vs_add", "relpath": rel,
                               "share_hash": digest, "workspace_hash": ws_hash,
                               "detail": "created on both sides before this path was published"})
        return None

    item = items.create_file(ctx, parent, name, ctx.blobs.read(digest), origin="share_sync")
    item_id = item["id"]
    versions_row = versions.current_version(ctx, item_id)
    assert versions_row and versions_row["origin"] == "share_sync"
    _set_base(ctx, item_id, digest, entry["mtime"], rel, False)
    return item_id


def _ensure_folder_chain(ctx: Ctx, relpath: str) -> int:
    """Return the item id for a workspace folder path, creating it if needed."""
    from . import items

    rel = norm_relpath(relpath)
    node = items.ensure_root(ctx)
    if not rel:
        return node["id"]
    walked = ""
    for part in rel.split("/"):
        walked = f"{walked}/{part}" if walked else part
        found = items.find_by_path(ctx, walked)
        node = found or items.create_folder(ctx, node["id"], part)
    return node["id"]


def _set_base(ctx: Ctx, item_id: int, base_hash: str | None, mtime: str,
              relpath: str, is_dir: bool) -> None:
    ctx.conn.execute(
        "INSERT INTO sync_base(item_id, base_hash, base_mtime, base_relpath, base_is_dir) "
        "VALUES(?,?,?,?,?) ON CONFLICT(item_id) DO UPDATE SET "
        "base_hash = excluded.base_hash, base_mtime = excluded.base_mtime, "
        "base_relpath = excluded.base_relpath, base_is_dir = excluded.base_is_dir",
        (int(item_id), base_hash, mtime, norm_relpath(relpath), 1 if is_dir else 0),
    )


def _record_conflict(ctx: Ctx, c: dict) -> None:
    existing = ctx.conn.execute(
        "SELECT id FROM conflicts WHERE item_id = ? AND resolved_at IS NULL", (c["item_id"],)
    ).fetchone()
    if existing:
        return
    ctx.conn.execute(
        "INSERT INTO conflicts(item_id, kind, share_hash, workspace_hash, share_relpath, "
        "detail, detected_at) VALUES(?,?,?,?,?,?,?)",
        (c["item_id"], c["kind"], c.get("share_hash"), c.get("workspace_hash"),
         c["relpath"], c.get("detail"), now()),
    )


def _record_run(ctx: Ctx, started: str, *, ok: bool, summary: dict | None = None,
                error: str | None = None) -> None:
    ctx.conn.execute(
        "INSERT INTO sync_runs(started_at, finished_at, ok, summary, error) VALUES(?,?,?,?,?)",
        (started, now(), 1 if ok else 0, json.dumps(summary) if summary else None, error),
    )


# ------------------------------------------------------------ conflicts -----
def get_conflicts(ctx: Ctx, *, include_resolved: bool = False) -> list[dict]:
    sql = ("SELECT c.*, i.name AS item_name, i.path AS workspace_path, i.status AS item_status "
           "FROM conflicts c JOIN items i ON i.id = c.item_id")
    if not include_resolved:
        sql += " WHERE c.resolved_at IS NULL"
    sql += " ORDER BY c.id DESC"
    return [dict(r) for r in ctx.conn.execute(sql)]


def get_conflict(ctx: Ctx, conflict_id: int) -> dict:
    row = ctx.conn.execute(
        "SELECT c.*, i.name AS item_name, i.path AS workspace_path, i.status AS item_status "
        "FROM conflicts c JOIN items i ON i.id = c.item_id WHERE c.id = ?",
        (int(conflict_id),),
    ).fetchone()
    if not row:
        raise NotFound(f"No conflict {conflict_id}.")
    return dict(row)


def conflict_side_bytes(ctx: Ctx, conflict_id: int, side: str) -> bytes:
    """Content of one side, so the UI can show and download both."""
    c = get_conflict(ctx, conflict_id)
    digest = c["share_hash"] if side == "share" else c["workspace_hash"]
    if not digest:
        raise Invalid(f"The {side} side of this conflict has no content.")
    if not ctx.blobs.has(digest) and side == "share":
        ctx.blobs.put_file(ctx.share / c["share_relpath"])
    return ctx.blobs.read(digest)


def resolve_conflict(ctx: Ctx, conflict_id: int, resolution: str,
                     *, author: str | None = None) -> dict:
    """Pick a side. The losing version stays in history either way."""
    from . import items, versions

    if resolution not in RESOLUTIONS:
        raise Invalid(f"Resolution must be one of {RESOLUTIONS}.")

    with ctx.lock, tx(ctx.conn):
        c = get_conflict(ctx, conflict_id)
        if c["resolved_at"]:
            raise Invalid("That conflict is already resolved.")
        item = items.get_item(ctx, c["item_id"])
        rel = c["share_relpath"]

        if resolution == "kept_share":
            if c["kind"] == "delete_vs_modify":
                # The share dropped it; honour that and keep our edit in history.
                if item["status"] == "active":
                    items.soft_delete(ctx, item["id"], author=author)
                ctx.conn.execute("DELETE FROM sync_base WHERE item_id = ?", (item["id"],))
            else:
                if item["status"] == "deleted":
                    items.restore_item(ctx, item["id"], author=author)
                    item = items.get_item(ctx, item["id"])
                digest, _ = ctx.blobs.put_file(ctx.share / rel)
                ctx.blobs.materialize(digest, safe_join(ctx.workspace, item["path"]))
                versions.add_version(ctx, item["id"], digest, "conflict_resolution",
                                     author=author, note="kept the share version")
                _set_base(ctx, item["id"], digest, _share_mtime(ctx, rel), rel, False)
        else:
            # Keep what the workspace holds. Rebasing onto the share's current
            # state is what makes publish show this item as an intended overwrite.
            share_file = ctx.share / rel
            if share_file.exists():
                digest, _ = ctx.blobs.put_file(share_file)
                _set_base(ctx, item["id"], digest, _share_mtime(ctx, rel), rel, False)
                versions.add_version(ctx, item["id"], digest, "conflict_resolution",
                                     author=author, note="share version kept in history only")
                _restore_workspace_content(ctx, item, c["workspace_hash"])
            else:
                # The share dropped the file and we are keeping ours. Dropping
                # the base row leaves the item looking exactly like one the
                # workspace created, so publish re-creates it there. Keeping a
                # hollow base row instead would re-raise this same conflict on
                # the very next pass, forever.
                ctx.conn.execute("DELETE FROM sync_base WHERE item_id = ?", (item["id"],))

        ctx.conn.execute(
            "UPDATE conflicts SET resolved_at = ?, resolution = ? WHERE id = ?",
            (now(), resolution, conflict_id),
        )
        return get_conflict(ctx, conflict_id)


def _restore_workspace_content(ctx: Ctx, item: dict, ws_hash: str | None) -> None:
    """Re-assert the workspace side after logging the share version."""
    from . import versions

    if not ws_hash or item["status"] != "active":
        return
    ctx.blobs.materialize(ws_hash, safe_join(ctx.workspace, item["path"]))
    versions.add_version(ctx, item["id"], ws_hash, "conflict_resolution",
                         note="kept the workspace version")


def _share_mtime(ctx: Ctx, relpath: str) -> str:
    p = Path(ctx.share) / relpath
    if not p.exists():
        return now()
    from ..db import stamp_for_path

    return stamp_for_path(p)
