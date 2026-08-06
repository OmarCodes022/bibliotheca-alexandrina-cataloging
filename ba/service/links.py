"""The link graph.

One canonical target form everywhere: the item id, stored in documents as the
url `ba-item:<n>`. It is a private scheme on purpose. Word, Excel and Acrobat
all leave an unknown scheme untouched, and a path-shaped url would silently
rot the moment the target moved, which is the whole failure this system
exists to prevent.

Workspace copies keep the id form forever. Only published artifacts are
rewritten to share-relative paths, by `rewrite_for_publish`.
"""

from __future__ import annotations

import posixpath
import re
from urllib.parse import quote

from ..db import now, tx
from ..errors import Invalid, NotFound
from .ctx import Ctx
from .docs import SUPPORTED, adapter_for

ID_SCHEME = "ba-item:"
_ID_URL = re.compile(rf"^{re.escape(ID_SCHEME)}(\d+)$", re.IGNORECASE)


def id_url(item_id: int) -> str:
    """The canonical stored form of a link to an item: `ba-item:17`."""
    return f"{ID_SCHEME}{int(item_id)}"


def parse_id_url(url: str) -> int | None:
    """Item id behind an id url, or None if `url` is an ordinary external one."""
    m = _ID_URL.match(str(url or "").strip())
    return int(m.group(1)) if m else None


def share_relative_href(target_path: str, base_relpath: str) -> str:
    """Url-quoted path from the folder `base_relpath` to `target_path`.

    Both arguments are share-relative posix paths; '' is the share root.
    """
    rel = posixpath.relpath(target_path or ".", base_relpath or ".")
    return quote(rel)


# ---------------------------------------------------------------- reads -----
def _row(ctx: Ctx, link_id: int) -> dict:
    row = ctx.conn.execute("SELECT * FROM links WHERE id = ?", (int(link_id),)).fetchone()
    if not row:
        raise NotFound(f"No link {link_id}.")
    return dict(row)


def get_link(ctx: Ctx, link_id: int) -> dict:
    """One decorated link row, for a caller holding nothing but its id."""
    return _decorate(ctx, [_row(ctx, link_id)])[0]


def _source_label(ctx: Ctx, row: dict) -> str:
    from . import items

    if row["source_item"] is not None:
        try:
            node = items.get_item(ctx, row["source_item"])
        except NotFound:  # pragma: no cover - foreign key makes this unreachable
            return f"item {row['source_item']}"
        return node["path"] or node["name"] or "(root)"
    page = ctx.conn.execute(
        "SELECT title, slug FROM nav_pages WHERE id = ?", (row["source_page"],)
    ).fetchone()
    return page["title"] if page else f"page {row['source_page']}"


def _target_label(ctx: Ctx, row: dict) -> str:
    from . import items

    if row["target_item"] is None:
        return row["external_url"] or ""
    try:
        return items.get_item(ctx, row["target_item"])["path"]
    except NotFound:  # pragma: no cover
        return f"item {row['target_item']}"


def _decorate(ctx: Ctx, rows: list[dict]) -> list[dict]:
    for row in rows:
        row["source_kind"] = "page" if row["source_page"] is not None else "item"
        row["source_label"] = _source_label(ctx, row)
        row["target_label"] = _target_label(ctx, row)
    return rows


def links_to(ctx: Ctx, item_id: int) -> list[dict]:
    """Everything pointing at `item_id`. Path-independent, so a move is free."""
    rows = [dict(r) for r in ctx.conn.execute(
        "SELECT * FROM links WHERE target_item = ? ORDER BY id", (int(item_id),)
    )]
    return _decorate(ctx, rows)


def links_from(ctx: Ctx, item_id: int) -> list[dict]:
    rows = [dict(r) for r in ctx.conn.execute(
        "SELECT * FROM links WHERE source_item = ? ORDER BY id", (int(item_id),)
    )]
    return _decorate(ctx, rows)


def links_from_page(ctx: Ctx, page_id: int) -> list[dict]:
    rows = [dict(r) for r in ctx.conn.execute(
        "SELECT * FROM links WHERE source_page = ? ORDER BY id", (int(page_id),)
    )]
    return _decorate(ctx, rows)


def move_warning(ctx: Ctx, item_id: int) -> str | None:
    """Warn before a move that inbound links exist. None when nothing links here."""
    n = ctx.conn.execute(
        "SELECT COUNT(*) AS n FROM links WHERE target_item = ?", (int(item_id),)
    ).fetchone()["n"]
    if not n:
        return None
    noun, verb = ("document", "links") if n == 1 else ("documents", "link")
    return f"{n} {noun} {verb} to this item; publish will rewrite them."


# --------------------------------------------------------------- writes -----
def record_link(ctx: Ctx, *, source_item: int | None = None, source_page: int | None = None,
                target_item: int | None = None, external_url: str | None = None,
                anchor_text: str | None = None, location_hint: str | None = None) -> dict:
    """Insert one link row. Exactly one source, at most one target."""
    if (source_item is None) == (source_page is None):
        raise Invalid("A link needs exactly one of source_item / source_page.")
    if target_item is not None and external_url:
        raise Invalid("A link targets an item or an external url, not both.")
    cur = ctx.conn.execute(
        "INSERT INTO links(source_item, source_page, target_item, external_url, "
        "anchor_text, location_hint, updated_at) VALUES(?,?,?,?,?,?,?)",
        (source_item, source_page, target_item, external_url or None,
         anchor_text, location_hint, now()),
    )
    return _row(ctx, cur.lastrowid)


