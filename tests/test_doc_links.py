"""Document adapters, exercised against real files.

The libraries are never mocked: the point of an adapter is that a real Word,
Excel or Acrobat file survives a rewrite, and only a real file can show that.
Each format gets the same round trip: read, rewrite, read again, and confirm
the anchor text and the non-link content came through untouched.
"""

from __future__ import annotations

import io

import pytest
from docx import Document
from docx.opc.constants import RELATIONSHIP_TYPE as RT
from docx.oxml import parse_xml
from docx.oxml.ns import qn
from openpyxl import Workbook, load_workbook
from pypdf import PdfReader, PdfWriter
from pypdf.generic import (
    ArrayObject, DictionaryObject, FloatObject, NameObject, NumberObject, TextStringObject,
)

from ba.service.docs import SUPPORTED, adapter_for
from ba.service.docs.docx_links import DocxAdapter
from ba.service.docs.pdf_links import PdfAdapter
from ba.service.docs.xlsx_links import XlsxAdapter

_HYPERLINK_XML = (
    '<w:hyperlink xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" '
    'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" '
    'r:id="{rid}"><w:r><w:t>{text}</w:t></w:r></w:hyperlink>'
)


# ------------------------------------------------------------- builders -----
def make_docx(links: list[tuple[str, str]], *, prose: str = "Cataloging notes.") -> bytes:
    """A one-paragraph docx with real external hyperlink relationships."""
    doc = Document()
    doc.add_paragraph(prose)
    para = doc.add_paragraph()
    for text, url in links:
        rid = doc.part.relate_to(url, RT.HYPERLINK, is_external=True)
        para._p.append(parse_xml(_HYPERLINK_XML.format(rid=rid, text=text)))
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def make_xlsx(links: list[tuple[str, str]], *, cells: list[str] | None = None) -> bytes:
    cells = cells or ["B2", "C3", "D4"]
    wb = Workbook()
    ws = wb.active
    ws.title = "Sheet1"
    ws["A1"] = "Cataloging notes."
    for (text, url), ref in zip(links, cells):
        ws[ref] = text
        ws[ref].hyperlink = url
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def make_pdf(links: list[tuple[str, str]]) -> bytes:
    writer = PdfWriter()
    for i, (text, url) in enumerate(links):
        writer.add_blank_page(200, 200)
        action = DictionaryObject()
        action[NameObject("/S")] = NameObject("/URI")
        action[NameObject("/URI")] = TextStringObject(url)
        annot = DictionaryObject()
        annot[NameObject("/Type")] = NameObject("/Annot")
        annot[NameObject("/Subtype")] = NameObject("/Link")
        annot[NameObject("/Rect")] = ArrayObject([FloatObject(v) for v in (10, 10, 100, 30)])
        annot[NameObject("/Border")] = ArrayObject([NumberObject(0)] * 3)
        annot[NameObject("/A")] = action
        annot[NameObject("/Contents")] = TextStringObject(text)
        writer.add_annotation(i, annot)
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


CASES = [
    ("docx", DocxAdapter(), make_docx),
    ("xlsx", XlsxAdapter(), make_xlsx),
    ("pdf", PdfAdapter(), make_pdf),
]


# ------------------------------------------------------------- registry -----
def test_adapter_for_known_extensions():
    assert isinstance(adapter_for("report.docx"), DocxAdapter)
    assert isinstance(adapter_for("Orders.XLSX"), XlsxAdapter)
    assert isinstance(adapter_for("a/b/scan.pdf"), PdfAdapter)
    assert set(SUPPORTED) >= {".docx", ".xlsx", ".pdf"}


def test_adapter_for_unknown_extensions():
    for name in ("notes.txt", "archive.zip", "noext", ""):
        assert adapter_for(name) is None


