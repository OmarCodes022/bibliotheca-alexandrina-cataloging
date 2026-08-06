"""Publish: workspace to share, reviewed and reversible.

Publish is the only operation in the system that writes to the share, so it is
built to be refused rather than to be fast:

* It always syncs first. Applying a restructure on top of stale knowledge of
  the share is how a colleague's edit gets silently overwritten, so open
  conflicts stop the pipeline dead.
* The administrator confirms a diff, not a request. `build_diff` hands out a
  `confirm_token` hashed from the diff content; `run_publish` refuses any token
  that no longer describes the workspace. What was reviewed is what is applied.
* Everything is snapshotted before the first byte moves, so `rollback` exists.

The diff is a three-way comparison like sync's, read the other way round: each
item's current workspace state against its `sync_base` row, which records where
the item lives on the share right now (`base_relpath`) and what the share holds
there (`base_hash`).

    no sync_base row            -> create
    row, item deleted or gone   -> delete
    base_relpath != item path   -> move (rename when only the last segment moved)
    base_hash != workspace hash -> content change

One consequence worth stating: documents carrying id links are rewritten into
share-relative paths on the way out (SPEC step 6), so what the share holds is
deliberately not byte-identical to the workspace copy. Their `sync_base` hash
is the published form, which keeps sync quiet, and it also means such documents
appear in every diff's content section. That is honest: they will indeed be
rewritten again.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import time
from dataclasses import dataclass
from pathlib import Path

from ..blobs import hash_file
from ..db import now, set_setting, stamp_for_path, tx
from ..errors import BackendError, BAError, Blocked, NotFound
from ..paths import safe_join
from . import acls, importer, items, sync, versions
from .ctx import Ctx

try:  # P4 is built in parallel; publish has to work before it lands.
    from . import links
except ImportError:  # pragma: no cover - only while links is unwritten
    links = None

try:
    from . import navpages
except ImportError:  # pragma: no cover - only while navpages is unwritten
    navpages = None

TREE = "share"              # the copied tree inside a snapshot folder
ACL_DUMP = "acls.sddl"      # the descriptor dump beside it
STRUCTURE_KINDS = ("create", "move", "rename", "delete")
INDEX_NAME = "index.html"


@dataclass
class Change:
    """One item's workspace state measured against its share base."""

    item_id: int
    kind: str                       # create|move|rename|delete|unchanged
    is_dir: bool
    name: str
    parent_id: int | None = None
    new_rel: str | None = None      # where it goes on the share
    old_rel: str | None = None      # where the share holds it now
    base_hash: str | None = None
    new_hash: str | None = None
    content_changed: bool = False

    @property
    def moved(self) -> bool:
        return bool(self.old_rel and self.new_rel and self.old_rel != self.new_rel)


# ------------------------------------------------------------ collecting ----
def _dirname(rel: str) -> str:
    """Parent of a share relpath, without normalizing.

    Deliberately not `paths.parent_rel`: the diff must be able to describe a
    crafted path so the review screen can show it, and `safe_join` is what
    refuses it later.
    """
    return rel.rsplit("/", 1)[0] if "/" in rel else ""


def _workspace_hash(ctx: Ctx, item_id: int) -> str | None:
    row = ctx.conn.execute(
        "SELECT blob_hash FROM versions WHERE item_id = ? ORDER BY id DESC LIMIT 1",
        (int(item_id),),
    ).fetchone()
    if row and row["blob_hash"]:
        return row["blob_hash"]
    return versions.current_hash(ctx, item_id)


def _collect(ctx: Ctx) -> list[Change]:
    """Every item as a Change, including unchanged ones.

    Unchanged items are kept because apply needs to know which share paths are
    still occupied before it deletes anything.
    """
    rows = ctx.conn.execute(
        "SELECT i.id, i.parent_id, i.name, i.is_dir, i.status, i.path, "
        "       s.base_hash, s.base_relpath, s.base_is_dir "
        "FROM items i LEFT JOIN sync_base s ON s.item_id = i.id "
        "WHERE i.parent_id IS NOT NULL ORDER BY i.path"
    ).fetchall()
    out = [c for c in (_classify(ctx, dict(r)) for r in rows) if c is not None]
    out.extend(_orphan_deletes(ctx))
    return out


