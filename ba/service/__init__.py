"""The single service layer.

Flask routes and the MCP server are both thin callers into `Service`. No
operation exists in only one surface, and nothing outside this package writes
to the workspace, the database, or the share.
"""

from __future__ import annotations

from ..config import Config
from .ctx import Ctx, build_ctx

__all__ = ["Ctx", "build_ctx", "Service", "open_service"]


class Service:
    """Method-per-operation facade over the service modules.

    Every method delegates to a module function taking `ctx` first, so the
    modules stay importable and directly testable on their own.
    """

    def __init__(self, ctx: Ctx):
        self.ctx = ctx

    # ---- lifecycle ---------------------------------------------------------
    @classmethod
    def open(cls, cfg: Config) -> "Service":
        return cls(build_ctx(cfg))

    def close(self) -> None:
        self.ctx.close()

    @property
    def cfg(self) -> Config:
        return self.ctx.cfg

    # ---- items: reads ------------------------------------------------------
    def root(self) -> dict:
        from . import items

        return items.ensure_root(self.ctx)

    def get_item(self, item_id: int) -> dict:
        from . import items

        return items.get_item(self.ctx, item_id)

    def get_tree(self, item_id: int | None = None, depth: int = 1, **kw) -> dict:
        from . import items

        return items.get_tree(self.ctx, item_id, depth, **kw)

    def list_children(self, parent_id: int, **kw) -> list[dict]:
        from . import items

        return items.list_children(self.ctx, parent_id, **kw)

    def find_items(self, query: str, **kw) -> list[dict]:
        from . import items

        return items.find_items(self.ctx, query, **kw)

    def find_by_path(self, relpath: str, **kw) -> dict | None:
        from . import items

        return items.find_by_path(self.ctx, relpath, **kw)

    def ancestors(self, item_id: int) -> list[dict]:
        from . import items

        return items.ancestors(self.ctx, item_id)

    def descendants(self, item_id: int, **kw) -> list[dict]:
        from . import items

        return items.descendants(self.ctx, item_id, **kw)

    def abs_path(self, item_id: int):
        from . import items

        return items.abs_path(self.ctx, item_id)

    # ---- items: writes -----------------------------------------------------
    def create_folder(self, parent_id: int, name: str) -> dict:
        from . import items

        return items.create_folder(self.ctx, parent_id, name)

    def create_file(self, parent_id: int, name: str, data, **kw) -> dict:
        from . import items

        return items.create_file(self.ctx, parent_id, name, data, **kw)

    def replace_content(self, item_id: int, data, **kw) -> dict:
        from . import items

        return items.replace_content(self.ctx, item_id, data, **kw)

    def rename_item(self, item_id: int, new_name: str) -> dict:
        from . import items

        return items.rename_item(self.ctx, item_id, new_name)

    def move_item(self, item_id: int, new_parent_id: int, **kw) -> dict:
        from . import items

        return items.move_item(self.ctx, item_id, new_parent_id, **kw)

    def soft_delete(self, item_id: int, **kw) -> dict:
        from . import items

        return items.soft_delete(self.ctx, item_id, **kw)

    def restore_item(self, item_id: int, **kw) -> dict:
        from . import items

        return items.restore_item(self.ctx, item_id, **kw)

    # ---- versions ----------------------------------------------------------
    def get_history(self, item_id: int) -> list[dict]:
        from . import versions

        return versions.get_history(self.ctx, item_id)

    def get_version(self, version_id: int) -> dict:
        from . import versions

        return versions.get_version(self.ctx, version_id)

    def restore_version(self, version_id: int, **kw) -> dict:
        from . import versions

        return versions.restore_version(self.ctx, version_id, **kw)

    def version_bytes(self, version_id: int) -> bytes:
        from . import versions

        return versions.version_bytes(self.ctx, version_id)

    # ---- import / probe ----------------------------------------------------
    def import_share(self, **kw) -> dict:
        from . import importer

        return importer.import_share(self.ctx, **kw)

    def rights_probe(self, **kw) -> dict:
        from . import importer

        return importer.run_rights_probe(self.ctx, **kw)

    def probe_status(self) -> dict:
        from . import importer

        return importer.probe_status(self.ctx)

    def is_imported(self) -> bool:
        from . import importer

        return importer.is_imported(self.ctx)

    # ---- acls --------------------------------------------------------------
    def get_acl(self, item_id: int) -> dict | None:
        from . import acls

        return acls.get_acl(self.ctx, item_id)

    # ---- sync --------------------------------------------------------------
    def sync(self, **kw) -> dict:
        from . import sync

        return sync.run_sync(self.ctx, **kw)

    def sync_status(self) -> dict:
        from . import sync

        return sync.status(self.ctx)

    def get_conflicts(self, **kw) -> list[dict]:
        from . import sync

        return sync.get_conflicts(self.ctx, **kw)

    def resolve_conflict(self, conflict_id: int, resolution: str, **kw) -> dict:
        from . import sync

        return sync.resolve_conflict(self.ctx, conflict_id, resolution, **kw)

    # ---- publish -----------------------------------------------------------
    def diff_vs_share(self, **kw) -> dict:
        from . import publish

        return publish.build_diff(self.ctx, **kw)

    def publish(self, **kw) -> dict:
        from . import publish

        return publish.run_publish(self.ctx, **kw)

    def list_snapshots(self) -> list[dict]:
        from . import publish

        return publish.list_snapshots(self.ctx)

    def rollback(self, publish_id: int, **kw) -> dict:
        from . import publish

        return publish.rollback(self.ctx, publish_id, **kw)

    # ---- links and nav pages -----------------------------------------------
    def list_nav_pages(self) -> list[dict]:
        from . import navpages

        return navpages.list_pages(self.ctx)

    def get_nav_page(self, slug: str) -> dict:
        from . import navpages

        return navpages.get_page(self.ctx, slug)

    def set_nav_page(self, slug: str, title: str, body: str, **kw) -> dict:
        from . import navpages

        return navpages.set_page(self.ctx, slug, title, body, **kw)

    def delete_nav_page(self, slug: str) -> None:
        from . import navpages

        return navpages.delete_page(self.ctx, slug)

    def render_nav_page(self, slug: str, **kw) -> str:
        from . import navpages

        return navpages.render(self.ctx, slug, **kw)

    def render_body(self, body: str, **kw) -> str:
        """Render unsaved markdown, which is what the editor preview needs."""
        from . import navpages

        return navpages.render_body(self.ctx, body, **kw)

    def links_to(self, item_id: int) -> list[dict]:
        from . import links

        return links.links_to(self.ctx, item_id)

    def get_link(self, link_id: int) -> dict:
        from . import links

        return links.get_link(self.ctx, link_id)

    def move_warning(self, item_id: int) -> str | None:
        """SPEC line 174: warn before a move that publish will rewrite documents."""
        from . import links

        return links.move_warning(self.ctx, item_id)

    def document_links(self, item_id: int) -> list[dict]:
        from . import links

        return links.scan_document(self.ctx, item_id)

    def retarget_link(self, link_id: int, target_item_id: int | None, **kw) -> dict:
        from . import links

        return links.retarget(self.ctx, link_id, target_item_id, **kw)


def open_service(root=None) -> Service:
    return Service.open(Config.load(root))