# ---------------------------------------------------------- round trips -----
@pytest.mark.parametrize("kind,adapter,build", CASES, ids=[c[0] for c in CASES])
def test_read_rewrite_read(kind, adapter, build):
    data = build([("Acquisitions register", "ba-item:17"),
                  ("BA website", "https://www.bibalex.org/")])

    before = adapter.read_links(data)
    assert [link.url for link in before] == ["ba-item:17", "https://www.bibalex.org/"]
    assert [link.anchor_text for link in before] == ["Acquisitions register", "BA website"]
    assert all(link.location_hint for link in before)

    out = adapter.rewrite(data, {"ba-item:17": "../Acquisitions/2024/orders.csv"})
    after = adapter.read_links(out)
    assert [link.url for link in after] == ["../Acquisitions/2024/orders.csv",
                                            "https://www.bibalex.org/"]
    assert [link.anchor_text for link in after] == ["Acquisitions register", "BA website"]


@pytest.mark.parametrize("kind,adapter,build", CASES, ids=[c[0] for c in CASES])
def test_rewrite_ignores_urls_it_was_not_given(kind, adapter, build):
    data = build([("Register", "ba-item:17")])
    out = adapter.rewrite(data, {"ba-item:99": "elsewhere.txt"})
    assert [link.url for link in adapter.read_links(out)] == ["ba-item:17"]


@pytest.mark.parametrize("kind,adapter,build", CASES, ids=[c[0] for c in CASES])
def test_documents_without_links_read_empty(kind, adapter, build):
    assert adapter.read_links(build([])) == []


# ----------------------------------------------- format-specific content ----
def test_docx_keeps_prose_and_relationship_ids():
    data = make_docx([("Register", "ba-item:17")], prose="Cataloging notes.")
    hint = DocxAdapter().read_links(data)[0].location_hint
    assert hint.startswith("rId")

    out = DocxAdapter().rewrite(data, {"ba-item:17": "Acquisitions/orders.csv"})
    doc = Document(io.BytesIO(out))
    assert doc.paragraphs[0].text == "Cataloging notes."
    rels = {r.rId: r.target_ref for r in doc.part.rels.values() if r.is_external}
    assert rels == {hint: "Acquisitions/orders.csv"}, "the rId must be reused, not re-issued"
    texts = ["".join(t.text or "" for t in h.iter(qn("w:t")))
             for h in doc.element.body.iter(qn("w:hyperlink"))]
    assert texts == ["Register"]


def test_xlsx_location_hint_is_a_cell_reference():
    data = make_xlsx([("Register", "ba-item:17")], cells=["B2"])
    assert XlsxAdapter().read_links(data)[0].location_hint == "Sheet1!B2"

    out = XlsxAdapter().rewrite(data, {"ba-item:17": "Acquisitions/orders.csv"})
    ws = load_workbook(io.BytesIO(out))["Sheet1"]
    assert ws["A1"].value == "Cataloging notes."
    assert ws["B2"].value == "Register"
    assert ws["B2"].hyperlink.target == "Acquisitions/orders.csv"


def test_pdf_location_hint_names_the_page_and_rect():
    data = make_pdf([("Register", "ba-item:17"), ("Second", "ba-item:18")])
    hints = [link.location_hint for link in PdfAdapter().read_links(data)]
    assert hints == ["page 1 rect 10,10,100,30", "page 2 rect 10,10,100,30"]

    out = PdfAdapter().rewrite(data, {"ba-item:18": "Acquisitions/orders.csv"})
    reader = PdfReader(io.BytesIO(out))
    assert len(reader.pages) == 2, "a rewrite must not drop pages"
    annot = reader.pages[1]["/Annots"][0].get_object()
    assert annot["/A"]["/URI"] == "Acquisitions/orders.csv"
    assert str(annot["/Contents"]) == "Second"


def test_pdf_ignores_non_uri_annotations():
    """An internal /GoTo link is not ours to list or rewrite."""
    writer = PdfWriter()
    writer.add_blank_page(200, 200)
    action = DictionaryObject()
    action[NameObject("/S")] = NameObject("/GoTo")
    annot = DictionaryObject()
    annot[NameObject("/Subtype")] = NameObject("/Link")
    annot[NameObject("/Rect")] = ArrayObject([FloatObject(v) for v in (0, 0, 10, 10)])
    annot[NameObject("/A")] = action
    writer.add_annotation(0, annot)
    buf = io.BytesIO()
    writer.write(buf)
    assert PdfAdapter().read_links(buf.getvalue()) == []