def _classify(ctx: Ctx, r: dict) -> Change | None:
    if r["status"] != "active":
        if r["base_relpath"] is None:
            return None  # created and deleted again before it ever shipped
        return Change(r["id"], "delete", bool(r["base_is_dir"]), r["name"],
                      parent_id=r["parent_id"], old_rel=r["base_relpath"],
                      base_hash=r["base_hash"])

    new_rel = r["path"]
    new_hash = None if r["is_dir"] else _workspace_hash(ctx, r["id"])
    if r["base_relpath"] is None:
        return Change(r["id"], "create", bool(r["is_dir"]), r["name"],
                      parent_id=r["parent_id"], new_rel=new_rel, new_hash=new_hash,
                      content_changed=not r["is_dir"])

    old_rel = r["base_relpath"]
    kind = "unchanged"
    if old_rel != new_rel:
        kind = "rename" if _dirname(old_rel) == _dirname(new_rel) else "move"
    return Change(r["id"], kind, bool(r["is_dir"]), r["name"], parent_id=r["parent_id"],
                  new_rel=new_rel, old_rel=old_rel, base_hash=r["base_hash"],
                  new_hash=new_hash,
                  content_changed=not r["is_dir"] and new_hash != r["base_hash"])


def _orphan_deletes(ctx: Ctx) -> list[Change]:
    """Base rows whose item row has vanished. The share copy must go too."""
    rows = ctx.conn.execute(
        "SELECT s.* FROM sync_base s LEFT JOIN items i ON i.id = s.item_id WHERE i.id IS NULL"
    ).fetchall()
    return [
        Change(r["item_id"], "delete", bool(r["base_is_dir"]),
               r["base_relpath"].rsplit("/", 1)[-1], old_rel=r["base_relpath"],
               base_hash=r["base_hash"])
        for r in rows
    ]


# ------------------------------------------------------------------ diff ----
def build_diff(ctx: Ctx, *, resync: bool = True) -> dict:
    """The four-section review screen, plus the token that authorizes it.

    `resync` runs a sync pass first so the diff describes the share as it is
    now. `run_publish` turns it off because it has just synced itself.
    """
    notes = _resync(ctx) if resync else []
    return _assemble(ctx, _collect(ctx), notes)


def _resync(ctx: Ctx) -> list[str]:
    try:
        sync.run_sync(ctx)
        return []
    except BAError as exc:
        return [f"The pre-publish sync did not run: {exc}"]


def _assemble(ctx: Ctx, changes: list[Change], notes: list[str]) -> dict:
    root_id = _root_id(ctx)
    path_by_id = {c.item_id: c.new_rel for c in changes if c.new_rel is not None}

    structure = _structure_section(changes)
    content = _content_section(ctx, changes)
    permissions = _permissions_section(ctx, changes, root_id)
    link_rows, link_notes = _links_section(ctx, path_by_id)
    sections = {"structure": structure, "content": content,
                "permissions": permissions, "links": link_rows}

    open_conflicts = ctx.conn.execute(
        "SELECT COUNT(*) AS n FROM conflicts WHERE resolved_at IS NULL"
    ).fetchone()["n"]
    reasons: list[str] = []
    if root_id is None:
        reasons.append("Nothing has been imported yet, so there is nothing to publish.")
    if open_conflicts:
        reasons.append(f"{open_conflicts} open conflict(s) must be resolved before publishing.")
    if not ctx.fs.reachable(ctx.share):
        reasons.append(f"The share is not reachable: {ctx.share}")

    counts = _counts(structure, content, permissions, link_rows)
    probe = importer.probe_status(ctx)
    if probe["ok"] is False:
        notes = [*notes, "The rights probe failed: permissions will NOT be reapplied."]

    return {
        **sections,
        "meta": {
            "blocked": bool(reasons),
            "reasons": reasons,
            "notes": [*notes, *link_notes],
            "open_conflicts": open_conflicts,
            "confirm_token": _token(sections),
            "delete_count": counts["deletes"],
            "counts": counts,
            "probe": probe,
            "share_path": str(ctx.share),
            "generated_at": now(),
        },
    }


def _root_id(ctx: Ctx) -> int | None:
    try:
        return items.get_root(ctx)["id"]
    except NotFound:
        return None


def _counts(structure, content, permissions, link_rows) -> dict:
    by_kind = {k: 0 for k in STRUCTURE_KINDS}
    for e in structure:
        by_kind[e["kind"]] += 1
    docs = sum(1 for e in link_rows if e["kind"] == "document")
    return {
        "creates": by_kind["create"], "moves": by_kind["move"],
        "renames": by_kind["rename"], "deletes": by_kind["delete"],
        "structure": len(structure), "content": len(content),
        "permissions": len(permissions), "links": docs,
        "nav_pages": len(link_rows) - docs,
        "total": len(structure) + len(content),
    }


def _token(sections: dict) -> str:
    """Fingerprint of the reviewed diff.

    `run_publish` compares this against the token the administrator was shown.
    Any change to the workspace between review and confirm changes the hash and
    the publish is refused, which is the whole point.
    """
    blob = json.dumps(sections, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:32]


