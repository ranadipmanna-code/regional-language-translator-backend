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

# Bump this whenever document_service changes, so /api/health shows which version
# is actually running on the server. If health shows an older value than this,
# the new code is NOT deployed yet.
SERVICE_VERSION = "2026-12-22-pptx-v13-noghost"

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


# ---------------------------------------------------------------------------
# Inline-formatting tags
#
# A paragraph's bold/italic/highlighted words only live in its RUNS. If we send
# the plain paragraph text to the translator, that information is gone and can't
# be recovered from the translated string (we can't know which translated words
# were the bold ones). So we serialise the runs into a lightly tagged string —
# <b>bold</b>, <i>italic</i>, <h>highlighted</h> — translate THAT (instructing
# the engine to keep the tags around the same words), then rebuild the runs from
# the tagged translation. Plain paragraphs produce no tags and behave as before.
# ---------------------------------------------------------------------------
_MARKUP_TAG_RE = re.compile(r"</?([bih])>")
# Broader: also catches bracket-less fragments (<b, </h) an engine may mangle,
# used only when cleaning up a translation whose tags didn't parse.
_MARKUP_STRIP_RE = re.compile(r"</?[bih]>?")


def _run_fmt(run) -> tuple:
    """(highlight, bold, italic) booleans for a run."""
    from docx.enum.text import WD_COLOR_INDEX

    hl = run.font.highlight_color
    highlighted = hl is not None and hl != WD_COLOR_INDEX.AUTO
    return (highlighted, bool(run.bold), bool(run.italic))


def _serialize_runs(paragraph) -> str:
    """Turn a paragraph's runs into a tag-annotated string. Adjacent runs with
    the same formatting are merged so we don't emit redundant tags."""
    merged: list[list] = []  # [flags, text]
    for r in paragraph.runs:
        if not r.text:
            continue
        f = _run_fmt(r)
        if merged and merged[-1][0] == f:
            merged[-1][1] += r.text
        else:
            merged.append([f, r.text])
    out = []
    for (h, b, i), t in merged:
        open_t = close_t = ""
        if h:
            open_t += "<h>"; close_t = "</h>" + close_t
        if b:
            open_t += "<b>"; close_t = "</b>" + close_t
        if i:
            open_t += "<i>"; close_t = "</i>" + close_t
        out.append(open_t + t + close_t)
    return "".join(out).strip() if out else paragraph.text.strip()


def _docx_segments(doc: Document) -> list[dict]:
    """Collect non-empty paragraphs with their absolute index and style.

    `original` carries inline-formatting tags (<b>/<i>/<h>) so bold, italic and
    highlighted spans survive translation; plain paragraphs are unchanged.
    """
    segments = []
    for i, p in enumerate(doc.paragraphs):
        if p.text.strip():
            segments.append(
                {
                    "index": i,
                    "original": _serialize_runs(p),
                    "style": p.style.name if p.style else "",
                }
            )
    return segments


_PDF_LABEL_RE = re.compile(r"^([^:–\-]{1,45}[:–\-])\s+(.*)$", re.S)


def _pdf_clear_runs(paragraph) -> None:
    for r in list(paragraph.runs):
        r._element.getparent().remove(r._element)


