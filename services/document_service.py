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
from docx.oxml import OxmlElement
from docx.oxml.ns import qn

SUPPORTED_EXTENSIONS = (".docx", ".pdf")

# --- Complex-script (Indic) font fix ----------------------------------------
# Facilitator-guide templates set the complex-script font (w:cs) to a Latin-only
# font such as Verdana. Word/WPS then tries to shape Bengali/Kannada/Hindi/etc.
# conjuncts with that Latin font and breaks them into visible gaps
# ("কর্মস্থল" -> "কর্ মস্ থল"). The text is correct; only the font is wrong.
# We repoint the complex-script slot at an Indic-capable font. The Latin slot
# (ascii/hAnsi) is left alone, so kept-English terms (GenAI, ChatGPT) and all
# bold / colour / heading formatting are untouched.
#
# The complex-script font must be one that is actually INSTALLED on the machine
# that opens the .docx — an unavailable font (e.g. Windows-only "Nirmala UI" on a
# Mac) is NOT substituted by WPS/Word and the Indic text renders broken. The
# facilitator guides are opened in WPS on macOS, so we use per-script fonts that
# ship with macOS. For a Windows audience, change these to "Nirmala UI" (covers
# all scripts) or per-script "Vrinda"/"Tunga"/"Mangal".
MACOS_INDIC_FONTS = {
    (0x0980, 0x09FF): "Bangla MN",      # Bengali / Assamese
    (0x0900, 0x097F): "Devanagari MN",  # Hindi, Marathi
    (0x0C80, 0x0CFF): "Kannada MN",     # Kannada
    (0x0B80, 0x0BFF): "Tamil MN",       # Tamil
    (0x0C00, 0x0C7F): "Telugu MN",      # Telugu
    (0x0A80, 0x0AFF): "Gujarati MN",    # Gujarati
    (0x0B00, 0x0B7F): "Oriya MN",       # Odia
    (0x0A00, 0x0A7F): "Gurmukhi MN",    # Punjabi
    (0x0D00, 0x0D7F): "Malayalam MN",   # Malayalam
}
FALLBACK_INDIC_FONT = "Nirmala UI"


def _pick_indic_font(texts) -> "str | None":
    """Pick the font for the dominant Indian script across the translated text.
    Returns None when there is no Indic text (English-only output)."""
    counts: dict[str, int] = {}
    for text in texts:
        for ch in (text or ""):
            o = ord(ch)
            for (lo, hi), font in MACOS_INDIC_FONTS.items():
                if lo <= o <= hi:
                    counts[font] = counts.get(font, 0) + 1
                    break
    if not counts:
        return None
    return max(counts, key=counts.get)

# Besides the font, bold/italic/size for complex scripts live in their OWN run
# properties: w:bCs (bold), w:iCs (italic), w:szCs (size) — separate from the
# Latin w:b / w:i / w:sz. Templates authored for English set only the Latin
# ones, so bold headings and labels render bold in English but NOT in Bengali.
# We mirror each Latin property onto its complex-script twin so formatting matches.
_CS_MIRROR = (("w:b", "w:bCs"), ("w:i", "w:iCs"), ("w:sz", "w:szCs"))

# Devanagari (0900) through Malayalam (0D7F) — all major Indian scripts.
def _has_indic(text: str) -> bool:
    return any(0x0900 <= ord(ch) <= 0x0DFF for ch in (text or ""))


def _set_cs_font(rfonts, font: str) -> None:
    """Set the Indic font on the slots an app may use for Indian-script text —
    w:hAnsi, w:eastAsia, w:cs — while LEAVING w:ascii alone so Latin/English
    terms keep their original font. Crucial: WPS Office routes Bengali/Kannada to
    the hAnsi slot, not the complex-script (cs) slot, so setting only w:cs has no
    visible effect — hAnsi must be set too."""
    for slot in ("w:hAnsi", "w:eastAsia", "w:cs"):
        rfonts.set(qn(slot), font)
    for themed in ("w:hAnsiTheme", "w:eastAsiaTheme", "w:cstheme"):
        if rfonts.get(qn(themed)) is not None:
            del rfonts.attrib[qn(themed)]


def _ensure_rfonts(rpr):
    rf = rpr.find(qn("w:rFonts"))
    if rf is None:
        rf = OxmlElement("w:rFonts")
        rpr.insert(0, rf)
    return rf


def _mirror_cs(rpr) -> None:
    """Copy each Latin run-property (b/i/sz) onto its complex-script twin
    (bCs/iCs/szCs) so bold/italic/size apply to Indian-script text too."""
    for latin, cs in _CS_MIRROR:
        l = rpr.find(qn(latin))
        if l is None:
            continue
        c = rpr.find(qn(cs))
        if c is None:
            c = OxmlElement(cs)
            l.addnext(c)  # bCs directly follows b, iCs follows i, etc.
        val = l.get(qn("w:val"))
        if val is not None:
            c.set(qn("w:val"), val)


def _set_complex_script_font(doc: Document, font: str) -> None:
    """Fix Indian-script rendering: point the complex-script font slot at `font`
    (so conjuncts shape correctly instead of breaking into gaps) AND mirror
    bold/italic/size onto the complex-script properties (so headings and bold
    labels render bold in Bengali/Kannada/etc., matching the English)."""
    styles_el = doc.styles.element
    # styles + document defaults: font + formatting mirror
    for rpr in styles_el.iter(qn("w:rPr")):
        rf = rpr.find(qn("w:rFonts"))
        if rf is not None:
            _set_cs_font(rf, font)
        _mirror_cs(rpr)
    for rprdef in styles_el.iter(qn("w:rPrDefault")):
        rpr = rprdef.find(qn("w:rPr"))
        if rpr is not None:
            _set_cs_font(_ensure_rfonts(rpr), font)
            _mirror_cs(rpr)

    # body: mirror formatting on every run-property block (runs + paragraph marks)
    for rpr in doc.element.body.iter(qn("w:rPr")):
        _mirror_cs(rpr)

    # body: set the Indic font on every run that actually holds Indic text
    def _font_fix(paragraphs):
        for p in paragraphs:
            for r in p.runs:
                if _has_indic(r.text):
                    _set_cs_font(_ensure_rfonts(r._element.get_or_add_rPr()), font)

    _font_fix(doc.paragraphs)
    for table in doc.tables:
        for row in table.rows:
            for cell in row.cells:
                _font_fix(cell.paragraphs)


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

    # Fix Indic conjunct rendering + complex-script bold/italic/size if the
    # output carries any Indian-script text. No-op for English-only output.
    indic_font = _pick_indic_font(s.get("translated") or "" for s in segments)
    if indic_font:
        _set_complex_script_font(doc, indic_font)

    out = io.BytesIO()
    doc.save(out)
    return out.getvalue()