# -------------------------------------------------------------- sections ----
def _structure_section(changes: list[Change]) -> list[dict]:
    """Creates, moves, renames and deletes, with deletes sorted last.

    Deletes are the only irreversible half of a publish, so the UI lists them
    loudest; sorting them to the end of the list is half of that job and
    `meta["delete_count"]` is the other half.
    """
    out = [
        {"kind": c.kind, "item_id": c.item_id, "name": c.name, "is_dir": c.is_dir,
         "path": c.new_rel or c.old_rel, "from": c.old_rel, "to": c.new_rel}
        for c in changes if c.kind in STRUCTURE_KINDS
    ]
    out.sort(key=lambda e: (e["kind"] == "delete", e["path"] or ""))
    return out


def _content_section(ctx: Ctx, changes: list[Change]) -> list[dict]:
    """Modified files, each carrying the provenance of the version being sent.

    Creates are structure, not content: they are already listed there, and a
    file that has never been on the share has nothing to be modified against.
    """
    out = []
    for c in changes:
        if c.is_dir or c.kind == "delete" or not c.content_changed or c.old_rel is None:
            continue
        version = versions.current_version(ctx, c.item_id) or {}
        out.append({
            "item_id": c.item_id, "name": c.name, "path": c.new_rel,
            "from": c.old_rel, "to": c.new_rel, "moved": c.moved,
            "base_hash": c.base_hash, "new_hash": c.new_hash,
            "size": ctx.blobs.size(c.new_hash) if c.new_hash else 0,
            "origin": version.get("origin"), "author": version.get("author"),
            "version_at": version.get("created_at"),
            "version_count": versions.count(ctx, c.item_id),
        })
    out.sort(key=lambda e: e["path"] or "")
    return out


def _touched_ids(changes: list[Change]) -> set[int]:
    """Items this publish will write or relocate on the share.

    An item that is neither moved nor rewritten keeps the descriptor the share
    already holds for it: there is nothing to reapply and nothing to review.
    Anything else is in play, because landing a file at a path it did not
    previously occupy is exactly when it inherits something new.
    """
    return {
        c.item_id for c in changes
        if c.kind in ("create", "move", "rename") or c.content_changed
    }


def _permissions_section(ctx: Ctx, changes: list[Change], root_id: int | None) -> list[dict]:
    """Items whose explicit descriptors publish will reapply.

    The dangerous case, and the reason this section exists, is a restricted
    item landing in a folder governed by different permissions: inheritance
    there is not what it was here, and that is how a confidential document
    quietly becomes readable. Those entries carry a `warning`.
    """
    sddl_by_id = {
        r["item_id"]: r["sddl"] for r in ctx.conn.execute("SELECT item_id, sddl FROM acl_records")
    }
    touched = _touched_ids(changes)
    change_by_id = {c.item_id: c for c in changes}
    item_by_old_rel = {c.old_rel: c.item_id for c in changes if c.old_rel}
    if root_id is not None:
        item_by_old_rel.setdefault("", root_id)

    out = []
    for rec in acls.explicit_items(ctx):
        if rec["id"] not in touched:
            continue
        change = change_by_id.get(rec["id"])
        out.append({
            "item_id": rec["id"], "name": rec["name"], "path": rec["path"],
            "is_dir": bool(rec["is_dir"]),
            "kind": change.kind if change else "unchanged",
            "from": change.old_rel if change else None,
            "to": change.new_rel if change else rec["path"],
            "sddl": rec["sddl"], "summary": rec["summary"], "trustees": rec["trustees"],
            "warning": _permission_warning(ctx, rec, change, sddl_by_id, item_by_old_rel),
        })
    return out


def _permission_warning(ctx: Ctx, rec: dict, change: Change | None,
                        sddl_by_id: dict, item_by_old_rel: dict) -> str | None:
    """Flag an explicit item changing folders into a different permission regime.

    "Changing folders" means the parent item changed, not merely that the path
    string did: a whole restricted subtree moving together keeps its internal
    permission relationships intact and must not cry wolf.
    """
    if change is None or change.kind not in ("create", "move", "rename"):
        return None
    if change.old_rel is not None:
        old_parent = item_by_old_rel.get(_dirname(change.old_rel))
        if old_parent is not None and old_parent == change.parent_id:
            return None
    parent_sddl = sddl_by_id.get(change.parent_id)
    if parent_sddl is not None and parent_sddl == rec["sddl"]:
        return None
    where = _label_of(ctx, change.parent_id)
    if parent_sddl is None:
        return (f"Moving under '{where}', whose permissions were never captured. "
                "Confirm who will be able to read this after publish.")
    return (f"Explicit permissions differ from the destination folder '{where}'. "
            "Confirm who will be able to read this after publish.")