def delete_links_for(ctx: Ctx, *, source_item: int | None = None,
                     source_page: int | None = None) -> None:
    """Drop every row a given source owns, before rescanning or deleting it."""
    if (source_item is None) == (source_page is None):
        raise Invalid("Specify exactly one of source_item / source_page.")
    if source_item is not None:
        ctx.conn.execute("DELETE FROM links WHERE source_item = ?", (int(source_item),))
    else:
        ctx.conn.execute("DELETE FROM links WHERE source_page = ?", (int(source_page),))


def _document_bytes(ctx: Ctx, item_id: int) -> tuple[dict, bytes]:
    from . import items

    node = items.get_item(ctx, item_id)
    if node["is_dir"]:
        raise Invalid("Folders do not contain links.")
    if node["status"] != "active":
        raise Invalid(f"Item {item_id} is deleted.")
    return node, items.abs_path(ctx, item_id).read_bytes()


def _require_adapter(name: str):
    adapter = adapter_for(name)
    if adapter is None:
        raise Invalid(
            f"No link support for '{name}'. Supported: {', '.join(SUPPORTED)}."
        )
    return adapter


def scan_document(ctx: Ctx, item_id: int) -> list[dict]:
    """Re-read a workspace document and make the links table match it.

    The document is the truth for its own links; the table is an index over
    it, rebuilt wholesale so a link deleted in Word disappears here too.
    """
    with ctx.lock, tx(ctx.conn):
        node, data = _document_bytes(ctx, item_id)
        adapter = _require_adapter(node["name"])
        found = adapter.read_links(data)
        delete_links_for(ctx, source_item=item_id)
        for link in found:
            target = parse_id_url(link.url)
            if target is not None and not _item_exists(ctx, target):
                target = None  # id points at nothing: keep it as a dead external url
            record_link(
                ctx,
                source_item=item_id,
                target_item=target,
                external_url=None if target is not None else link.url,
                anchor_text=link.anchor_text,
                location_hint=link.location_hint,
            )
        return links_from(ctx, item_id)


def _item_exists(ctx: Ctx, item_id: int) -> bool:
    return ctx.conn.execute(
        "SELECT 1 FROM items WHERE id = ?", (int(item_id),)
    ).fetchone() is not None


def retarget(ctx: Ctx, link_id: int, target_item_id: int | None, *,
             external_url: str | None = None, anchor_text: str | None = None) -> dict:
    """Point a link somewhere else, in the table and in the document itself.

    The workspace copy stores the id form, so a retarget to an item writes
    `ba-item:<n>` into the file; publish is what turns it into a path.
    """
    from . import items

    if (target_item_id is None) == (not external_url):
        raise Invalid("Retarget to exactly one of an item or an external url.")

    with ctx.lock, tx(ctx.conn):
        row = _row(ctx, link_id)
        if row["source_page"] is not None:
            raise Invalid("Nav page links are edited in the page body, not here.")
        new_url = id_url(target_item_id) if target_item_id is not None else external_url
        if target_item_id is not None:
            items.get_item(ctx, target_item_id)  # NotFound if it is not a real item

        old_url = id_url(row["target_item"]) if row["target_item"] is not None \
            else row["external_url"]
        if old_url and old_url != new_url:
            node, data = _document_bytes(ctx, row["source_item"])
            adapter = _require_adapter(node["name"])
            items.replace_content(ctx, row["source_item"], adapter.rewrite(data, {old_url: new_url}))

        ctx.conn.execute(
            "UPDATE links SET target_item = ?, external_url = ?, anchor_text = ?, "
            "updated_at = ? WHERE id = ?",
            (target_item_id, None if target_item_id is not None else external_url,
             anchor_text if anchor_text is not None else row["anchor_text"],
             now(), int(link_id)),
        )
        return _decorate(ctx, [_row(ctx, link_id)])[0]


# ------------------------------------------------------------- publish ------
def rewrite_for_publish(ctx: Ctx, item_id: int, *, path_of, base_relpath: str) -> bytes | None:
    """Bytes to publish for a document, with id links turned into paths.

    `path_of(target_item_id) -> str` yields the target's share-relative path;
    publish owns that mapping because it knows the shape of the share it is
    about to write. Returns None when there is nothing to rewrite, so the
    caller can copy the file untouched. Never writes to either store.
    """
    from . import items

    node = items.get_item(ctx, item_id)
    if node["is_dir"] or node["status"] != "active":
        return None
    adapter = adapter_for(node["name"])
    if adapter is None:
        return None

    data = items.abs_path(ctx, item_id).read_bytes()
    mapping: dict[str, str] = {}
    for link in adapter.read_links(data):
        target = parse_id_url(link.url)
        if target is None:
            continue
        dest = path_of(target)
        if dest is None:
            continue
        mapping[link.url] = share_relative_href(dest, base_relpath)
    return adapter.rewrite(data, mapping) if mapping else None
