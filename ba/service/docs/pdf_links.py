"""PDF adapter: link annotations with a URI action.

A pdf has no anchor text, so `/Contents` (the annotation's accessibility
description) is the only text a rewrite can honestly report. Rewriting goes
through a cloning writer, which rebuilds the file rather than patching bytes,
so every other object survives by construction.
"""

from __future__ import annotations

import io

from pypdf import PdfReader, PdfWriter
from pypdf.generic import NameObject, TextStringObject

from .base import DocAdapter, DocLink


def _uri_annots(page):
    """(annotation, action) pairs for /Link annotations carrying a /URI."""
    for ref in page.get("/Annots") or []:
        annot = ref.get_object()
        if annot.get("/Subtype") != "/Link":
            continue
        action = annot.get("/A")
        if action is not None and action.get_object().get("/URI"):
            yield annot, action.get_object()


def _rect(annot) -> str:
    box = annot.get("/Rect")
    return ",".join(f"{float(v):g}" for v in box) if box else ""


class PdfAdapter(DocAdapter):
    extensions = (".pdf",)

    def read_links(self, data: bytes) -> list[DocLink]:
        reader = PdfReader(io.BytesIO(data))
        out: list[DocLink] = []
        for page_no, page in enumerate(reader.pages, start=1):
            for annot, action in _uri_annots(page):
                out.append(
                    DocLink(
                        anchor_text=str(annot.get("/Contents") or ""),
                        url=str(action["/URI"]),
                        location_hint=f"page {page_no} rect {_rect(annot)}",
                    )
                )
        return out

    def rewrite(self, data: bytes, mapping: dict[str, str]) -> bytes:
        writer = PdfWriter(clone_from=io.BytesIO(data))
        for page in writer.pages:
            for _annot, action in _uri_annots(page):
                new = mapping.get(str(action["/URI"]))
                if new is not None:
                    action[NameObject("/URI")] = TextStringObject(new)
        buf = io.BytesIO()
        writer.write(buf)
        return buf.getvalue()