def _label_of(ctx: Ctx, item_id: int | None) -> str:
    if item_id is None:
        return "the share root"
    try:
        return items.get_item(ctx, item_id)["path"] or "the share root"
    except NotFound:  # pragma: no cover - defensive
        return "the share root"


def _links_section(ctx: Ctx, path_by_id: dict) -> tuple[list[dict], list[str]]:
    """Published documents whose hyperlinks will be rewritten, and to what.

    Only the published artifacts are rewritten; the workspace copies keep their
    id links forever, which is what makes the next restructure free.
    """
    notes: list[str] = []
    if links is None:
        return [], ["Link rewriting is unavailable: ba.service.links is not importable."]

    adapter_for = getattr(links, "adapter_for", None)
    grouped: dict[int, dict] = {}
    rows = ctx.conn.execute(
        "SELECT l.id AS link_id, l.source_item, l.target_item, l.anchor_text, "
        "       i.path AS source_path, i.name AS source_name "
        "FROM links l JOIN items i ON i.id = l.source_item "
        "WHERE l.target_item IS NOT NULL AND i.status = 'active' ORDER BY i.path, l.id"
    )
    for r in rows:
        if adapter_for is not None and adapter_for(r["source_name"]) is None:
            continue  # no rewriter for this file type; it publishes untouched
        target_path = path_by_id.get(r["target_item"])
        entry = grouped.setdefault(r["source_item"], {
            "kind": "document", "item_id": r["source_item"], "name": r["source_name"],
            "path": r["source_path"], "links": [],
        })
        entry["links"].append({
            "link_id": r["link_id"], "target_item": r["target_item"],
            "target_path": target_path, "anchor_text": r["anchor_text"],
            "href": links.share_relative_href(target_path, _dirname(r["source_path"]))
            if target_path else None,
        })

    out = []
    for entry in grouped.values():
        entry["count"] = len(entry["links"])
        out.append(entry)
    pages, page_notes = _nav_page_targets(ctx, path_by_id)
    return [*out, *pages], [*notes, *page_notes]


def _nav_page_targets(ctx: Ctx, path_by_id: dict) -> tuple[list[dict], list[str]]:
    rows = [dict(r) for r in ctx.conn.execute(
        "SELECT id, slug, title, publish_to FROM nav_pages "
        "WHERE publish_to IS NOT NULL ORDER BY slug"
    )]
    if not rows:
        return [], []
    if navpages is None:
        return [], [f"{len(rows)} nav page(s) cannot be rendered: "
                    "ba.service.navpages is not importable."]
    out = []
    for row in rows:
        folder = path_by_id.get(row["publish_to"])
        if folder is None:
            continue
        out.append({"kind": "nav_page", "page_id": row["id"], "slug": row["slug"],
                    "name": row["title"], "path": folder,
                    "to": f"{folder}/{INDEX_NAME}" if folder else INDEX_NAME})
    return out, []


# -------------------------------------------------------------- snapshot ----
def snapshot(ctx: Ctx) -> dict:
    """Copy the whole share aside, descriptors included, and record it.

    Layout is `snapshots/<timestamp>/share/` for the tree and
    `snapshots/<timestamp>/acls.sddl` for the descriptor dump, so restoring the
    tree cannot smuggle the dump file back onto the share.

    A `publishes` row is written here rather than after a successful apply: a
    snapshot that nothing points at is a snapshot nobody can roll back to.
    """
    base = _snapshot_dir(ctx)
    tree = base / TREE
    copied = ctx.fs.copy_tree(ctx.share, tree)
    if not copied.ok:
        raise BackendError(f"Snapshotting the share failed: {copied.detail}")
    dump = ctx.fs.save_acls(ctx.share, base / ACL_DUMP)
    stamp = now()
    with ctx.lock, tx(ctx.conn):
        cur = ctx.conn.execute(
            "INSERT INTO publishes(snapshot_path, published_at) VALUES(?,?)", (str(base), stamp)
        )
    return {"publish_id": int(cur.lastrowid), "path": str(base), "tree": str(tree),
            "acl_file": str(base / ACL_DUMP), "files": copied.files, "dirs": copied.dirs,
            "bytes": copied.bytes, "acl_entries": len(dump.entries), "created_at": stamp}


def _snapshot_dir(ctx: Ctx) -> Path:
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    base = ctx.cfg.snapshots / stamp
    n = 1
    while base.exists():  # two publishes in the same second stay separate
        base = ctx.cfg.snapshots / f"{stamp}-{n}"
        n += 1
    base.mkdir(parents=True)
    return base


