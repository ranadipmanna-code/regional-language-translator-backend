"""
PowerPoint (.pptx) translation.

Why this exists: a slide deck is NOT a document. A PDF/DOCX pipeline reflows
text and images onto a page, which destroys a designed slide (absolute-
positioned text boxes, photo frames, backgrounds). A .pptx, by contrast, has
real structure — slides -> shapes -> text frames -> paragraphs -> runs — so we
translate only the TEXT inside each run and leave every image, shape, position,
colour, table and background exactly where it is. The template is preserved
because nothing moves.

Design mirrors the DOCX flow so the rest of the backend is unchanged:
  parse(data)            -> (segments, working_bytes)   # working = original pptx
  apply(working, segs)   -> translated pptx bytes

Paragraph<->segment mapping is positional: parse() and apply() both walk the
deck with the SAME deterministic order and the SAME non-empty filter, so
segment index N always refers to the N-th translatable paragraph. (We can't ship
live paragraph objects through the HTTP round-trip, so apply() re-opens the deck
and re-walks it — exactly how the DOCX path re-opens the working file.)
"""

import io
import zipfile

from pptx import Presentation
from pptx.enum.shapes import MSO_SHAPE_TYPE
from pptx.oxml.ns import qn as _pqn

from services.document_service import (
    _MARKUP_STRIP_RE,
    _MARKUP_TAG_RE,
    _parse_markup,
)

# Complex-script font for Indian scripts. PowerPoint routes Bengali/Kannada/etc.
# glyphs through the <a:cs> (complex-script) slot; setting it keeps conjuncts
# shaping correctly. Nirmala UI covers the major Indic scripts; if it's absent
# on the viewer's machine, PowerPoint substitutes another Indic-capable font.
_INDIC_CS_FONT = "Nirmala UI"
_INDIC_RANGES = (
    (0x0900, 0x097F),  # Devanagari
    (0x0980, 0x09FF),  # Bengali
    (0x0A80, 0x0AFF),  # Gujarati
    (0x0B00, 0x0B7F),  # Oriya
    (0x0B80, 0x0BFF),  # Tamil
    (0x0C00, 0x0C7F),  # Telugu
    (0x0C80, 0x0CFF),  # Kannada
    (0x0D00, 0x0D7F),  # Malayalam
    (0x0A00, 0x0A7F),  # Gurmukhi
)


def _has_indic(text: str) -> bool:
    for ch in text:
        o = ord(ch)
        for lo, hi in _INDIC_RANGES:
            if lo <= o <= hi:
                return True
    return False


def _walk_shapes(shapes):
    """Yield every shape, descending into groups."""
    for sh in shapes:
        if sh.shape_type == MSO_SHAPE_TYPE.GROUP:
            yield from _walk_shapes(sh.shapes)
        else:
            yield sh


def _iter_paragraphs(prs):
    """Every text paragraph in the deck, in a stable order: text frames and
    table cells, including inside grouped shapes, across all slides."""
    for slide in prs.slides:
        for sh in _walk_shapes(slide.shapes):
            if sh.has_text_frame:
                for para in sh.text_frame.paragraphs:
                    yield para
            elif sh.has_table:
                for row in sh.table.rows:
                    for cell in row.cells:
                        for para in cell.text_frame.paragraphs:
                            yield para


def _serialize_para(para) -> str:
    """Join a paragraph's runs into a tag-annotated string (<b>/<i>), merging
    adjacent runs that share formatting. Matches the DOCX serialisation so the
    same engine prompt and parser apply."""
    merged: list[list] = []
    for r in para.runs:
        if not r.text:
            continue
        f = (bool(r.font.bold), bool(r.font.italic))
        if merged and merged[-1][0] == f:
            merged[-1][1] += r.text
        else:
            merged.append([f, r.text])
    out = []
    for (b, i), t in merged:
        o = c = ""
        if b:
            o += "<b>"; c = "</b>" + c
        if i:
            o += "<i>"; c = "</i>" + c
        out.append(o + t + c)
    return "".join(out).strip()


def _set_cs_font(run, font: str) -> None:
    rPr = run._r.get_or_add_rPr()
    cs = rPr.find(_pqn("a:cs"))
    if cs is None:
        cs = rPr.makeelement(_pqn("a:cs"), {})
        rPr.append(cs)
    cs.set("typeface", font)


