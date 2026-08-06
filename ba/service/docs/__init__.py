"""Document adapter registry, keyed by file extension.

Everything that reads or rewrites hyperlinks inside a file goes through
`adapter_for`, so adding a format is one entry here and nothing elsewhere.
"""

from __future__ import annotations

import posixpath

from .base import DocAdapter, DocLink
from .docx_links import DocxAdapter
from .pdf_links import PdfAdapter
from .xlsx_links import XlsxAdapter

__all__ = ["DocAdapter", "DocLink", "SUPPORTED", "adapter_for"]

_ADAPTERS: tuple[DocAdapter, ...] = (DocxAdapter(), XlsxAdapter(), PdfAdapter())

_BY_EXT: dict[str, DocAdapter] = {
    ext: adapter for adapter in _ADAPTERS for ext in adapter.extensions
}

#: Extensions the link editor can read and rewrite.
SUPPORTED: tuple[str, ...] = tuple(sorted(_BY_EXT))


def adapter_for(filename: str) -> DocAdapter | None:
    """Adapter for `filename`, or None when the format has no link support."""
    ext = posixpath.splitext(str(filename or "").replace("\\", "/"))[1].lower()
    return _BY_EXT.get(ext)