def list_snapshots(ctx: Ctx) -> list[dict]:
    """Every recorded snapshot, newest first, with its approved diff."""
    out = []
    for row in ctx.conn.execute("SELECT * FROM publishes ORDER BY id DESC"):
        rec = dict(row)
        rec["summary"] = _loads(rec.get("summary"))
        rec["result"] = _loads(rec.get("result"))
        rec["exists"] = (Path(rec["snapshot_path"]) / TREE).is_dir()
        rec["tree"] = str(Path(rec["snapshot_path"]) / TREE)
        out.append(rec)
    return out


def _loads(raw):
    if not raw:
        return None
    try:
        return json.loads(raw)
    except ValueError:  # pragma: no cover - defensive
        return None


def rollback(ctx: Ctx, publish_id: int, *, confirm: bool = False) -> dict:
    """Mirror a snapshot back over the share and restore its descriptors.

    Break glass only. This is deliberately not a one-click button and never
    will be: it overwrites the live share wholesale with an older state,
    discarding anything colleagues have done since, so it takes an explicit
    `confirm=True` from a human who has read the snapshot list.

    `sync_base` is left alone on purpose. It still describes the published
    state, so the next sync will reconcile the workspace against the restored
    share and show exactly what the rollback undid, rather than hiding it.
    """
    if not confirm:
        raise Blocked(
            "Rollback overwrites the live share from a snapshot. "
            "It is a break-glass operation: call it again with confirm=True."
        )
    row = ctx.conn.execute("SELECT * FROM publishes WHERE id = ?", (int(publish_id),)).fetchone()
    if not row:
        raise NotFound(f"No publish {publish_id}.")
    base = Path(row["snapshot_path"])
    tree = base / TREE
    if not tree.is_dir():
        raise Blocked(f"Snapshot {publish_id} is missing from disk: {tree}")

    with ctx.lock:
        copied = ctx.fs.copy_tree(tree, ctx.share, mirror=True)
        if not copied.ok:
            raise BackendError(f"Restoring the snapshot failed: {copied.detail}")
        restored, failed = _restore_acls(ctx, base / ACL_DUMP)
        with tx(ctx.conn):
            ctx.conn.execute("UPDATE publishes SET ok = 0 WHERE id = ?", (int(publish_id),))
            set_setting(ctx.conn, "last_rollback_at", now())

    return {"ok": True, "publish_id": int(publish_id), "snapshot_path": str(base),
            "files": copied.files, "dirs": copied.dirs, "acls_restored": restored,
            "acl_failures": failed, "rolled_back_at": now(),
            "warning": "The share now holds the snapshot state. Run a sync to see "
                       "how the workspace differs from it."}


def _restore_acls(ctx: Ctx, dump_file: Path) -> tuple[int, list[str]]:
    dump = ctx.fs.load_acl_dump(dump_file)
    restored, failed = 0, []
    for rel, sddl in sorted(dump.entries.items()):
        if not rel:
            continue  # the share root's own descriptor is not ours to rewrite
        target = safe_join(ctx.share, rel)
        if not target.exists():
            continue
        try:
            ctx.fs.restore_acl(target, sddl)
            restored += 1
        except (OSError, BackendError) as exc:
            failed.append(f"{rel}: {exc}")
    return restored, failed


# --------------------------------------------------------------- publish ----
def run_publish(ctx: Ctx, *, confirm_token: str, author: str | None = None,
                dry_run: bool = False) -> dict:
    """Apply the reviewed workspace state to the share. SPEC steps 1 to 7."""
    started = now()
    with ctx.lock:
        sync_result = sync.run_sync(ctx)                                  # 1
        _refuse_open_conflicts(ctx)

        changes = _collect(ctx)                                           # 2
        diff = _assemble(ctx, changes, [])
        if diff["meta"]["blocked"]:
            raise Blocked(" ".join(diff["meta"]["reasons"]))
        if confirm_token != diff["meta"]["confirm_token"]:
            raise Blocked(
                "The workspace changed since this diff was reviewed, so the publish "
                "was refused. Reload the diff, read it again, and confirm."
            )

        _verify_paths(ctx, changes)
        plan = _plan(changes)
        if dry_run:
            return {"ok": True, "dry_run": True, "started_at": started,
                    "confirm_token": confirm_token, "sync": sync_result,
                    "counts": diff["meta"]["counts"], "plan": plan, "diff": diff}

        snap = snapshot(ctx)                                              # 3
        result = _apply(ctx, plan, changes)                               # 4
        _apply_acls(ctx, changes, result)                                 # 5
        _rewrite_published(ctx, changes, result)                          # 6
        with tx(ctx.conn):
            result["rebased"] = _rebase(ctx, changes, result["published"])  # 7
            set_setting(ctx.conn, "last_publish_at", now())

        out = _finish(ctx, snap, diff, result, sync_result, started, author)
    return out


