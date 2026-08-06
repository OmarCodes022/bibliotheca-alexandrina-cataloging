"""Word adapter: hyperlinks are external package relationships.

A `w:hyperlink` element carries only an `r:id`; the url lives in the part's
.rels file. So rewriting a target never touches the document body, which is
exactly why anchor text and formatting survive untouched.
"""

from __future__ import annotations

import io

from docx import Document
from docx.opc.constants import RELATIONSHIP_TYPE as RT
from docx.oxml.ns import qn

from .base import DocAdapter, DocLink


def _open(data: bytes):
    return Document(io.BytesIO(data))


def _hyperlink_rels(doc):
    """(rId, rel) for external hyperlink relationships of the main part."""
    return [
        (r_id, rel)
        for r_id, rel in doc.part.rels.items()
        if rel.is_external and rel.reltype == RT.HYPERLINK
    ]


def _anchor_texts(doc) -> list[tuple[str, str]]:
    """(rId, run text) per `w:hyperlink` element, in document order.

    Body order is the only order a reader recognizes; rIds are allocation
    order and sort wrongly past rId9.
    """
    out: list[tuple[str, str]] = []
    for el in doc.element.body.iter(qn("w:hyperlink")):
        r_id = el.get(qn("r:id"))
        if r_id:
            out.append((r_id, "".join(t.text or "" for t in el.iter(qn("w:t")))))
    return out


class DocxAdapter(DocAdapter):
    extensions = (".docx",)

    def read_links(self, data: bytes) -> list[DocLink]:
        doc = _open(data)
        rels = dict(_hyperlink_rels(doc))
        seen: list[str] = []
        out: list[DocLink] = []
        for r_id, text in _anchor_texts(doc):
            if r_id in rels and r_id not in seen:
                seen.append(r_id)
                out.append(DocLink(anchor_text=text, url=rels[r_id].target_ref,
                                   location_hint=r_id))
        # Hyperlink rels the body never references (headers, stale entries).
        out.extend(
            DocLink(anchor_text="", url=rel.target_ref, location_hint=r_id)
            for r_id, rel in rels.items() if r_id not in seen
        )
        return out

    def rewrite(self, data: bytes, mapping: dict[str, str]) -> bytes:
        doc = _open(data)
        for _r_id, rel in _hyperlink_rels(doc):
            new = mapping.get(rel.target_ref)
            if new is not None:
                # `_target` is the stored string for external rels; the .rels
                # part is regenerated from it on save.
                rel._target = new
        buf = io.BytesIO()
        doc.save(buf)
        return buf.getvalue()
