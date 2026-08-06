"""Nav pages: markdown with `[[<id>]]` tokens.

A token names an item by id, never by path, so a page survives every
restructure. `mode='portal'` resolves tokens to `/id/<n>`, which the running
app redirects to the item's current location. `mode='static'` resolves them
to share-relative paths, which is what publish writes into the share so the
page still works in Explorer with the portal switched off.
"""

from __future__ import annotations

import html
import re
import unicodedata

import markdown

from ..db import now, tx
from ..errors import Conflict, Invalid, NotFound
from .ctx import Ctx
from .links import delete_links_for, record_link, share_relative_href

TOKEN = re.compile(r"\[\[\s*(\d+)\s*(?:\|\s*([^\]|]*?)\s*)?\]\]")
SLUG = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")

MODES = ("portal", "static")

# Private-use codepoints: markdown treats them as ordinary text, so a token's
# replacement survives rendering byte-for-byte and cannot be mangled by
# emphasis or link syntax in an item name.
_MARK = "{}"

_STATIC_PAGE = (
    '<!doctype html>\n<html lang="en">\n<head>\n<meta charset="utf-8">\n'
    '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
    "<title>{title}</title>\n</head>\n<body>\n{body}\n</body>\n</html>\n"
)


def slugify(text: str) -> str:
    """Best-effort url-safe slug. May return '' for text with no ascii core."""
    ascii_text = (
        unicodedata.normalize("NFKD", str(text or ""))
        .encode("ascii", "ignore")
        .decode("ascii")
    )
    return re.sub(r"-{2,}", "-", re.sub(r"[^a-z0-9]+", "-", ascii_text.lower())).strip("-")


def validate_slug(slug: str) -> str:
    slug = str(slug or "").strip()
    if not SLUG.match(slug):
        raise Invalid(
            "Slug must be lowercase letters, digits and single hyphens, e.g. 'acquisitions-2024'."
        )
    return slug


# ---------------------------------------------------------------- reads -----
def list_pages(ctx: Ctx) -> list[dict]:
    return [dict(r) for r in ctx.conn.execute(
        "SELECT * FROM nav_pages ORDER BY title COLLATE NOCASE"
    )]


def get_page(ctx: Ctx, slug: str) -> dict:
    row = ctx.conn.execute("SELECT * FROM nav_pages WHERE slug = ?", (str(slug),)).fetchone()
    if not row:
        raise NotFound(f"No nav page '{slug}'.")
    return dict(row)


def _find(ctx: Ctx, slug: str) -> dict | None:
    row = ctx.conn.execute("SELECT * FROM nav_pages WHERE slug = ?", (str(slug),)).fetchone()
    return dict(row) if row else None


# --------------------------------------------------------------- writes -----
def set_page(ctx: Ctx, slug: str, title: str, body: str, *,
             publish_to: int | None = None) -> dict:
    """Create or update the page at `slug`, then reindex its outbound links."""
    from . import items

    slug = validate_slug(slug)
    title = str(title or "").strip()
    if not title:
        raise Invalid("A nav page needs a title.")
    body = "" if body is None else str(body)
    if publish_to is not None:
        node = items.get_item(ctx, publish_to)
        if not node["is_dir"]:
            raise Invalid("publish_to must be a folder.")

    with ctx.lock, tx(ctx.conn):
        stamp = now()
        existing = _find(ctx, slug)
        if existing:
            ctx.conn.execute(
                "UPDATE nav_pages SET title = ?, body = ?, publish_to = ?, updated_at = ? "
                "WHERE id = ?",
                (title, body, publish_to, stamp, existing["id"]),
            )
            page_id = existing["id"]
        else:
            try:
                cur = ctx.conn.execute(
                    "INSERT INTO nav_pages(title, slug, body, publish_to, created_at, updated_at) "
                    "VALUES(?,?,?,?,?,?)",
                    (title, slug, body, publish_to, stamp, stamp),
                )
            except Exception as exc:  # sqlite3.IntegrityError on the UNIQUE slug
                raise Conflict(f"A different nav page already uses the slug '{slug}'.") from exc
            page_id = int(cur.lastrowid)
        _reindex_links(ctx, page_id, body)
        return get_page(ctx, slug)


def delete_page(ctx: Ctx, slug: str) -> None:
    with ctx.lock, tx(ctx.conn):
        page = get_page(ctx, slug)
        delete_links_for(ctx, source_page=page["id"])
        ctx.conn.execute("DELETE FROM nav_pages WHERE id = ?", (page["id"],))


def _reindex_links(ctx: Ctx, page_id: int, body: str) -> None:
    """Rebuild the page's rows in `links` so move warnings stay honest.

    Tokens pointing at ids that were never issued are dropped rather than
    stored: the links table is foreign-keyed to items, and a page rendering a
    broken token is already visible to the reader.
    """
    delete_links_for(ctx, source_page=page_id)
    for item_id, label in _tokens(body):
        if not ctx.conn.execute("SELECT 1 FROM items WHERE id = ?", (item_id,)).fetchone():
            continue
        record_link(ctx, source_page=page_id, target_item=item_id, anchor_text=label or None)


def _tokens(body: str) -> list[tuple[int, str]]:
    return [(int(m.group(1)), m.group(2) or "") for m in TOKEN.finditer(body or "")]


# -------------------------------------------------------------- render ------
def render(ctx: Ctx, slug: str, *, mode: str = "portal") -> str:
    """A page's title and body.

    Portal mode returns a fragment for the app's template to wrap. Static
    mode returns a standalone document, because publish writes the result
    straight to `index.html` where nothing else supplies a charset.
    """
    page = get_page(ctx, slug)
    base = _publish_base(ctx, page) if mode == "static" else ""
    title = html.escape(page["title"])
    body = render_body(ctx, page["body"], mode=mode, base_relpath=base)
    fragment = f"<h1>{title}</h1>\n{body}"
    return _STATIC_PAGE.format(title=title, body=fragment) if mode == "static" else fragment


def render_body(ctx: Ctx, body: str, *, mode: str = "portal", base_relpath: str = "") -> str:
    """Markdown to html with every `[[id]]` token resolved."""
    if mode not in MODES:
        raise Invalid(f"Unknown render mode '{mode}'. Use one of: {', '.join(MODES)}.")

    anchors: list[str] = []

    def stash(m: re.Match) -> str:
        anchors.append(_anchor(ctx, int(m.group(1)), m.group(2) or "", mode, base_relpath))
        return _MARK.format(len(anchors) - 1)

    staged = TOKEN.sub(stash, body or "")
    out = markdown.markdown(staged, extensions=["extra", "sane_lists"])
    for i, anchor in enumerate(anchors):
        out = out.replace(_MARK.format(i), anchor)
    return out


def _anchor(ctx: Ctx, item_id: int, label: str, mode: str, base_relpath: str) -> str:
    from . import items

    try:
        node = items.get_item(ctx, item_id)
    except NotFound:
        node = None
    if node is None or node["status"] != "active":
        return f'<span class="broken-link">[missing item {item_id}]</span>'
    text = html.escape(label or node["name"])
    href = f"/id/{item_id}" if mode == "portal" else share_relative_href(
        node["path"], base_relpath
    )
    return f'<a href="{html.escape(href, quote=True)}">{text}</a>'


def _publish_base(ctx: Ctx, page: dict) -> str:
    """Folder the rendered index.html lands in; '' means the share root."""
    from . import items

    if page["publish_to"] is None:
        return ""
    try:
        return items.get_item(ctx, page["publish_to"])["path"]
    except NotFound:  # pragma: no cover - foreign key makes this unreachable
        return ""