def _refuse_open_conflicts(ctx: Ctx) -> None:
    """Publishing over an unresolved conflict would pick a side for the human."""
    open_conflicts = sync.get_conflicts(ctx)
    if not open_conflicts:
        return
    named = ", ".join(
        c["workspace_path"] or c["item_name"] for c in open_conflicts[:10]
    )
    more = "" if len(open_conflicts) <= 10 else f" (and {len(open_conflicts) - 10} more)"
    raise Blocked(
        f"Publish blocked by {len(open_conflicts)} open conflict(s): {named}{more}. "
        "Resolve them on the sync screen first."
    )


def _verify_paths(ctx: Ctx, changes: list[Change]) -> None:
    """Resolve every share path before anything is touched.

    `validate_name` already refuses a traversing name at the front door. This
    is the second line: it runs before the snapshot, so a path that escapes the
    share aborts the publish having changed nothing at all.
    """
    for c in changes:
        for rel in (c.old_rel, c.new_rel):
            if rel is not None:
                safe_join(ctx.share, rel)


def _claimed_paths(changes: list[Change]) -> set[str]:
    """Share paths some active item will occupy, ancestors included."""
    out: set[str] = set()
    for c in changes:
        rel = c.new_rel if c.kind != "delete" else None
        while rel:
            out.add(rel)
            rel = _dirname(rel)
    return out


def _plan(changes: list[Change]) -> dict:
    """Everything apply will do, as plain data, so a dry run can show it."""
    claimed = _claimed_paths(changes)
    create_dirs, writes, moves = [], [], []

    for c in changes:
        if c.kind == "delete":
            continue
        if c.is_dir:
            if c.kind in ("create", "move", "rename"):
                create_dirs.append(c.new_rel)
                if c.moved:
                    moves.append({"item_id": c.item_id, "from": c.old_rel, "to": c.new_rel,
                                  "is_dir": True, "how": "recreated"})
            continue
        write = c.kind == "create" or c.content_changed
        if write:
            writes.append({"item_id": c.item_id, "path": c.new_rel, "kind": c.kind})
        if c.moved:
            moves.append({"item_id": c.item_id, "from": c.old_rel, "to": c.new_rel,
                          "is_dir": False, "how": "written" if write else "moved"})

    create_dirs.sort(key=lambda r: (r.count("/"), r))
    prune, kept = _prune_plan(changes, claimed)
    return {"create_dirs": create_dirs, "write_files": writes, "moves": moves,
            "prune": prune, "kept": kept}


def _prune_plan(changes: list[Change], claimed: set[str]) -> tuple[list[dict], list[dict]]:
    """Share paths to remove: deleted items, and the paths moves vacate.

    A path another item now occupies is never removed, whatever the plan says.
    Deletes run last precisely so a file can move into a folder that a delete
    is emptying, and this is the other half of that promise: the delete of the
    old occupant must not take the new one with it.
    """
    prune, kept = [], []
    for c in changes:
        if c.kind == "delete":
            entry = {"path": c.old_rel, "is_dir": c.is_dir, "reason": "deleted",
                     "item_id": c.item_id}
        elif c.moved:
            entry = {"path": c.old_rel, "is_dir": c.is_dir, "reason": "vacated",
                     "item_id": c.item_id}
        else:
            continue
        if entry["path"] in claimed:
            kept.append({**entry, "why": "another item now occupies this share path"})
        else:
            prune.append(entry)
    prune.sort(key=lambda e: (-e["path"].count("/"), e["is_dir"], e["path"]))
    return prune, kept


def _apply(ctx: Ctx, plan: dict, changes: list[Change]) -> dict:
    """SPEC step 4: create dirs, copy files, apply moves, delete last."""
    result = {"created_dirs": [], "written": [], "moved": [], "removed": [],
              "kept": list(plan["kept"]), "warnings": [], "published": {},
              "rewritten": [], "nav_pages": []}
    by_id = {c.item_id: c for c in changes}

    for rel in plan["create_dirs"]:
        safe_join(ctx.share, rel).mkdir(parents=True, exist_ok=True)
        result["created_dirs"].append(rel)

    for w in plan["write_files"]:
        change = by_id[w["item_id"]]
        dest = safe_join(ctx.share, w["path"])
        dest.parent.mkdir(parents=True, exist_ok=True)
        ctx.fs.copy_file(items.abs_path(ctx, w["item_id"]), dest)
        result["published"][w["item_id"]] = change.new_hash or hash_file(dest)
        result["written"].append(w["path"])

    for m in plan["moves"]:
        if m["how"] == "moved":
            _move_on_share(ctx, m, result)
        result["moved"].append({"from": m["from"], "to": m["to"], "how": m["how"]})

    for entry in plan["prune"]:
        _remove_from_share(ctx, entry, result)
    return result