def _relocate_template_graphics(doc: Document) -> None:
    """
    Fix broken pagination from PDF template chrome.

    A branded PDF (e.g. Anudip facilitator guides) repeats decorative graphics on
    every page — a logo band at the top, a curved banner at the bottom. pdf2docx
    can only extract these as INLINE images dropped into the body text flow. Once
    the text is translated (Bengali/Kannada run longer), the body reflows and those
    fixed-position graphics get shoved into the middle of the document, stranding a
    banner alone on an otherwise blank page with a large white gap.

    A graphic that repeats on most pages is template chrome, not content, so we:
      1. remove every inline copy from the body (and the now-empty paragraph), then
      2. put it back where it belongs — a page HEADER (compact marks like a logo)
         or FOOTER (wide decorative bands) — so it repeats correctly on every page
         WITHOUT interrupting the text. A one-off image (a real diagram) appears
         only once and is left untouched.
    """
    import hashlib
    from collections import Counter

    body = doc.element.body
    part = doc.part

    # --- 0) Flatten per-page sections --------------------------------------
    # pdf2docx emits ONE Word section per PDF page (here: 8), each a "next page"
    # break. Those forced breaks are the main cause of the blank/short pages: once
    # translated text reflows, every section still starts on a fresh page, leaving
    # a banner or a few lines stranded with white space below. We strip the
    # intermediate section breaks (the sectPr stored in a paragraph's pPr) so the
    # whole document becomes one continuous section; the final body-level sectPr
    # (page size + margins) is kept as the single section definition.
    for ppr in list(body.findall(".//" + qn("w:pPr"))):
        sect = ppr.find(qn("w:sectPr"))
        if sect is not None:
            ppr.remove(sect)
            host = ppr.getparent()  # the w:p that carried the section break
            if host is not None and host.tag == qn("w:p") and host.getparent() is not None:
                has_text = any((t.text or "").strip() for t in host.findall(".//" + qn("w:t")))
                has_img = host.find(".//" + qn("w:drawing")) is not None
                if not has_text and not has_img:
                    host.getparent().remove(host)

    # Collect every body drawing with its embedded-image hash + display size.
    found = []  # (drawing_el, hash, cx_emu, cy_emu, blob)
    for d in list(body.iter(qn("w:drawing"))):
        blip = d.find(".//" + qn("a:blip"))
        rid = blip.get(qn("r:embed")) if blip is not None else None
        ext = d.find(".//" + qn("wp:extent"))
        cx = int(ext.get("cx")) if ext is not None and ext.get("cx") else 0
        cy = int(ext.get("cy")) if ext is not None and ext.get("cy") else 0
        h = blob = None
        if rid:
            try:
                blob = part.related_parts[rid].blob
                h = hashlib.md5(blob).hexdigest()
            except Exception:
                pass
        found.append((d, h, cx, cy, blob))

    counts = Counter(h for (_, h, *_rest) in found if h)
    EMU = 914400

    def _is_band(cx, cy):
        # wide, thin, page-spanning strip => decorative banner/divider
        return cy and (cx / cy) >= 4 and cx >= int(4.5 * EMU)

    # A graphic is template chrome if it repeats on several pages (logo/banner) OR
    # is a wide decorative band by shape (covers banners that don't byte-match
    # across pages, so the fix isn't tied to one specific document).
    strip_h = {h for h, c in counts.items() if c >= 3}  # repeats on ≥3 pages
    strip_el = set()
    for (d, h, cx, cy, _blob) in found:
        if (h in strip_h) or _is_band(cx, cy):
            strip_el.add(id(d))

    def _is_template(d, h, cx, cy):
        return id(d) in strip_el

    if not strip_el:
        return  # only one-off content images; leave them in place

    # Keep one representative (blob + size) per distinct template graphic.
    rep = {}
    for (d, h, cx, cy, blob) in found:
        if _is_template(d, h, cx, cy) and blob:
            key = h or id(d)
            if key not in rep:
                rep[key] = (blob, cx, cy)

    # 1) Strip every inline copy (and its empty host paragraph) from the body.
    for (d, h, cx, cy, _blob) in found:
        if not _is_template(d, h, cx, cy):
            continue
        run = d.getparent()
        para = run.getparent() if run is not None else None
        if run is not None and run.getparent() is not None:
            run.getparent().remove(run)
        if para is not None and para.tag == qn("w:p") and para.getparent() is not None:
            has_text = any((t.text or "").strip() for t in para.findall(".//" + qn("w:t")))
            has_more = para.find(".//" + qn("w:drawing")) is not None
            if not has_text and not has_more:
                para.getparent().remove(para)

    # 1b) Collapse runs of consecutive blank paragraphs left behind, so leftover
    #     whitespace doesn't push content onto half-empty pages.
    prev_blank = False
    for p in list(body.findall(qn("w:p"))):
        is_blank = (
            not any((t.text or "").strip() for t in p.findall(".//" + qn("w:t")))
            and p.find(".//" + qn("w:drawing")) is None
        )
        if is_blank and prev_blank and p.getparent() is not None:
            p.getparent().remove(p)
            continue
        prev_blank = is_blank

    # 2) Re-place each template graphic into the header (compact) or footer (band).
    try:
        import os
        import tempfile
        from docx.shared import Emu
        from docx.enum.text import WD_ALIGN_PARAGRAPH

        sec = doc.sections[0]
        try:
            content_w = sec.page_width - sec.left_margin - sec.right_margin
        except Exception:
            content_w = sec.page_width
        tmp = tempfile.mkdtemp()
        used = set()

        def _place(blob, cx, cy, where, full):
            container = sec.footer if where == "footer" else sec.header
            container.is_linked_to_previous = False
            para = container.paragraphs[0]
            if where not in used:
                para.text = ""  # clear the default empty run once per container
                used.add(where)
            path = os.path.join(tmp, hashlib.md5(blob).hexdigest()[:10] + ".img")
            with open(path, "wb") as f:
                f.write(blob)
            run = para.add_run()
            if full:
                para.alignment = WD_ALIGN_PARAGRAPH.CENTER
                run.add_picture(path, width=content_w)
            else:
                para.alignment = WD_ALIGN_PARAGRAPH.RIGHT
                run.add_picture(path, width=Emu(cx) if cx else None)

        for h, (blob, cx, cy) in rep.items():
            aspect = (cx / cy) if cy else 99
            # wide, thin band -> footer banner; compact mark -> header logo
            if aspect >= 4:
                _place(blob, cx, cy, "footer", full=True)
            else:
                _place(blob, cx, cy, "header", full=False)
    except Exception:
        # Re-placement is a bonus; the body is already clean either way.
        pass


