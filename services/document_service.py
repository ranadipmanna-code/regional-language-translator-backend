"""
Document handling for DOCX (and PDF) translation.

DOCX  — the translated text is written back into the ORIGINAL file, so every
        heading, bullet, style and layout is preserved exactly. We only swap
        the words inside each paragraph.
PDF   — PDFs have no reliable paragraph structure to rewrite in place, so we
        extract the text, translate it, and produce a clean editable DOCX
        (not a pixel copy of the PDF). DOCX in/out is the high-fidelity path.

Flow across the API:
  1. parse_document()  -> (segments, working_docx_bytes)
       segments = [{index, original, style}]  (non-empty paragraphs only)
       working_docx = the DOCX whose paragraphs those indices point into
  2. (translate the segment texts elsewhere)
  3. apply_translations(working_docx_bytes, segments_with_translations) -> DOCX
"""

import io
import re

from docx import Document

SUPPORTED_EXTENSIONS = (".docx", ".pdf")


class DocumentError(Exception):
    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.message = message
        self.status_code = status_code


def _docx_segments(doc: Document) -> list[dict]:
    """Collect non-empty paragraphs with their absolute index and style."""
    segments = []
    for i, p in enumerate(doc.paragraphs):
        text = p.text.strip()
        if text:
            segments.append(
                {
                    "index": i,
                    "original": text,
                    "style": p.style.name if p.style else "",
                }
            )
    return segments


def _pdf_to_docx(data: bytes) -> Document:
    """Extract text from a PDF into a plain DOCX, one paragraph per text block."""
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(data))
    doc = Document()
    for page in reader.pages:
        text = page.extract_text() or ""
        # Split into blocks on blank lines; collapse soft wraps within a block.
        for block in re.split(r"\n\s*\n", text):
            block = re.sub(r"\s+", " ", block).strip()
            if block:
                doc.add_paragraph(block)
    return doc


def parse_document(data: bytes, filename: str) -> tuple[list[dict], bytes, str]:
    """
    Returns (segments, working_docx_bytes, kind).
    `working_docx_bytes` is always a DOCX whose paragraph indices match the
    segment indices, so translations can be written back later.
    """
    name = (filename or "").lower()
    if name.endswith(".docx"):
        try:
            doc = Document(io.BytesIO(data))
        except Exception:
            raise DocumentError("That doesn't look like a valid .docx file.")
        kind = "docx"
    elif name.endswith(".pdf"):
        try:
            doc = _pdf_to_docx(data)
        except Exception:
            raise DocumentError("Could not read text from that PDF.")
        kind = "pdf"
    else:
        raise DocumentError("Please upload a .docx or .pdf file.")

    segments = _docx_segments(doc)
    if not segments:
        raise DocumentError("No readable text found in the document.")

    buffer = io.BytesIO()
    doc.save(buffer)
    return segments, buffer.getvalue(), kind


def _set_paragraph_text(paragraph, text: str) -> None:
    """
    Replace a paragraph's text while keeping its style and first-run formatting.
    The paragraph style (Heading, List, Body) is paragraph-level, so it is
    always preserved; only inline formatting on the first run is kept.
    """
    if paragraph.runs:
        paragraph.runs[0].text = text
        for run in paragraph.runs[1:]:
            run.text = ""
    else:
        paragraph.add_run(text)


def _delete_paragraph(paragraph) -> None:
    """Remove a paragraph element from the document."""
    element = paragraph._element
    element.getparent().remove(element)
    paragraph._p = paragraph._element = None


def apply_translations(
    working_docx: bytes, segments: list[dict], drop_empty: bool = True
) -> bytes:
    """
    Write each segment's `translated` text into the matching paragraph of the
    working DOCX and return the finished file.

    With drop_empty=True, blank spacer paragraphs are removed so the output has
    no gaps. Paragraphs that carry a border (horizontal-rule dividers) are kept
    even when empty, so real section dividers survive.
    """
    doc = Document(io.BytesIO(working_docx))
    by_index = {
        int(s["index"]): (s.get("translated") or "")
        for s in segments
        if "index" in s
    }
    paragraphs = doc.paragraphs
    for index, translated in by_index.items():
        if translated and 0 <= index < len(paragraphs):
            _set_paragraph_text(paragraphs[index], translated)

    if drop_empty:
        from docx.oxml.ns import qn

        for paragraph in list(doc.paragraphs):
            if paragraph.text.strip():
                continue
            el = paragraph._element
            pPr = el.find(qn("w:pPr"))
            # Keep an empty paragraph if it carries anything structural:
            #  - a border (horizontal-rule divider)
            #  - a drawing/shape (e.g. the section divider lines, a logo anchor)
            #  - a section break (sectPr) that defines page/header/footer layout
            has_border = pPr is not None and pPr.find(qn("w:pBdr")) is not None
            has_drawing = el.find(".//" + qn("w:drawing")) is not None
            has_pict = el.find(".//" + qn("w:pict")) is not None
            has_sectpr = pPr is not None and pPr.find(qn("w:sectPr")) is not None
            if not (has_border or has_drawing or has_pict or has_sectpr):
                _delete_paragraph(paragraph)

    out = io.BytesIO()
    doc.save(out)
    return out.getvalue()
