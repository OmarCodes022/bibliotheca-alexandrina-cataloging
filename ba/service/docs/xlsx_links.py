"""Excel adapter: hyperlinks hang off cells.

openpyxl loads `ws._hyperlinks` lazily onto the cells themselves, so the
cells are the only reliable place to look after a round trip. Internal
(`location`-only) links have no target and are not ours to rewrite.
"""

from __future__ import annotations

import io

from openpyxl import Workbook, load_workbook

from .base import DocAdapter, DocLink


def _linked_cells(wb: Workbook):
    for ws in wb.worksheets:
        for row in ws.iter_rows():
            for cell in row:
                link = cell.hyperlink
                if link is not None and link.target:
                    yield ws, cell, link


class XlsxAdapter(DocAdapter):
    extensions = (".xlsx", ".xlsm")

    def read_links(self, data: bytes) -> list[DocLink]:
        wb = load_workbook(io.BytesIO(data))
        return [
            DocLink(
                anchor_text=str(cell.value) if cell.value is not None else (link.display or ""),
                url=link.target,
                location_hint=f"{ws.title}!{link.ref or cell.coordinate}",
            )
            for ws, cell, link in _linked_cells(wb)
        ]

    def rewrite(self, data: bytes, mapping: dict[str, str]) -> bytes:
        wb = load_workbook(io.BytesIO(data))
        for _ws, _cell, link in _linked_cells(wb):
            new = mapping.get(link.target)
            if new is not None:
                link.target = new
        buf = io.BytesIO()
        wb.save(buf)
        return buf.getvalue()