def _move_on_share(ctx: Ctx, m: dict, result: dict) -> None:
    old = safe_join(ctx.share, m["from"])
    new = safe_join(ctx.share, m["to"])
    new.parent.mkdir(parents=True, exist_ok=True)
    if not old.exists():
        # The share drifted since the sync ran. The workspace is the authority,
        # so recreate rather than lose the file.
        ctx.fs.copy_file(items.abs_path(ctx, m["item_id"]), new)
        result["warnings"].append(
            f"{m['from']} was missing on the share; copied from the workspace instead."
        )
        return
    if new.is_file():
        new.unlink()
    shutil.move(str(old), str(new))


def _remove_from_share(ctx: Ctx, entry: dict, result: dict) -> None:
    """Deletes, applied last and never to a path something else now owns.

    A vacated folder is only ever removed when it is empty: whatever is left in
    it was not part of this plan, and publish does not destroy what it cannot
    account for.
    """
    target = safe_join(ctx.share, entry["path"])
    if not target.exists():
        return
    if not target.is_dir():
        target.unlink()
    elif entry["reason"] == "deleted":
        shutil.rmtree(target, ignore_errors=True)
    else:
        try:
            target.rmdir()
        except OSError:
            result["kept"].append({**entry, "why": "vacated folder is not empty"})
            return
    result["removed"].append(entry["path"])


# ------------------------------------------------------------------ acls ----
def _apply_acls(ctx: Ctx, changes: list[Change], result: dict) -> None:
    """SPEC step 5: reapply explicit descriptors at the new share paths.

    Inherited-only items get nothing, which is the point: they inherit whatever
    governs their new location. Untouched items get nothing either: their
    descriptor is already on the share and rewriting it would be thousands of
    icacls calls to change nothing. A failed rights probe skips the whole step
    with a loud warning rather than failing the publish, because content
    reaching colleagues matters more than descriptors we were never allowed
    to write.
    """
    probe = importer.probe_status(ctx)
    if probe["ok"] is False:
        result["acls"] = {"skipped": True, "applied": [], "failed": [],
                          "reason": probe["detail"] or "the rights probe failed"}
        result["warnings"].insert(0, (
            "PERMISSIONS WERE NOT REAPPLIED. The rights probe failed "
            f"({probe['detail'] or 'no detail'}), so every published item inherits "
            "permissions from its new location. Explicit access must be checked by "
            "hand, or restored with IT, before this content is treated as protected."
        ))
        return

    touched = _touched_ids(changes)
    applied, failed = [], []
    for rec in acls.explicit_items(ctx):
        if rec["id"] not in touched:
            continue
        target = safe_join(ctx.share, rec["path"])
        if not target.exists():
            failed.append({"path": rec["path"], "error": "not present on the share"})
            continue
        try:
            ctx.fs.restore_acl(target, rec["sddl"])
            applied.append({"item_id": rec["id"], "path": rec["path"],
                            "summary": rec["summary"]})
        except (OSError, BackendError) as exc:
            failed.append({"path": rec["path"], "error": f"{type(exc).__name__}: {exc}"})
    result["acls"] = {"skipped": False, "applied": applied, "failed": failed,
                      "reason": None}
    for f in failed:
        result["warnings"].append(f"Permissions not applied to {f['path']}: {f['error']}")


# ----------------------------------------------------------------- links ----
def _rewrite_published(ctx: Ctx, changes: list[Change], result: dict) -> None:
    """SPEC step 6: turn id links into paths, in the published copies only.

    Every document with id links is rewritten on every publish, not only the
    ones that moved: a link breaks when its *target* moves, and the document
    itself has no way of knowing that happened.
    """
    path_by_id = {c.item_id: c.new_rel for c in changes if c.kind != "delete" and c.new_rel}
    result["nav_pages"] = _render_nav_pages(ctx, path_by_id, result)
    if links is None:
        return

    for item_id in _link_sources(ctx):
        rel = path_by_id.get(item_id)
        if not rel:
            continue
        try:
            data = links.rewrite_for_publish(
                ctx, item_id, path_of=path_by_id.get, base_relpath=_dirname(rel)
            )
        except BAError as exc:
            result["warnings"].append(f"Links in {rel} were not rewritten: {exc}")
            continue
        if data is None:
            continue
        dest = safe_join(ctx.share, rel)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)
        digest, _size = ctx.blobs.put_bytes(data)
        result["published"][item_id] = digest
        result["rewritten"].append(rel)