def _pdf_to_docx(data: bytes) -> Document:
    """
    Convert a PDF to a FORMATTED DOCX, then reconstruct a bold/heading hierarchy.

    pdf2docx keeps the text and images faithfully, but a PDF's fonts rarely encode
    weight differences the converter can read — so it tends to flag everything (or
    nothing) bold. We therefore drop the converter's unreliable bold and rebuild
    structure from the text itself: the first short line becomes a centered title,
    "N. ..." lines become headings, and "Label:" / "Label -" prefixes become bold
    labels with a normal body. This is BEST-EFFORT — a PDF has no real structure,
    so a .docx source is always more faithful.
    """
    import os
    import tempfile
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from pdf2docx import Converter

    with tempfile.TemporaryDirectory() as td:
        pdf_path = os.path.join(td, "in.pdf")
        docx_path = os.path.join(td, "out.docx")
        with open(pdf_path, "wb") as f:
            f.write(data)
        cv = Converter(pdf_path)
        try:
            cv.convert(docx_path)
        finally:
            cv.close()
        doc = Document(docx_path)

    def _set_style(p, name):
        try:
            p.style = doc.styles[name]
        except KeyError:
            pass

    first_seen = False
    for p in doc.paragraphs:
        txt = re.sub(r"\s+", " ", p.text.replace("​", "")).strip()
        if not txt:
            continue
        # Title: first substantial, short line -> centered Heading 1
        if not first_seen and len(txt) < 70:
            _pdf_clear_runs(p)
            p.add_run(txt).bold = True
            _set_style(p, "Heading 1")
            p.alignment = WD_ALIGN_PARAGRAPH.CENTER
            first_seen = True
            continue
        first_seen = True
        # Numbered heading "N. Title" (short) -> Heading 2
        if re.match(r"^\d+\.\s+\S", txt) and len(txt) < 80:
            _pdf_clear_runs(p)
            p.add_run(txt).bold = True
            _set_style(p, "Heading 2")
            continue
        # Label prefix "Label:" / "Label -" (<=6 words) -> bold label + normal body
        m = _PDF_LABEL_RE.match(txt)
        if m and len(m.group(1).split()) <= 6:
            label, body = m.group(1), m.group(2)
            _pdf_clear_runs(p)
            p.add_run(label + " ").bold = True
            if body:
                p.add_run(body)
            p.alignment = WD_ALIGN_PARAGRAPH.LEFT
            continue
        # Plain body: rebuild as one clean run (drops the converter's noisy bold).
        # Force LEFT alignment: pdf2docx often leaves paragraphs JUSTIFIED, which
        # stretches short/untranslated lines into ugly edge-to-edge word gaps.
        _pdf_clear_runs(p)
        p.add_run(txt)
        p.alignment = WD_ALIGN_PARAGRAPH.LEFT

    # Lift repeated template graphics (logo/banner) out of the body flow and into
    # the page header/footer, so they no longer strand on blank pages.
    _relocate_template_graphics(doc)

    return doc