def _set_para(para, tagged: str) -> None:
    """Replace a paragraph's text with its translation, rebuilding runs so bold/
    italic land on the right words and the base font (size/colour/name) carries
    over. Falls back to a single run if the tags don't parse."""
    # `tagged_fmt` = the translation carried real inline tags, so each span's
    # bold/italic is authoritative (a non-bold span must NOT inherit the bold of
    # a bold lead-in run). Without tags, the paragraph was uniform, so we keep
    # the base run's bold/italic.
    spans = None
    tagged_fmt = False
    if _MARKUP_TAG_RE.search(tagged):
        spans = _parse_markup(tagged)
        tagged_fmt = spans is not None
    if spans is None:
        spans = [(_MARKUP_STRIP_RE.sub("", tagged), (False, False, False))]

    runs = para.runs
    base = runs[0] if runs else None
    size = base.font.size if base is not None else None
    name = base.font.name if base is not None else None
    bold0 = base.font.bold if base is not None else None
    ital0 = base.font.italic if base is not None else None
    color_rgb = None
    try:
        if base is not None and base.font.color and base.font.color.type is not None:
            color_rgb = base.font.color.rgb
    except Exception:
        color_rgb = None

    for r in list(runs):
        r._r.getparent().remove(r._r)

    for content, flags in spans:
        b, i = flags[1], flags[2]
        run = para.add_run()
        run.text = content
        if size is not None:
            run.font.size = size
        if name:
            run.font.name = name
        if tagged_fmt:
            run.font.bold = True if b else None  # None => inherit paragraph default
            run.font.italic = True if i else None
        else:
            run.font.bold = bold0
            run.font.italic = ital0
        if color_rgb is not None:
            try:
                run.font.color.rgb = color_rgb
            except Exception:
                pass
        if _has_indic(content):
            _set_cs_font(run, _INDIC_CS_FONT)


def is_pptx(filename: str, data: bytes) -> bool:
    if (filename or "").lower().endswith(".pptx"):
        return True
    # zip magic + a presentation part => pptx even if the name is missing/wrong.
    # (Office files are zips; the part list lives in the central directory, so we
    # read the namelist rather than scanning the first few KB.)
    if data[:2] == b"PK":
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                return "ppt/presentation.xml" in z.namelist()
        except Exception:
            return False
    return False


def parse(data: bytes):
    """Return (segments, working_bytes). working = the original pptx, unchanged."""
    try:
        prs = Presentation(io.BytesIO(data))
    except Exception as exc:
        raise ValueError(f"That doesn't look like a valid .pptx file: {exc}")
    segments = []
    for para in _iter_paragraphs(prs):
        markup = _serialize_para(para)
        if markup:
            segments.append(
                {"index": len(segments), "original": markup, "style": ""}
            )
    if not segments:
        raise ValueError("No readable text found in the presentation.")
    return segments, data


def _strip_text_effects(prs) -> None:
    """Remove text-shape visual effects that read as a ghost once translated.

    Some slide templates (e.g. Anudip's) put a REFLECTION and a large offset DROP
    SHADOW on heading boxes. On the English deck they blend in; once the text is
    translated, both render as a faint duplicate below every heading. Removing
    only the reflection isn't enough — the offset shadow still ghosts — so we drop
    the whole <a:effectLst> from text shapes. Pictures keep their effects."""
    for slide in prs.slides:
        for sh in _walk_shapes(slide.shapes):
            if not sh.has_text_frame:
                continue
            spPr = sh._element.find(_pqn("p:spPr"))
            if spPr is None:
                continue
            eff = spPr.find(_pqn("a:effectLst"))
            if eff is not None:
                spPr.remove(eff)


def apply(working: bytes, segments: list[dict]) -> bytes:
    """Write translations back into the deck and return the finished pptx."""
    prs = Presentation(io.BytesIO(working))
    by_index = {
        int(s["index"]): (s.get("translated") or "")
        for s in segments
        if "index" in s
    }
    i = 0
    for para in _iter_paragraphs(prs):
        if not _serialize_para(para):
            continue  # same non-empty filter as parse(), keeps indices aligned
        translated = by_index.get(i)
        if translated:
            _set_para(para, translated)
        i += 1

    _strip_text_effects(prs)
    out = io.BytesIO()
    prs.save(out)
    return out.getvalue()
