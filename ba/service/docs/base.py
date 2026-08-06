"""The document adapter interface.

Every office format the link editor understands reduces to two operations:
list the external hyperlinks, and swap their targets. Keeping the surface
this small is what lets publish-time rewriting be format-agnostic.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass


@dataclass
class DocLink:
    """One external hyperlink found in a document.

    `location_hint` must be enough to point a human back at the link inside
    the file: a docx relationship id, an xlsx `Sheet1!B2`, a pdf page + rect.
    """

    anchor_text: str
    url: str
    location_hint: str


class DocAdapter(ABC):
    extensions: tuple[str, ...] = ()

    @abstractmethod
    def read_links(self, data: bytes) -> list[DocLink]:
        """List every external hyperlink in `data`, document order."""

    @abstractmethod
    def rewrite(self, data: bytes, mapping: dict[str, str]) -> bytes:
        """Return `data` with each old url in `mapping` replaced by its new one.

        Everything else about the document, anchor text included, is left
        alone. Urls absent from the document are simply ignored.
        """