def parse_document(data: bytes, filename: str) -> tuple[list[dict], bytes, str]:
    """
    Returns (segments, working_docx_bytes, kind).
    `working_docx_bytes` is always a DOCX whose paragraph indices match the
    segment indices, so translations can be written back later.
    """
    name = (filename or "").lower()

    # PowerPoint: translate in place (slides keep their layout, images, shapes).
    from services import pptx_service

    if pptx_service.is_pptx(filename, data):
        try:
            segments, working = pptx_service.parse(data)
        except ValueError as exc:
            raise DocumentError(str(exc))
        return segments, working, "pptx"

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
        raise DocumentError("Please upload a .pptx, .docx or .pdf file.")

    segments = _docx_segments(doc)
    if not segments:
        raise DocumentError("No readable text found in the document.")

    buffer = io.BytesIO()
    doc.save(buffer)
    return segments, buffer.getvalue(), kind


def _is_bold_run(run) -> bool:
    rpr = run._element.find(qn("w:rPr"))
    return rpr is not None and rpr.find(qn("w:b")) is not None


def _parse_markup(s: str):
    """Parse an inline-tagged string into [(text, (h, b, i)), ...].

    Returns None if the tags are malformed/unbalanced, so the caller can fall
    back to the plain-text path instead of leaking stray tags into the output.
    """
    spans = []
    stack = []
    pos = 0

    def flags():
        return ("h" in stack, "b" in stack, "i" in stack)

    for m in _MARKUP_TAG_RE.finditer(s):
        chunk = s[pos:m.start()]
        if chunk:
            spans.append((chunk, flags()))
        tag = m.group(1)
        closing = m.group(0)[1] == "/"
        if closing:
            if not stack or tag not in stack:
                return None  # unbalanced close
            # pop to the matching tag (tolerate mild mis-nesting)
            while stack and stack[-1] != tag:
                stack.pop()
            if stack:
                stack.pop()
        else:
            stack.append(tag)
        pos = m.end()
    tail = s[pos:]
    if tail:
        spans.append((tail, flags()))
    if stack:
        return None  # unclosed tag
    # merge adjacent spans with identical flags
    merged = []
    for text, f in spans:
        if merged and merged[-1][1] == f:
            merged[-1][0] += text
        else:
            merged.append([text, f])
    return [(t, f) for t, f in merged if t]