def _link_sources(ctx: Ctx) -> list[int]:
    return [
        r["source_item"] for r in ctx.conn.execute(
            "SELECT DISTINCT l.source_item FROM links l JOIN items i ON i.id = l.source_item "
            "WHERE l.target_item IS NOT NULL AND i.status = 'active' ORDER BY i.path"
        )
    ]


def _render_nav_pages(ctx: Ctx, path_by_id: dict, result: dict) -> list[dict]:
    """Nav pages with `publish_to` become a static index.html in that folder.

    Rendered with relative links so the folder still navigates in Explorer with
    the portal switched off, which is the only reason this exists.
    """
    pages, notes = _nav_page_targets(ctx, path_by_id)
    result["warnings"].extend(notes)
    if not pages or navpages is None:
        return []
    out = []
    for page in pages:
        html = _render_one(ctx, page, path_by_id)
        if html is None:
            result["warnings"].append(f"Nav page '{page['slug']}' could not be rendered.")
            continue
        dest = safe_join(ctx.share, page["to"])
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(html, encoding="utf-8")
        out.append(page["to"])
    return out


def _render_one(ctx: Ctx, page: dict, path_by_id: dict) -> str | None:
    """Call navpages.render with whatever publish-time arguments it accepts.

    navpages is written in parallel with this module, so the call is shaped to
    its signature instead of assuming one.
    """
    import inspect

    try:
        params = inspect.signature(navpages.render).parameters
    except (TypeError, ValueError):  # pragma: no cover - defensive
        return None
    offered = {"mode": "static", "base_relpath": page["path"],
               "path_of": path_by_id.get, "for_publish": True}
    kwargs = {k: v for k, v in offered.items() if k in params}
    try:
        return navpages.render(ctx, page["slug"], **kwargs)
    except BAError:
        return None


# ---------------------------------------------------------------- rebase ----
def _rebase(ctx: Ctx, changes: list[Change], published: dict) -> int:
    """SPEC step 7: the share and the base now agree, item by item.

    Getting this wrong is the expensive mistake: a stale base makes the very
    next sync think the share changed under us and pull the publish back in.

    A deleted item drops its base row even when the removal was skipped: the
    share path it used to hold now belongs to whichever item occupies it.
    """
    n = 0
    for c in changes:
        if c.kind == "delete":
            ctx.conn.execute("DELETE FROM sync_base WHERE item_id = ?", (c.item_id,))
            continue
        target = safe_join(ctx.share, c.new_rel)
        mtime = stamp_for_path(target) if target.exists() else now()
        digest = None if c.is_dir else published.get(c.item_id, c.new_hash)
        ctx.conn.execute(
            "INSERT INTO sync_base(item_id, base_hash, base_mtime, base_relpath, base_is_dir) "
            "VALUES(?,?,?,?,?) ON CONFLICT(item_id) DO UPDATE SET "
            "base_hash = excluded.base_hash, base_mtime = excluded.base_mtime, "
            "base_relpath = excluded.base_relpath, base_is_dir = excluded.base_is_dir",
            (c.item_id, digest, mtime, c.new_rel, 1 if c.is_dir else 0),
        )
        n += 1
    return n


def _finish(ctx: Ctx, snap: dict, diff: dict, result: dict, sync_result: dict,
            started: str, author: str | None) -> dict:
    counts = diff["meta"]["counts"]
    out = {
        "ok": True, "dry_run": False, "publish_id": snap["publish_id"],
        "started_at": started, "published_at": now(), "author": author,
        "confirm_token": diff["meta"]["confirm_token"],
        "snapshot": snap, "sync": sync_result, "counts": counts,
        "created_dirs": result["created_dirs"], "written": result["written"],
        "moved": result["moved"], "removed": result["removed"], "kept": result["kept"],
        "acls": result["acls"],
        "links": {"available": links is not None, "rewritten": result["rewritten"],
                  "nav_pages": result["nav_pages"]},
        "rebased": result["rebased"], "warnings": result["warnings"],
        "summary": _summary_line(counts, result),
    }
    with tx(ctx.conn):
        ctx.conn.execute(
            "UPDATE publishes SET summary = ?, result = ?, ok = 1, published_at = ? WHERE id = ?",
            (json.dumps(diff, default=str), json.dumps(out, default=str),
             out["published_at"], snap["publish_id"]),
        )
    return out


def _summary_line(counts: dict, result: dict) -> str:
    bits = [f"{counts['creates']} created", f"{counts['moves']} moved",
            f"{counts['renames']} renamed", f"{counts['content']} updated",
            f"{len(result['removed'])} removed"]
    acl = result.get("acls") or {}
    bits.append("permissions skipped" if acl.get("skipped")
                else f"{len(acl.get('applied', []))} descriptors reapplied")
    return ", ".join(bits)