def _apply_markup(paragraph, text: str) -> bool:
    """Rebuild a paragraph's runs from an inline-tagged translation. Returns
    False (leaving the paragraph untouched) if the tags don't parse, so the
    caller can fall back to the plain-text heuristic."""
    from docx.enum.text import WD_COLOR_INDEX

    spans = _parse_markup(text)
    if not spans:
        return False

    # Preserve base size/font and the original highlight colour.
    text_runs = [r for r in paragraph.runs if r.text and r.text.strip()] or paragraph.runs
    base = text_runs[0] if text_runs else None
    base_size = base.font.size if base is not None else None
    base_name = base.font.name if base is not None else None
    hl_color = None
    for r in paragraph.runs:
        c = r.font.highlight_color
        if c is not None and c != WD_COLOR_INDEX.AUTO:
            hl_color = c
            break
    if hl_color is None:
        hl_color = WD_COLOR_INDEX.YELLOW

    for r in list(paragraph.runs):
        r._element.getparent().remove(r._element)

    for content, (h, b, i) in spans:
        run = paragraph.add_run(content)
        if base_size is not None:
            run.font.size = base_size
        if base_name:
            run.font.name = base_name
        run.bold = True if b else None  # None => inherit style (keeps headings bold)
        run.italic = True if i else None
        if h:
            run.font.highlight_color = hl_color
    return True


def _set_paragraph_text(paragraph, text: str) -> None:
    """
    Replace a paragraph's text while keeping its style and run formatting.

    If the translation carries inline-formatting tags (<b>/<i>/<h>), rebuild the
    runs from them so bold/italic/highlight land on the right words. Otherwise
    (or if the tags are malformed) strip any stray tags and use the plain-text
    path below.

    Most paragraphs are uniformly formatted, so the translated text goes into the
    first run (keeping its bold/italic/size) and the other runs are cleared; the
    paragraph style (Heading, List, Body) and alignment are paragraph-level and
    always survive.

    The exception is an inline "bold label + normal body" paragraph — e.g.
    "Chatgpt: Explain ...", "Task 1: Use ...", "Definition and Overview - ...".
    There the leading run(s) are bold and the rest are not. Collapsing everything
    into the first run would make the whole line bold (or whole line normal). So
    we split the translated text at the label boundary (the ':' or '-' that ends
    the label), keep the label in the bold run, and put the body in a normal run —
    so the Bengali keeps the same inline bold the English had.
    """
    # Preferred path: inline-formatting tags carried through translation.
    if _MARKUP_TAG_RE.search(text):
        if _apply_markup(paragraph, text):
            return
        text = _MARKUP_STRIP_RE.sub("", text)  # malformed -> drop tags, continue

    runs = paragraph.runs
    if not runs:
        paragraph.add_run(text)
        return

    text_runs = [r for r in runs if r.text and r.text.strip()] or runs
    has_bold_prefix = _is_bold_run(text_runs[0]) and any(
        not _is_bold_run(r) for r in text_runs
    )

    if has_bold_prefix:
        orig_label = "".join(r.text for r in text_runs if _is_bold_run(r))
        boundary = ":" if ":" in orig_label else ("-" if "-" in orig_label else None)
        if boundary and boundary in text:
            cut = text.index(boundary) + 1
            label_text = text[:cut].strip()
            body_text = text[cut:].strip()
            bold_run = text_runs[0]
            normal_run = next((r for r in text_runs if not _is_bold_run(r)), None)
            bold_run.text = label_text
            if normal_run is not None:
                normal_run.text = (" " + body_text) if body_text else ""
            for r in runs:
                if r is not bold_run and r is not normal_run:
                    r.text = ""
            return

    # Uniform paragraph: write into the first run that ACTUALLY HOLDS TEXT, not
    # runs[0]. Word often starts a paragraph with an empty artifact run that has
    # bold turned off (w:b=0); writing the translation there would override the
    # paragraph style's bold and silently de-bold a heading. text_runs[0] is the
    # first real run and carries the correct (style-inherited) formatting.
    target = text_runs[0]
    target.text = text
    for run in runs:
        if run is not target:
            run.text = ""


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

    A PowerPoint working file is detected and translated in place instead.
    """
    from services import pptx_service

    if pptx_service.is_pptx("", working_docx):
        return pptx_service.apply(working_docx, segments)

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
